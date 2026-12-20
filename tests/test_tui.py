import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from build_wheel.activity import RunStore
from build_wheel.models import Plan
from build_wheel.plan import plan_path, save_plan, template_plan
from build_wheel.tui import BuildWheelApp, activity_entries, load_view, render_header, render_role, render_task, role_rows, task_rows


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
        activity = render_activity(view)
        self.assertTrue(activity.split("\n")[0].endswith("integrator started review"))  # newest first
        self.assertIn("qa → coordinator: built and tested  (read at #3 report)", activity)
        self.assertNotIn("qa →", render_activity(view, role="integrator"))
        self.assertIn("qa (no later task sure to read it)", render_task(view, "report").plain)  # no qa task depends on report

    def test_agent_steps_fold_under_the_run_of_their_task(self):
        steps = [
            {"time": 11, "event": "agent_tool", "role": "qa", "task": "build", "detail": "bash pytest"},
            {"time": 23, "event": "agent_text", "role": "integrator", "task": "review", "detail": "looking"},
            {"time": 24, "event": "agent_error", "role": "qa", "task": "review", "detail": "bash failed: exit 1"},
            {"time": 25, "event": "agent_tool", "role": "coordinator", "task": "assign", "detail": "read plan"},
        ]
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            make_project(root, state=RUNNING["state"], events=[*RUNNING["events"], *steps])
            view = load_view(root)
        entries = {entry.line.plain.split(" ", 2)[2]: entry for entry in activity_entries(view)}
        build, review = entries["qa started build  1 step"], entries["integrator started review  2 steps"]
        self.assertEqual([step.plain[9:] for _, step in build.steps], ["› bash pytest"])
        self.assertEqual([step.plain[9:] for _, step in review.steps], ["✗ qa: bash failed: exit 1", "“ looking"])  # newest first, other roles named
        self.assertEqual((build.live, review.live), (False, True))
        self.assertIn("coordinator working on assign  1 step", entries)  # no task_started for the coordinator's own work
        filtered = activity_entries(view, role="qa")
        self.assertEqual(filtered[0].line.plain.split(" ", 2)[2], "qa working on review  1 step")  # its reviewer steps, without the integrator's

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
        self.assertIn("coordinator assessing build", render_activity(view))
        self.assertIn("qa is blocked on build, needs: log in to CHARLS", render_activity(view))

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
        self.assertIn("may send back check → draw", qa)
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
                self.assertEqual([node.allow_expand for node in app.query_one("#activity").root.children], [False] * 4)
                with (root / ".build_wheel" / "activity.jsonl").open("a") as log:
                    log.write('\n{"time": 23, "event": "agent_tool", "role": "integrator", "task": "review", "detail": "git diff"}\n')
                app.refresh_view()
                group = app.query_one("#activity").root.children[0]
                self.assertTrue(group.is_expanded)  # the running task opens by itself
                self.assertIn("git diff", group.children[0].label.plain)
                app.query_one("#activity").focus()
                await pilot.press("down", "space")
                self.assertFalse(app.query_one("#activity").root.children[0].is_expanded)
                app.query_one("#tasks").focus()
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
