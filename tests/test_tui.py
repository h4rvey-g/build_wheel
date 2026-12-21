import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from build_wheel.activity import RunStore
from build_wheel.models import Plan
from build_wheel.plan import load_plan, plan_path, save_plan, template_plan
from textual.screen import ModalScreen

from build_wheel.tui import BuildWheelApp, _pi_models, activity_entries, load_view, render_header, render_role, render_task, role_rows, task_rows

# the user's own ~/.build_wheel/models.json stays out of the tests
mock.patch("build_wheel.plan.models_path", return_value=Path(tempfile.mkdtemp()) / "models.json").start()


def make_project(root: Path, state=None, events=(), plan=True) -> None:
    if plan:
        data = template_plan()
        data["project"] = {"brief": "demo project", "acceptance": ["checks pass"]}
        data["roles"]["coordinator"]["prompt"] = "Coordinate. Secret: the whole job."
        data["tasks"] = [
            {"id": "build", "role": "qa", "prompt": "build it"},
            {"id": "review", "role": "integrator", "prompt": "review it", "depends_on": ["build"]},
            {"id": "report", "role": "coordinator", "prompt": "report", "depends_on": ["review"]},
        ]
        save_plan(plan_path(root), Plan.from_dict(data))
    runtime = root / ".build_wheel"
    if state:
        (runtime / "state.json").write_text(json.dumps(state))
    if events:
        (runtime / "activity.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events) + '{"half-writ')


RUNNING = dict(
    state={"status": "running", "run_id": "r1", "completed": ["build"], "started_at": 0},
    events=[
        {"time": 10, "event": "task_started", "role": "qa", "task": "build", "detail": ""},
        {"time": 20, "event": "message_sent", "role": "qa", "task": "build", "to": "coordinator", "detail": "built and tested"},
        {"time": 21, "event": "task_completed", "role": "qa", "task": "build", "detail": ""},
        {"time": 22, "event": "task_started", "role": "integrator", "task": "review", "detail": ""},
    ],
)


def render_activity(view, role=None) -> str:
    return "\n".join(entry.line.plain for entry in activity_entries(view, role))


def runner(alive: bool):
    return mock.patch.object(RunStore, "runner_alive", return_value=alive)


class ViewTests(unittest.TestCase):
    def test_running_view_shows_status_order_and_where_messages_are_read(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            make_project(root, **RUNNING)
            view = load_view(root, now=82)
        self.assertEqual(view.status, "running")
        self.assertEqual([(item.task.id, item.status) for item in view.tasks], [("build", "done"), ("review", "running"), ("report", "queued")])
        self.assertIn("● review · integrator · 1m00s", render_header(view).plain)
        review, build = activity_entries(view)
        self.assertEqual((review.key, build.key), ("review", "build"))
        self.assertIn("Running", review.line.plain)
        self.assertIn("11s · 1 message", build.line.plain)
        # only the label takes the phase colour; the rest of the row keeps the default
        self.assertEqual((build.line.style, [s.style for s in build.line.spans if "11s" in build.line.plain[s.start : s.end]]), ("", []))
        self.assertEqual(build.steps, [2, 1, 0])
        self.assertIn("built and tested", render_activity(view, role="coordinator"))
        self.assertNotIn("built and tested", render_activity(view, role="integrator"))
        self.assertIn("qa (no later task sure to read it)", render_task(view, "report").plain)  # no qa task depends on report

    def test_activity_groups_steps_by_task_and_filters_to_one_actor(self):
        steps = [
            {"time": 11, "event": "agent_tool", "role": "qa", "task": "build", "detail": "bash pytest"},
            {"time": 23, "event": "agent_text", "role": "integrator", "task": "review", "detail": "looking"},
            {"time": 24, "event": "agent_error", "role": "qa", "task": "review", "detail": "bash failed: exit 1"},
            {"time": 25, "event": "agent_tool", "role": "coordinator", "task": "assign", "detail": "read plan"},
        ]
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            make_project(root, state=RUNNING["state"], events=sorted([*RUNNING["events"], *steps], key=lambda e: e["time"]))
            view = load_view(root)
        entries = {entry.key: entry for entry in activity_entries(view)}
        self.assertEqual(list(entries), ["review", "assign", "build"])  # active before newer history
        self.assertEqual((entries["build"].live, entries["review"].live), (False, True))
        self.assertIn("1 step · 1 message", entries["build"].line.plain)
        self.assertIn("Tool error: bash failed: exit 1", entries["review"].line.plain)
        self.assertFalse(entries["review"].attention)  # a tool error doesn't stop the task
        self.assertIn("read plan", entries["assign"].line.plain)
        filtered = activity_entries(view, role="qa")
        self.assertEqual(filtered[0].steps, [6])  # reviewer steps, without the integrator's

    def test_activity_pins_blockers_and_tracks_decisions_and_retries_in_the_same_row(self):
        events = [
            *RUNNING["events"],
            {"time": 23, "event": "task_failed", "role": "integrator", "task": "review", "detail": "escalated: need units"},
            {"time": 24, "event": "decision_requested", "role": "coordinator", "task": "review"},
            {"time": 25, "event": "agent_tool", "role": "coordinator", "task": "decide-review", "detail": "read spec"},
        ]
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            make_project(root, state=RUNNING["state"], events=events)
            view = load_view(root)
            review, _ = activity_entries(view)
            self.assertEqual(view.tasks[1].status, "deciding")
            self.assertIn("Deciding", review.line.plain)
            self.assertIn("read spec", review.line.plain)
            self.assertEqual(review.steps, [6, 5, 4, 3])
            self.assertTrue(review.live)
            self.assertFalse(review.attention)
            self.assertIn("Deciding", render_activity(view, "integrator"))
            self.assertNotIn("read spec", render_activity(view, "integrator"))
            view.events.extend([
                {"time": 26, "event": "decision_retry", "role": "coordinator", "task": "review", "detail": "use mm"},
                {"time": 27, "event": "task_started", "role": "integrator", "task": "review", "instance": 2},
                {"time": 28, "event": "task_blocked", "role": "coordinator", "task": "report", "detail": "confirm access"},
                {"time": 29, "event": "agent_text", "role": "integrator", "task": "review", "detail": "checking units"},
            ])
            blocked, review, _ = activity_entries(view)
            self.assertEqual(blocked.key, "report")
            self.assertTrue(blocked.attention)
            self.assertIn("Needs you", blocked.line.plain)
            self.assertIn("integrator#2", review.line.plain)
            self.assertIn("checking units · 2 attempts", review.line.plain)
            self.assertNotIn("Failed", review.line.plain)
            self.assertEqual(review.steps, [10, 8, 7, 6, 5, 4, 3])
            view.proposal = {"gate": "report", "from": "review"}
            self.assertIn("Approval", activity_entries(view)[0].line.plain)

    def test_dead_runner_is_reported_instead_of_running(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=False):
            root = Path(directory)
            make_project(root, **RUNNING)
            view = load_view(root)
        self.assertEqual(view.status, "runner exited")
        self.assertEqual(view.tasks[1].status, "queued")

    def test_a_blocked_task_shows_what_a_person_must_do(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=False):
            root = Path(directory)
            make_project(
                root,
                state={"status": "blocked", "run_id": "r1", "completed": [], "started_at": 0},
                events=[
                    {"time": 10, "event": "task_started", "role": "qa", "task": "build", "detail": ""},
                    {"time": 19, "event": "decision_requested", "role": "coordinator", "task": "build"},
                    {"time": 20, "event": "task_blocked", "role": "qa", "task": "build", "detail": "log in to CHARLS"},
                ],
            )
            view = load_view(root)
        self.assertEqual(view.tasks[0].status, "blocked")
        self.assertIn("build needs: log in to CHARLS", render_header(view).plain)
        self.assertIn("blocked on   log in to CHARLS", render_task(view, "build").plain)
        self.assertIn("manual files .build_wheel/cells/qa/manual/build/", render_task(view, "build").plain)
        self.assertIn("Needs you", render_activity(view))
        self.assertIn("log in to CHARLS", render_activity(view))
        self.assertEqual(activity_entries(view)[0].steps, [2, 1, 0])

    def test_a_person_answering_keeps_the_task_waiting_until_their_answer_lands(self):
        blocked = [
            {"time": 10, "event": "task_started", "role": "qa", "task": "build", "detail": ""},
            {"time": 20, "event": "task_blocked", "role": "qa", "task": "build", "detail": "log in to CHARLS"},
            {"time": 30, "event": "user_attached", "role": "user", "task": "build", "detail": "answering in its session"},
        ]
        answered = {"time": 40, "event": "user_reply", "role": "user", "task": "build", "detail": "answered in its session"}
        for events, status, label in ((blocked, "blocked", "Answering"), ([*blocked, answered], "queued", "Answered")):
            with tempfile.TemporaryDirectory() as directory, runner(alive=True):
                root = Path(directory)
                make_project(root, state={"status": "running", "run_id": "r1", "completed": [], "started_at": 0}, events=events)
                view = load_view(root)
            self.assertEqual(view.tasks[0].status, status)
            self.assertIn(label, render_activity(view))
            self.assertIn("build", render_activity(view, "qa"))  # the worker's filter keeps the person's answer
        self.assertIn("you replied  answered in its session", render_task(view, "build").plain)

    def test_task_detail_shows_its_interface(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=False):
            root = Path(directory)
            data = template_plan()
            data["project"] = {"brief": "demo", "acceptance": ["checks pass"]}
            data["tasks"] = [
                {"id": "build", "role": "qa", "prompt": "build", "outputs": {"table.csv": "one row per site, mmHg"}},
                {"id": "report", "role": "coordinator", "prompt": "report", "depends_on": ["build"], "inputs": {"build": ["table.csv"]}},
            ]
            save_plan(plan_path(root), Plan.from_dict(data))
            view = load_view(root)
        self.assertIn("delivers     table.csv: one row per site, mmHg", render_task(view, "build").plain)
        detail = render_task(view, "report").plain
        self.assertIn("needs        ○ build", detail)
        self.assertIn("takes        table.csv from build", detail)

    def test_roles_page_shows_instances_reviews_gates_and_unassigned_work(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            data = template_plan()
            data["project"] = {"brief": "demo", "acceptance": ["checks pass"]}
            data["roles"]["analyst"] = {"prompt": "analyse", "instances": 2, "permissions": {"write": ["results"], "contact": ["qa"]}}
            data["tasks"] = [
                {"id": "draw", "role": "analyst", "prompt": "draw", "write": ["results/draw"], "review": {"by": "qa"}},
                {"id": "survey", "prompt": "survey"},
                {"id": "check", "role": "qa", "prompt": "check", "depends_on": ["draw"], "gate": {"may_rerun_from": ["draw"]}},
            ]
            save_plan(plan_path(root), Plan.from_dict(data))
            make_project(
                root,
                state={"status": "running", "run_id": "r1", "completed": [], "started_at": 0},
                events=[
                    {"time": 10, "event": "task_started", "role": "analyst", "task": "draw", "instance": 2},
                    {"time": 20, "event": "review_round", "role": "qa", "task": "draw", "detail": "round 1: revise: clipped"},
                ],
                plan=False,
            )
            view = load_view(root, now=30)
        rows = {key: [cell.plain for cell in cells] for key, cells in role_rows(view)}
        self.assertEqual(rows["role:analyst"], ["●", "analyst", "1/2", "0/1 tasks"])
        self.assertEqual(rows["role:qa"][0], "●")  # reviewing draw
        analyst = render_role(view, "analyst").plain
        self.assertIn("● analyst#2 on draw", analyst)
        self.assertIn("messages to  qa", analyst)
        self.assertIn("reviewed by  qa", analyst)
        qa = render_role(view, "qa").plain
        self.assertIn("reviews      draw", qa)
        self.assertIn("sends back   check → draw", qa)
        tasks = {key: [cell.plain for cell in cells] for key, cells in task_rows(view)}
        self.assertEqual(tasks["draw"][2:], ["⟲1 20s", "analyst#2"])
        self.assertEqual(tasks["survey"][3], "—")
        self.assertIn("⟲ round 1: revise: clipped", render_task(view, "draw").plain)
        self.assertIn("no role yet", render_task(view, "survey").plain)

    def test_loading_a_folder_without_a_plan_creates_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            view = load_view(Path(directory))
            self.assertEqual(os.listdir(directory), [])
        self.assertEqual(view.status, "not started")
        self.assertIn("plan not found", view.error)


class AppTests(unittest.IsolatedAsyncioTestCase):
    async def test_before_the_run_the_plan_is_shown_and_start_needs_two_presses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_project(root)
            app = BuildWheelApp(root)
            with mock.patch("build_wheel.tui.launch", return_value=("r1", mock.Mock())) as launch:
                async with app.run_test(size=(120, 40)) as pilot:
                    self.assertEqual(app.selected, "project")
                    self.assertIn("Plan check", str(app.query_one("#detail-body").render()))
                    self.assertTrue(app.check_action("start", ()))
                    self.assertFalse(app.check_action("stop", ()))
                    await pilot.press("s")
                    launch.assert_not_called()
                    await pilot.press("s")
                    launch.assert_called_once_with(root)

    async def test_during_the_run_it_follows_the_running_task_and_stop_needs_two_presses(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            make_project(root, **RUNNING)
            app = BuildWheelApp(root)
            async with app.run_test(size=(120, 40)) as pilot:
                self.assertEqual(app.selected, "review")
                tree = app.query_one("#activity")
                self.assertEqual([node.data for node in tree.root.children], ["review", "build"])
                with (root / ".build_wheel" / "activity.jsonl").open("a") as log:
                    log.write('\n{"time": 23, "event": "agent_tool", "role": "integrator", "task": "review", "detail": "git diff"}\n')
                app.refresh_view()
                group = tree.root.children[0]
                self.assertFalse(group.is_expanded)
                self.assertIn("git diff", group.label.plain)
                await pilot.press("l", "space")
                self.assertTrue(group.is_expanded)
                self.assertIn("git diff", group.children[0].label.plain)
                await pilot.press("space", "escape")
                self.assertFalse(group.is_expanded)
                self.assertTrue(app.query_one("#tasks").has_focus)
                self.assertFalse(app.check_action("start", ()))
                self.assertFalse(app.check_action("edit", ()))
                await pilot.press("x")
                self.assertFalse((root / ".build_wheel" / "stop.request").exists())
                await pilot.press("x")
                self.assertTrue((root / ".build_wheel" / "stop.request").exists())
                self.assertIn("stopping after the running tasks", str(app.query_one("#status").render()))
                await pilot.press("up")
                self.assertEqual(app.selected, "build")
                self.assertFalse(app.follow)
                with mock.patch.object(app, "exit") as leave:
                    await pilot.press("q")
                leave.assert_called_once()

    async def test_activity_wraps_long_events_in_the_preview_and_keeps_the_cursor_on_refresh(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            detail = "bash " + "a" * 100 + " --verbose"
            tool = {"time": 23, "event": "agent_tool", "role": "integrator", "task": "review", "detail": detail}
            make_project(root, state=RUNNING["state"], events=[*RUNNING["events"], tool])
            app = BuildWheelApp(root)
            async with app.run_test(size=(80, 24)) as pilot:
                tree = app.query_one("#activity")
                await pilot.press("l", "space", "down")
                self.assertEqual(tree.cursor_node.data, 4)
                self.assertIn("--verbose", str(app.query_one("#detail-body").render()))
                self.assertLessEqual(tree.virtual_size.width, tree.size.width)
                with (root / ".build_wheel/activity.jsonl").open("a") as log:
                    log.write("\n" + json.dumps({**tool, "time": 24, "detail": "new output"}) + "\n")
                app.refresh_view()
                await pilot.pause()
                self.assertEqual(tree.cursor_node.data, 4)
                self.assertIn("--verbose", str(app.query_one("#detail-body").render()))
                self.assertIn("new output", tree.root.children[0].label.plain)
                await pilot.press("escape")
                self.assertFalse(tree.root.children[0].is_expanded)
                self.assertEqual(app.selected, "review")
                await pilot.press("l", "down", "space", "down", "down")
                self.assertIn("qa → coordinator: built and tested  (read at #3 report)", str(app.query_one("#detail-body").render()))

    async def test_activity_filter_uses_highlighted_actor_and_can_be_cleared(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            make_project(root, **RUNNING)
            app = BuildWheelApp(root)
            async with app.run_test(size=(100, 30)) as pilot:
                tree = app.query_one("#activity")
                await pilot.press("l", "down", "f")  # build (qa), not the active review in the left pane
                self.assertEqual([node.data for node in tree.root.children], ["build"])
                self.assertIn("qa only", str(tree.border_title))
                await pilot.press("f")
                self.assertEqual([node.data for node in tree.root.children], ["review", "build"])
                self.assertEqual(tree.cursor_node.data, "build")
                await pilot.press("escape", "f")
                self.assertEqual([node.data for node in tree.root.children], ["review"])

    async def test_r_switches_to_the_roles_page_and_a_proposed_rerun_takes_two_presses_to_approve(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=False):
            root = Path(directory)
            make_project(root, state={"status": "blocked", "run_id": "r1", "completed": ["build"], "proposal": {"gate": "review", "from": "build", "reason": "weak"}})
            app = BuildWheelApp(root)
            with mock.patch("build_wheel.tui.decide", return_value="approved the rerun; continued r1") as decide:
                async with app.run_test(size=(120, 40)) as pilot:
                    self.assertFalse(app.check_action("resume", ()))  # the run waits for the decision, not a plain continue
                    self.assertIn("a approves going back", str(app.query_one("#status").render()))
                    await pilot.press("a")
                    decide.assert_not_called()
                    await pilot.press("a")
                    decide.assert_called_once_with(root, "approve")
                    await pilot.press("r", "down")
                    self.assertEqual(app.query_one("#tasks").border_title, "Roles")
                    self.assertEqual(app.selected, "role:coordinator")
                    self.assertIn("instance working", str(app.query_one("#detail-body").render()))
                    await pilot.press("r")
                    self.assertEqual(app.query_one("#tasks").border_title, "Run order")

    async def test_m_puts_a_role_on_a_model_type_or_its_own_model_and_sets_each_types_model(self):
        listed = [("anthropic/claude-opus-5-5", "1M context · thinking"), ("openai/gpt-6.3-astra", "500K context · thinking")]
        with (
            tempfile.TemporaryDirectory() as directory,
            runner(alive=True),
            mock.patch("build_wheel.tui.pi_models", return_value=listed),
            mock.patch("build_wheel.plan.models_path", return_value=Path(directory) / "home" / "models.json"),
        ):
            _pi_models.cache_clear()
            root = Path(directory)
            make_project(root, **RUNNING)
            app = BuildWheelApp(root)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.press("r", "down")  # coordinator, on smart
                self.assertTrue(app.check_action("runtime", ()))
                await pilot.press("m")
                self.assertEqual(app.screen.query_one("#runtime").border_title, "coordinator · model")
                app.refresh_view()  # the timer keeps firing under the dialog
                self.assertFalse(app.check_action("stop", ()))  # keys in the dialog never reach the run
                await pilot.press("down", "enter")
                self.assertEqual(load_plan(plan_path(root)).roles["coordinator"].tier, "fast")
                self.assertIn("pi · fast · default model", str(app.query_one("#detail-body").render()))
                # a model of its own: filter pi's list, pick, then a thinking level
                await pilot.press("m", "down", "down", "enter")
                self.assertEqual(app.screen.query_one("#runtime").border_title, "coordinator · own model · pi")
                await pilot.press("o", "p", "u", "s", "enter", "enter", "down", "down", "down", "down", "enter")
                self.assertEqual(load_plan(plan_path(root)).role_runtime, {"coordinator": {"model": "anthropic/claude-opus-5-5", "thinking": "medium"}})
                self.assertIn("pi · own model · anthropic/claude-opus-5-5 · thinking medium", str(app.query_one("#detail-body").render()))
                await pilot.press("m", "escape")
                self.assertIn("own model", str(app.query_one("#detail-body").render()))
                await pilot.press("m", "up", "up", "up", "enter")  # back on a type, its own model gives way
                self.assertEqual((load_plan(plan_path(root)).roles["coordinator"].tier, load_plan(plan_path(root)).role_runtime), ("smart", {}))
                # the project row sets what each type runs on, for every project by default
                await pilot.press("r", "up", "up")
                self.assertTrue(app.check_action("runtime", ()))
                await pilot.press("m")
                self.assertEqual(app.screen.query_one("#runtime").border_title, "Model types")
                await pilot.press("enter", "a", "s", "t", "r", "a", "enter", "enter", "end", "enter", "enter")
                models = json.loads((Path(directory) / "home" / "models.json").read_text())
                self.assertEqual(models, {"smart": {"model": "openai/gpt-6.3-astra", "thinking": "max"}})
                self.assertIn("openai/gpt-6.3-astra", str(app.screen.query_one("OptionList").get_option_at_index(0).prompt))
                # this project only: a typed id pi doesn't list, saved in the plan
                await pilot.press("down", "enter", "m", "y", "/", "x", "enter", "enter", "enter", "down", "enter")
                self.assertEqual(load_plan(plan_path(root)).tiers, {"fast": {"model": "my/x"}})
                await pilot.press("escape")
                self.assertFalse((root / ".build_wheel" / "stop.request").exists())

    async def test_t_opens_the_blocked_agents_session_in_a_rex_pane_or_else_asks_for_a_reply(self):
        blocked = dict(
            state={"status": "blocked", "run_id": "r1", "completed": [], "started_at": 0},
            events=[{"time": 20, "event": "task_blocked", "role": "qa", "task": "build", "detail": "log in to CHARLS"}],
        )
        with tempfile.TemporaryDirectory() as directory, runner(alive=False):
            root = Path(directory)
            make_project(root, **blocked)
            app = BuildWheelApp(root)
            env = {key: value for key, value in os.environ.items() if key != "REX_BLOCK"}
            with mock.patch.dict(os.environ, env, clear=True), mock.patch("build_wheel.tui.reply", return_value="replied") as reply:
                async with app.run_test(size=(120, 40)) as pilot:
                    self.assertIn("t to reply", str(app.query_one("#status").render()))
                    await pilot.press("t")
                    self.assertIn("build-wheel attach", str(app.screen.query_one(".hint").render()))
                    await pilot.press("o", "k", "enter")
                    reply.assert_called_once_with(root, "build", "ok")
            rex = mock.Mock(returncode=0, stdout="{}", stderr="")
            with (
                mock.patch.dict(os.environ, {"REX_BLOCK": "block:me"}),
                mock.patch("build_wheel.tui.shutil.which", return_value="/bin/rex"),
                mock.patch("build_wheel.tui.subprocess.run", return_value=rex) as run,
            ):
                app = BuildWheelApp(root)
                async with app.run_test(size=(120, 40)) as pilot:
                    await pilot.press("t")
                    self.assertNotIsInstance(app.screen, ModalScreen)
            command, kwargs = run.call_args.args[0], run.call_args.kwargs
            self.assertEqual(command, ["rex", "api", "call", "-s", "block:me", "session.new_layer", "-"])
            options = json.loads(kwargs["input"])["layout"]["block"]["options"]
            self.assertEqual(options["command"][-3:], ["attach", str(root), "build"])
            self.assertEqual(set(options["env"]), {"PATH"})

    async def test_a_crashed_run_offers_continue(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=False):
            root = Path(directory)
            make_project(root, **RUNNING)
            app = BuildWheelApp(root)
            with mock.patch("build_wheel.tui.launch", return_value=("r1", mock.Mock())) as launch:
                async with app.run_test(size=(120, 40)) as pilot:
                    self.assertTrue(app.check_action("resume", ()))
                    self.assertFalse(app.check_action("start", ()))
                    await pilot.press("s", "s")
                    launch.assert_called_once_with(root)


if __name__ == "__main__":
    unittest.main()
