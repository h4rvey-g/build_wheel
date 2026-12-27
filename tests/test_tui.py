import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from audit_fixture import pass_audit
from build_wheel.activity import RunStore
from build_wheel.graph import MessageStore
from build_wheel.models import Plan
from build_wheel.plan import load_plan, plan_path, save_plan, template_plan
from build_wheel.runner import Message
from textual.screen import ModalScreen

from build_wheel.tui import (
    BuildWheelApp, EventLog, HelpScreen, _activity_line, _event_line, _markdown, _pi_models, activity_events, activity_rows, load_view,
    render_attention, render_header, render_project, render_role, render_task, role_rows, task_rows,
)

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
            {"id": "report", "role": "coordinator", "prompt": "report", "depends_on": ["review"], "gate": {"may_rerun_from": ["build"]}},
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


def render_activity(view, selected) -> str:
    return "\n".join(_event_line(view, view.events[index]).plain for index in activity_events(view, selected))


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
        self.assertEqual((activity_events(view, "build"), activity_events(view, "review")), ([2, 1, 0], [3]))  # newest first
        self.assertIn("built and tested", render_activity(view, "role:coordinator"))  # a role's activity has what it got
        self.assertNotIn("built and tested", render_activity(view, "role:integrator"))
        self.assertIn("qa (no later task sure to read it)", render_task(view, "report").plain)  # no qa task depends on report

    def test_activity_shows_the_events_of_the_selected_task_role_or_run(self):
        steps = [
            {"time": 11, "event": "agent_tool", "role": "qa", "task": "build", "detail": "bash pytest"},
            {"time": 23, "event": "agent_text", "role": "integrator", "task": "review", "detail": "looking"},
            {"time": 24, "event": "agent_error", "role": "qa", "task": "review", "detail": "bash failed: exit 1"},
            {"time": 25, "event": "agent_tool", "role": "coordinator", "task": "assign", "detail": "read plan"},
            {"time": 26, "event": "task_failed", "role": "integrator", "task": "review", "detail": "escalated: need units"},
            {"time": 27, "event": "decision_requested", "role": "coordinator", "task": "review"},
            {"time": 28, "event": "agent_tool", "role": "coordinator", "task": "decide-review", "detail": "read spec"},
        ]
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            make_project(root, state=RUNNING["state"], events=sorted([*RUNNING["events"], *steps], key=lambda e: e["time"]))
            view = load_view(root)
        self.assertEqual(view.tasks[1].status, "deciding")
        review = render_activity(view, "review").splitlines()
        # the reviewer's steps and the coordinator's decision on it, newest first; nothing of other tasks
        self.assertIn("coordinator · tool: read spec", review[0])
        self.assertIn("qa · error: bash failed: exit 1", review[-3])
        self.assertTrue(review[-1].endswith("integrator started review"))
        self.assertNotIn("pytest", "\n".join(review))
        self.assertIn("bash pytest", render_activity(view, "build"))
        self.assertTrue(render_activity(view, "project").splitlines()[0].endswith("coordinator · tool: read plan"))
        self.assertIn("bash pytest", render_activity(view, "role:qa"))
        self.assertNotIn("looking", render_activity(view, "role:qa"))

    def test_run_order_includes_the_work_the_coordinator_added_before_a_retry(self):
        state = {
            **RUNNING["state"],
            "dynamic_tasks": [{"id": "repair", "role": "qa", "prompt": "fix", "depends_on": ["build"]}],
            "added_depends": {"review": ["build", "repair"]},
        }
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            make_project(root, state=state)
            view = load_view(root)
        rows = {key: [cell.plain for cell in cells] for key, cells in task_rows(view, "review")}
        self.assertEqual(list(rows), ["project", "build", "repair", "review", "report"])
        self.assertNotIn("←", " ".join(rows["review"]))
        self.assertEqual(rows["repair"][1], "↑2")
        self.assertIn("needs        ✓ build  ○ repair", render_task(view, "review").plain)

    def test_a_task_the_coordinator_changed_shows_its_current_definition(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            make_project(root, state=RUNNING["state"])
            approved = next(item.task for item in load_view(root).tasks if item.task.id == "report").to_dict()
            changed = {"approved": approved, "task": {**approved, "prompt": "report the pulse", "depends_on": ["build"]}}
            make_project(root, state={**RUNNING["state"], "changed_tasks": {"report": changed}}, plan=False)
            detail = render_task(load_view(root), "report").plain
        self.assertIn("report the pulse", detail)
        self.assertIn("needs        ✓ build", detail)

    def test_retry_does_not_show_an_old_report_or_error_as_the_current_result(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            make_project(root, **RUNNING)
            report = root / ".build_wheel/reports/review.md"
            report.parent.mkdir()
            report.write_text("old report")
            os.utime(report, (23, 23))
            events = [
                *RUNNING["events"],
                {"time": 24, "event": "task_failed", "task": "review", "detail": "old error"},
                {"time": 25, "event": "task_started", "task": "review"},
                {"time": 26, "event": "agent_text", "task": "review", "role": "integrator", "detail": "trying again"},
            ]
            make_project(root, events=events, plan=False)
            detail = render_task(load_view(root), "review").plain
        self.assertIn("trying again", detail)
        self.assertNotIn("old report", detail)
        self.assertNotIn("old error", detail)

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
        self.assertIn("build needs you · t to reply", render_attention(view, "build").plain)
        self.assertIn("log in to CHARLS", render_attention(view, "build").plain)
        self.assertIn("needs you    log in to CHARLS", render_task(view, "build").plain)
        self.assertIn("manual files .build_wheel/cells/qa/manual/build/", render_task(view, "build").plain)
        self.assertIn("qa is blocked on build, needs: log in to CHARLS", render_activity(view, "build"))
        self.assertEqual(activity_events(view, "build"), [2, 1, 0])

    def test_a_long_question_is_shown_whole(self):
        question = "log in to CHARLS, then " + "x" * 600 + " and put the files in manual/build/"
        state = {"status": "blocked", "run_id": "r1", "completed": [], "started_at": 0}
        with tempfile.TemporaryDirectory() as directory, runner(alive=False):
            root = Path(directory)
            make_project(root, state=state)
            RunStore(root).activity.emit("task_blocked", role="qa", task="build", detail=question)
            RunStore(root).activity.emit("agent_text", role="qa", task="build", detail=question)
            view = load_view(root)
            self.assertEqual((view.tasks[0].error, len(view.events[1]["detail"])), (question, 500))
            # a log from before questions were kept whole: the state has the rest
            cut = [{"time": 10, "event": "task_started", "role": "qa", "task": "build"}, {"time": 20, "event": "task_blocked", "role": "qa", "task": "build", "detail": question[:500]}]
            make_project(root, state={**state, "asked": {"build": {"session": "s", "reason": question}}}, events=cut, plan=False)
            view = load_view(root)
        self.assertIn(question, render_attention(view, "build").plain)
        self.assertIn(question, render_task(view, "build").plain)

    def test_a_waiting_task_lists_only_messages_nobody_read(self):
        def message(text, sent):
            return {"time": sent, "event": "message_sent", "role": "qa", "task": "build", "to": "coordinator", "detail": text}

        first = [
            message("old news", 1),
            {"time": 2, "event": "task_started", "role": "coordinator", "task": "plan"},
            message("while it ran", 3),
            {"time": 4, "event": "task_completed", "role": "coordinator", "task": "plan"},
        ]
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            make_project(root, state=RUNNING["state"], events=first)
            store = MessageStore(root)
            for text in ("old news", "while it ran"):
                store.add(Message("qa", "coordinator", text))
            store.mark_read("coordinator", 1)
            waiting = render_task(load_view(root), "report").plain
            make_project(root, events=[*first, {"time": 5, "event": "task_started", "role": "coordinator", "task": "report"}], plan=False)
            running = render_task(load_view(root), "report").plain
            (root / ".build_wheel/messages.json").write_text("{")
            self.assertEqual(load_view(root).unread, [])
        for detail in (waiting, running):
            self.assertIn("inbox        1 new message\n  qa: while it ran", detail)
            self.assertNotIn("old news", detail)

    def test_outputs_a_rerun_set_aside_are_found_where_they_went(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=False):
            root = Path(directory)
            data = template_plan()
            data["tasks"] = [{"id": "build", "role": "qa", "prompt": "build", "outputs": {"a.csv": "rows", "b.csv": "columns"}}]
            save_plan(plan_path(root), Plan.from_dict(data))
            make_project(root, state={"status": "stopped", "run_id": "r1"}, events=[{"time": 1, "event": "task_started", "role": "qa", "task": "build"}], plan=False)
            for iteration, names in ((2, ["a.csv"]), (9, ["a.csv"]), (10, ["a.csv", "b.csv"])):
                kept = root / f".build_wheel/cells/qa/out/build.before-iteration-{iteration}"
                kept.mkdir(parents=True)
                for name in names:
                    (kept / name).write_text("x")
            detail = render_task(load_view(root), "build").plain
            self.assertIn("delivered    ✓ all 2 outputs\n             set aside for a rerun in .build_wheel/cells/qa/out/build.before-iteration-10/", detail)
            out = root / ".build_wheel/cells/qa/out/build"
            out.mkdir()
            (out / "a.csv").write_text("x")
            detail = render_task(load_view(root), "build").plain
        self.assertIn("delivered    1 of 2 outputs · ✗ b.csv missing\n             in .build_wheel/cells/qa/out/build/", detail)
        self.assertIn("✗ b.csv  missing: columns", detail)

    def test_reports_show_bold_code_links_and_headings_styled(self):
        text = _markdown("## Result\n- **All `42` pass**, see [prior](out/prior.md)\n| a | 2 * 3 |")
        self.assertEqual(text.plain, "Result\n- All 42 pass, see prior (out/prior.md)\n| a | 2 * 3 |")
        styled = {(text.plain[span.start : span.end], str(span.style)) for span in text.spans}
        self.assertLessEqual({("Result", "bold"), ("All 42 pass", "bold"), ("42", "cyan"), ("prior", "underline")}, styled)

    def test_activity_folds_tool_calls_in_a_row_and_leaves_out_what_the_selection_says(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            calls = [
                {"time": 23 + n, "event": "agent_tool", "role": "integrator", "task": "review", "detail": f"read {root}/.build_wheel/cells/integrator/out/{n}.md"}
                for n in range(3)
            ]
            note = {"time": 30, "event": "agent_text", "role": "integrator", "task": "review", "detail": "**done**"}
            other = {"time": 31, "event": "agent_tool", "role": "qa", "task": "review", "detail": "bash pytest"}
            next_day = {**other, "time": 31 + 86400}
            make_project(root, state=RUNNING["state"], events=[*RUNNING["events"], *calls, note, other, next_day])
            view = load_view(root)
        self.assertEqual(activity_rows(view, "review"), [[9], [8], [7], [6, 5, 4], [3]])  # one row per agent and day
        line = _activity_line(view, "review", view.events[6], 3).plain
        self.assertTrue(line.endswith("▸ 3 calls, last: read out/2.md"), line)
        self.assertTrue(_activity_line(view, "review", view.events[7]).plain.endswith("· done"))
        self.assertTrue(_activity_line(view, "review", view.events[8]).plain.endswith("› qa · bash pytest"))
        self.assertTrue(_activity_line(view, "role:qa", view.events[8]).plain.endswith("› review · bash pytest"))

    def test_the_log_is_read_on_from_where_it_stopped(self):
        event = {"time": 1, "event": "run_started", "detail": "r1"}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "activity.jsonl"
            log = EventLog(path)
            self.assertEqual(log.read().events, [])
            line = json.dumps(event).encode() + b"\n"
            path.write_bytes(line + line[:10])
            self.assertEqual((len(log.read().events), log.unreadable), (1, 0))
            with path.open("ab") as stream:
                stream.write(line[10:] + b"junk\n")
            self.assertEqual((len(log.read().events), log.unreadable), (2, 1))  # the half line once whole, and nothing twice
            path.write_bytes(line)  # a new, shorter log
            self.assertEqual((len(log.read().events), log.unreadable), (1, 0))
            path.unlink()
            self.assertEqual(log.read().events, [])

    def test_unreadable_log_lines_are_skipped_and_counted(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            make_project(root, **RUNNING)
            log = root / ".build_wheel/activity.jsonl"
            good = log.read_bytes().removesuffix(b'{"half-writ')
            log.write_bytes(good + b'3\n{"event":"task_started","task":"review"}\n{"time":1,"event":"x","detail":7}\n{"x\xe4\n{"half-writ')
            view = load_view(root)
        self.assertEqual((len(view.events), view.unreadable), (4, 4))  # the line still being written doesn't count
        self.assertEqual(view.tasks[1].status, "running")

    def test_a_damaged_state_file_is_not_a_run_that_never_started(self):
        for damaged in (b'{"status": "runn', b"\xff\xfe{}", b"[]"):
            with tempfile.TemporaryDirectory() as directory, runner(alive=False):
                root = Path(directory)
                make_project(root, **RUNNING)
                (root / ".build_wheel/state.json").write_bytes(damaged)
                view = load_view(root)
            self.assertEqual(view.status, "state unreadable")
            self.assertIn("Can't read .build_wheel/state.json", render_attention(view, None).plain)
            self.assertNotIn("0/3", render_header(view).plain)

    def test_the_way_to_continue_names_the_plan_errors_that_block_it(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=False):
            root = Path(directory)
            failed = [
                {"time": 30, "event": "task_failed", "role": "qa", "task": "build", "detail": "boom"},
                {"time": 31, "event": "decision_stopped", "role": "coordinator", "task": "build", "detail": "no data exists"},
            ]
            make_project(root, state={"status": "failed", "run_id": "r1"}, events=failed)
            self.assertRegex(render_attention(load_view(root), None).plain, r"The run failed · fix \d+ plan errors to continue")
            make_project(root, state={"status": "stopped", "run_id": "r1"}, plan=False)
            self.assertRegex(render_header(load_view(root)).plain, r"stopped on request · fix \d+ plan errors to continue")
            pass_audit(root, "report")
            self.assertIn("stopped on request · s to continue", render_header(load_view(root)).plain)
            self.assertEqual(render_attention(load_view(root), None).plain, "")
            make_project(root, state={"status": "failed", "run_id": "r1"}, plan=False)
            attention = render_attention(load_view(root), None).plain
        self.assertIn("The run failed · s to continue", attention)
        self.assertIn("coordinator stopped the run at build: no data exists", attention)  # why it ended, not the first failure

    def test_open_findings_show_with_the_task_they_are_for_and_the_gate_that_made_them(self):
        found = [
            {"id": "F1", "gate": "report", "task": "build", "status": "fixed", "fault": "wrong n"},
            {"id": "F2", "gate": "report", "task": "build", "status": "minor", "fault": "key 1 mm low"},
            {"id": "F3", "gate": "report", "task": None, "status": "blocking", "fault": "redo"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_project(root, state={"status": "running", "run_id": "r1", "findings": found})
            view = load_view(root)
            build, gate, other = (render_task(view, task).plain for task in ("build", "report", "review"))
        self.assertIn("Open findings\nF2 minor · report → build: key 1 mm low\n\nPlan", build)
        self.assertIn("F2 minor · report → build: key 1 mm low\nF3 blocking · report → the work: redo\n", gate)
        self.assertNotIn("Open findings", other)

    def test_the_plan_check_leads_with_problems_and_ends_with_notes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_project(root)
            path = root / ".build_wheel/plan.json"
            plan = json.loads(path.read_text())
            plan["project"]["rules"] = [{"text": "No Holm correction", "roles": ["qa"]}, {"text": "Write in English"}]
            plan["project"]["need_to_know"] = [{"text": "For clinicians", "roles": ["integrator", "qa"]}]
            path.write_text(json.dumps(plan))
            broken = render_project(load_view(root)).plain
            pass_audit(root, "report")
            clean = render_project(load_view(root)).plain
        self.assertIn("Your rules (2)\n 1. No Holm correction  for qa\n 2. Write in English  for every role\n", clean)  # part of what the user approves
        self.assertIn("Who is told what (1), besides the core\n 1. For clinicians  to integrator, qa\n", clean)
        self.assertLess(broken.index("✗ "), broken.index("⚠ "))
        self.assertLess(broken.index("⚠ "), broken.index("Brief"))
        self.assertLess(clean.index("notes to confirm"), clean.index("Brief"))
        self.assertLess(clean.index("Brief"), clean.index("[covered]"))

    def test_a_person_answering_keeps_the_task_waiting_until_their_answer_lands(self):
        blocked = [
            {"time": 10, "event": "task_started", "role": "qa", "task": "build", "detail": ""},
            {"time": 20, "event": "task_blocked", "role": "qa", "task": "build", "detail": "log in to CHARLS"},
            {"time": 30, "event": "user_attached", "role": "user", "task": "build", "detail": "answering its question"},
        ]
        answered = {"time": 40, "event": "user_reply", "role": "user", "task": "build", "detail": "I logged in"}
        for events, status, line in ((blocked, "blocked", "you opened the coordinator on build"), ([*blocked, answered], "queued", "you replied on build")):
            with tempfile.TemporaryDirectory() as directory, runner(alive=True):
                root = Path(directory)
                make_project(root, state={"status": "running", "run_id": "r1", "completed": [], "started_at": 0}, events=events)
                view = load_view(root)
            self.assertEqual(view.tasks[0].status, status)
            self.assertIn(line, render_activity(view, "build").splitlines()[0])
        self.assertIn("you replied  I logged in", render_task(view, "build").plain)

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
            self.assertIn("Result  not run yet", render_task(view, "build").plain)
            self.assertIn("delivers     table.csv: one row per site, mmHg", render_task(view, "build").plain)
            detail = render_task(view, "report").plain
            self.assertIn("needs        ○ build: table.csv\n", detail)
            self.assertNotIn("can write", detail)  # as its role, on the Roles tab
            # once it ran: its deliverables, the messages it sent and its agent's report
            out = root / ".build_wheel/cells/qa/out/build"
            out.mkdir(parents=True)
            (out / "table.csv").write_text("site,mmHg\n" * 200)
            (root / ".build_wheel/reports").mkdir()
            (root / ".build_wheel/reports/build.md").write_text('Built the table; 3 checks pass.\nBUILD_WHEEL_MESSAGE {"to":"coordinator"}\n')
            make_project(
                root,
                state={"status": "running", "run_id": "r1", "completed": ["build"], "started_at": 0},
                events=[
                    {"time": 10, "event": "task_started", "role": "qa", "task": "build"},
                    {"time": 20, "event": "message_sent", "role": "qa", "task": "build", "to": "coordinator", "detail": "table ready"},
                    {"time": 21, "event": "task_completed", "role": "qa", "task": "build"},
                ],
                plan=False,
            )
            done = render_task(load_view(root), "build").plain
        self.assertIn("delivered    ✓ table.csv\n             in .build_wheel/cells/qa/out/build/", done)
        self.assertIn("delivers     ✓ table.csv  2.0 KB: one row per site, mmHg", done)
        self.assertIn("sent         qa → coordinator: table ready", done)
        self.assertIn("Built the table; 3 checks pass.", done)
        self.assertNotIn("BUILD_WHEEL_MESSAGE", done)
        self.assertLess(done.index("Report"), done.index("sent         "))
        self.assertLess(done.index("Report"), done.index("Plan"))  # the outcome before the plan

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
            make_project(
                root,
                state={"status": "completed", "completed": ["draw", "check"]},
                events=[
                    {"time": 31, "event": "task_started", "role": "qa", "task": "check"},
                    {"time": 32, "event": "task_completed", "role": "qa", "task": "check", "detail": "passed: verified"},
                ],
                plan=False,
            )
            finished = load_view(root)
        self.assertIn("gate         passed: verified", render_task(finished, "check").plain)
        self.assertIn("qa finished check: passed: verified", render_activity(finished, "check"))
        rows = {key: [cell.plain for cell in cells] for key, cells in role_rows(view)}
        self.assertEqual(rows["role:analyst"], ["●", "analyst", "1/2", "0/1"])
        self.assertEqual(rows["role:coordinator"][2], "")  # idle
        self.assertEqual(rows["role:qa"][0], "●")  # reviewing draw
        analyst = render_role(view, "analyst").plain
        self.assertIn("● analyst#2 on draw", analyst)
        self.assertIn("messages to  qa", analyst)
        self.assertIn("reviewed by  qa", analyst)
        qa = render_role(view, "qa").plain
        self.assertIn("reviews      draw", qa)
        self.assertIn("sends back   check → draw", qa)
        self.assertIn("can write    results/draw, .build_wheel/cells/analyst", render_task(view, "draw").plain)  # narrower than its role
        tasks = {key: [cell.plain for cell in cells] for key, cells in task_rows(view)}
        self.assertEqual(tasks["draw"][1:], ["1", "draw", "✎1 20s", "analyst#2"])
        self.assertNotIn("←", " ".join(tasks["check"]))
        self.assertEqual(tasks["survey"][4], "—")
        around = {key: cells[1].plain for key, cells in task_rows(view, "check")}
        self.assertEqual(around, {"project": "", "draw": "↑1", "survey": "2", "check": "3"})
        self.assertEqual(task_rows(view, "draw")[3][1][1].plain, "↓3")
        self.assertIn("review       qa asked for changes in round 1", render_task(view, "draw").plain)
        self.assertIn("✎ round 1: revise: clipped", render_task(view, "draw").plain)
        self.assertIn("no role yet", render_task(view, "survey").plain)

    def test_loading_a_folder_without_a_plan_creates_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            view = load_view(Path(directory))
            self.assertEqual(os.listdir(directory), [])
        self.assertEqual(view.status, "not started")
        self.assertIn("plan not found", view.error)


class AppTests(unittest.IsolatedAsyncioTestCase):
    async def test_an_unaudited_plan_is_visible_but_cannot_start(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_project(root)
            app = BuildWheelApp(root)
            with mock.patch("build_wheel.tui.launch") as launch:
                async with app.run_test(size=(120, 40)) as pilot:
                    self.assertIn("requirements.json", str(app.query_one("#detail-body").render()))
                    self.assertIsNone(app.check_action("start", ()))
                    await pilot.press("s", "s")
                    launch.assert_not_called()

    async def test_before_the_run_the_plan_is_shown_and_start_needs_two_presses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_project(root)
            pass_audit(root, "report")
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

    async def test_c_commands_the_coordinator_without_a_blocked_task(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            make_project(root, **RUNNING)
            store = RunStore(root)
            app = BuildWheelApp(root)
            async with app.run_test(size=(120, 40)) as pilot:
                self.assertFalse(app.check_action("reply", ()))
                await pilot.press("c", "x", "escape", "c", "enter")
                self.assertFalse(store.commands_waiting())
                await pilot.press("c", "c", "q", "x", "enter")
                self.assertEqual(list(store.take_commands(0)), ["cqx"])
                self.assertFalse(store.stop_requested())
                with store.activity.path.open("a") as log:
                    log.write("\n")  # end the fixture's partial line
                store.activity.emit("coordinator_response", role="coordinator", detail="adjusting review")
                store.activity.emit("task_steered", role="coordinator", task="review", detail="after")
                view = load_view(root)
                self.assertIn("adjusting review", render_activity(view, "project"))
                self.assertIn("redirected review", render_activity(view, "project"))
                self.assertIn("redirected review", render_activity(view, "review"))

    async def test_during_the_run_it_follows_the_running_task_and_stop_needs_two_presses(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            make_project(root, **RUNNING)
            app = BuildWheelApp(root)
            async with app.run_test(size=(120, 40)) as pilot:
                self.assertEqual(app.selected, "review")
                tree = app.query_one("#activity")
                self.assertEqual([node.data for node in tree.root.children], [3])  # review's events only
                with (root / ".build_wheel" / "activity.jsonl").open("a") as log:
                    log.write('\n{"time": 23, "event": "agent_tool", "role": "integrator", "task": "review", "detail": "git diff"}\n')
                app.refresh_view()
                self.assertEqual([node.data for node in tree.root.children], [4, 3])
                self.assertIn("git diff", tree.root.children[0].label.plain)
                self.assertIn("Activity · review · 2 events", str(tree.border_title))
                await pilot.press("l", "escape")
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
                await pilot.press("l")
                self.assertEqual(tree.cursor_node.data, 4)
                self.assertIn("--verbose", str(app.query_one("#detail-body").render()))
                self.assertLessEqual(tree.virtual_size.width, tree.size.width)
                with (root / ".build_wheel/activity.jsonl").open("a") as log:
                    log.write("\n" + json.dumps({**tool, "time": 24, "detail": "new output"}) + "\n")
                app.refresh_view()
                await pilot.pause()
                self.assertEqual(tree.cursor_node.data, 4)  # the place being read stays
                self.assertIn("--verbose", str(app.query_one("#detail-body").render()))
                self.assertIn("new output", tree.root.children[0].label.plain)
                await pilot.press("escape", "up", "l", "down")  # build's events: the message it sent
                self.assertEqual(app.selected, "build")
                self.assertIn("qa → coordinator: built and tested  (read at #3 report)", str(app.query_one("#detail-body").render()))

    async def test_folded_calls_open_with_enter_and_stay_open_as_more_arrive(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            calls = [{"time": 23 + n, "event": "agent_tool", "role": "integrator", "task": "review", "detail": f"read {n}.md"} for n in range(3)]
            make_project(root, state=RUNNING["state"], events=[*RUNNING["events"], *calls])
            app = BuildWheelApp(root)
            async with app.run_test(size=(120, 40)) as pilot:
                tree = app.query_one("#activity")
                self.assertEqual([node.data for node in tree.root.children], [(6, 5, 4), 3])
                await pilot.press("l")
                detail = str(app.query_one("#detail-body").render())
                self.assertIn("3 tool calls by integrator on review", detail)
                self.assertIn("read 3", detail)
                self.assertTrue(app.check_action("runtime", ()))  # m: the model of the role that made them
                await pilot.press("enter", "down", "down")
                self.assertEqual(tree.cursor_node.data, 5)
                with (root / ".build_wheel/activity.jsonl").open("a") as log:
                    log.write("\n" + json.dumps({**calls[0], "time": 40}) + "\n")
                app.refresh_view()
                await pilot.pause()
                self.assertEqual([node.data for node in tree.root.children[0].children], [7, 6, 5, 4])
                self.assertEqual(tree.cursor_node.data, 5)
                self.assertLessEqual(tree.virtual_size.width, tree.size.width)

    async def test_a_run_that_is_not_going_refreshes_only_when_its_files_change(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=False):
            root = Path(directory)
            make_project(root, state={"status": "stopped", "run_id": "r1"})
            app = BuildWheelApp(root)
            async with app.run_test(size=(120, 40)) as pilot:
                app._tick()
                with mock.patch.object(app, "refresh_view") as refresh:
                    app._tick()
                    refresh.assert_not_called()
                    await pilot.press("question_mark")
                    make_project(root, state={"status": "completed", "run_id": "r1"}, plan=False)
                    app._tick()
                    refresh.assert_not_called()  # a dialog is open
                    await pilot.press("escape")
                app._tick()
                self.assertEqual(app.view.status, "completed")
                self.assertIn("COMPLETED", str(app.query_one("#status").render()))
                self.assertFalse(app.check_action("resume", ()))

    async def test_activity_and_the_dependency_marks_follow_the_selection(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            make_project(root, **RUNNING)
            app = BuildWheelApp(root)
            async with app.run_test(size=(120, 30)) as pilot:
                tree, table = app.query_one("#activity"), app.query_one("#tasks")
                self.assertEqual([table.get_cell(key, "number").plain for key in ("build", "review", "report")], ["↑1", "2", "↓3"])
                await pilot.press("up")
                self.assertEqual([node.data for node in tree.root.children], [2, 1, 0])
                self.assertEqual([table.get_cell(key, "number").plain for key in ("build", "review", "report")], ["1", "↓2", "3"])
                await pilot.press("up")  # the project row: the run's own events
                self.assertIn("Activity · run", str(tree.border_title))
                await pilot.click("#roles-tab")
                await pilot.press("down")  # coordinator: what it got
                self.assertIn("Activity · coordinator", str(tree.border_title))
                self.assertIn("built and tested", tree.root.children[0].label.plain)

    async def test_clicking_tabs_switches_the_list_and_keeps_row_navigation(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            make_project(root, **RUNNING)
            app = BuildWheelApp(root)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.press("r")
                self.assertEqual(app.selected, "review")
                self.assertTrue(app.follow)
                await pilot.click("#roles-tab")
                await pilot.press("down")
                self.assertEqual(app.selected, "role:coordinator")
                self.assertIn("instance working", str(app.query_one("#detail-body").render()))
                await pilot.click("#tasks-tab")
                await pilot.press("down")
                self.assertEqual(app.selected, "build")
                self.assertEqual(app.query_one("#detail").border_title, "Task")

    async def test_a_proposed_rerun_takes_two_presses_to_approve(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=False):
            root = Path(directory)
            make_project(root, state={"status": "blocked", "run_id": "r1", "completed": ["build"], "proposal": {"gate": "review", "from": "build", "reason": "weak"}})
            app = BuildWheelApp(root)
            with mock.patch("build_wheel.tui.decide", return_value="approved the rerun; continued r1") as decide:
                async with app.run_test(size=(120, 40)) as pilot:
                    self.assertFalse(app.check_action("resume", ()))  # the run waits for the decision, not a plain continue
                    self.assertTrue(app.query_one("#attention").display)
                    self.assertIn("review proposes going back to build · a approves, n keeps the results\nweak", str(app.query_one("#attention-body").render()))
                    await pilot.press("a")
                    decide.assert_not_called()
                    await pilot.press("a")
                    decide.assert_called_once_with(root, "approve")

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
                await pilot.click("#roles-tab")
                await pilot.press("down")  # coordinator, on smart
                self.assertTrue(app.check_action("runtime", ()))
                await pilot.press("m")
                self.assertEqual(app.screen.query_one("#runtime").border_title, "coordinator · model")
                app.refresh_view()  # the timer keeps firing under the dialog
                self.assertFalse(app.check_action("stop", ()))  # keys in the dialog never reach the run
                await pilot.press("down", "enter")
                self.assertEqual(load_plan(plan_path(root)).roles["coordinator"].tier, "fast")
                self.assertIn("pi · fast · model required", str(app.query_one("#detail-body").render()))
                # a model of its own: filter pi's list, pick, then a thinking level
                await pilot.press("m", "down", "down", "down", "enter")
                self.assertEqual(app.screen.query_one("#runtime").border_title, "coordinator · own model · pi")
                await pilot.press("o", "p", "u", "s", "enter", "enter", "down", "down", "down", "down", "enter")
                self.assertEqual(load_plan(plan_path(root)).role_runtime, {"coordinator": {"model": "anthropic/claude-opus-5-5", "thinking": "medium"}})
                self.assertIn("pi · own model · anthropic/claude-opus-5-5 · thinking medium", str(app.query_one("#detail-body").render()))
                await pilot.press("m", "escape")
                self.assertIn("own model", str(app.query_one("#detail-body").render()))
                await pilot.press("m", "up", "up", "up", "up", "enter")  # back on a type, its own model gives way
                self.assertEqual((load_plan(plan_path(root)).roles["coordinator"].tier, load_plan(plan_path(root)).role_runtime), ("smart", {}))
                # the project row sets what each type runs on, for every project by default
                await pilot.click("#tasks-tab")
                self.assertTrue(app.check_action("runtime", ()))
                await pilot.press("m")
                self.assertEqual(app.screen.query_one("#runtime").border_title, "Model types")
                await pilot.press("enter", "a", "s", "t", "r", "a", "enter", "enter", "end", "enter", "enter")
                models = json.loads((Path(directory) / "home" / "models.json").read_text())
                self.assertEqual(models, {"smart": {"model": "openai/gpt-6.3-astra", "thinking": "max"}})
                self.assertIn("openai/gpt-6.3-astra", str(app.screen.query_one("OptionList").get_option_at_index(0).prompt))
                # this project only: a typed id pi doesn't list, saved in the plan
                await pilot.press("down", "enter", "m", "y", "/", "x", "enter", "enter", "enter", "down", "enter")
                self.assertEqual(load_plan(plan_path(root)).tiers, {**models, "fast": {"model": "my/x"}})
                self.assertIn("plan-auditor", str(app.screen.query_one("OptionList").get_option_at_index(3).prompt))
                await pilot.press("end", "enter", "a", "u", "d", "i", "t", "enter", "enter", "enter", "down", "enter")
                self.assertEqual(load_plan(plan_path(root)).tiers["dirty"], {"model": "audit"})
                await pilot.press("escape")
                self.assertFalse((root / ".build_wheel" / "stop.request").exists())

    async def test_t_opens_the_coordinator_that_asked_in_a_rex_pane_or_else_asks_for_a_reply(self):
        asked = {"build": {"session": "r1-coordinator-decide-ab", "reason": "log in to CHARLS"}}
        blocked = dict(
            state={"status": "blocked", "run_id": "r1", "completed": [], "started_at": 0, "asked": asked},
            events=[{"time": 20, "event": "task_blocked", "role": "qa", "task": "build", "detail": "log in to CHARLS"}],
        )
        with tempfile.TemporaryDirectory() as directory, runner(alive=False):
            root = Path(directory)
            make_project(root, **blocked)
            app = BuildWheelApp(root)
            env = {key: value for key, value in os.environ.items() if key != "REX_BLOCK"}
            with mock.patch.dict(os.environ, env, clear=True), mock.patch("build_wheel.tui.reply", return_value="replied") as reply:
                async with app.run_test(size=(120, 40)) as pilot:
                    self.assertIn("build needs you · t to reply", str(app.query_one("#attention-body").render()))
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

    async def test_a_damaged_state_offers_no_start_and_no_reply(self):
        blocked = [{"time": 20, "event": "task_blocked", "role": "qa", "task": "build", "detail": "log in"}]
        with tempfile.TemporaryDirectory() as directory, runner(alive=False):
            root = Path(directory)
            make_project(root, events=blocked)
            pass_audit(root, "report")
            (root / ".build_wheel/state.json").write_text("{")
            app = BuildWheelApp(root)
            async with app.run_test(size=(120, 40)):
                for action in ("start", "resume", "reply"):
                    self.assertFalse(app.check_action(action, ()))

    async def test_an_editor_that_is_not_installed_is_reported(self):
        for editor in ("no-such-editor", "vi '"):
            with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {"VISUAL": editor}):
                root = Path(directory)
                make_project(root)
                app = BuildWheelApp(root)
                async with app.run_test(size=(120, 40)) as pilot:
                    with mock.patch.object(app, "suspend", contextlib.nullcontext), mock.patch.object(app, "notify") as notify:
                        await pilot.press("e")
                    self.assertIn("Can't open the editor", notify.call_args.args[0])

    async def test_help_explains_the_symbols_and_keys_and_the_lists_have_headers(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=True):
            root = Path(directory)
            make_project(root, **RUNNING)
            app = BuildWheelApp(root)
            async with app.run_test(size=(80, 24)) as pilot:
                table = app.query_one("#tasks")
                self.assertEqual([column.label.plain for column in table.ordered_columns], ["", "#", "Task", "↻ ✎ Time", "Role"])
                self.assertFalse(app.query_one("#attention").display)  # nothing waits for a person
                await pilot.press("question_mark")
                self.assertIsInstance(app.screen, HelpScreen)
                text = str(app.screen.query_one("#help Static").render())
                self.assertIn("⊘  blocked: waits for you", text)
                self.assertIn("Start run / Continue run", text)
                await pilot.press("question_mark")
                self.assertNotIsInstance(app.screen, ModalScreen)

    async def test_a_long_question_leaves_room_for_the_task_list_on_a_small_terminal(self):
        blocked = [{"time": 20, "event": "task_blocked", "role": "qa", "task": "build", "detail": "log in " * 200}]
        with tempfile.TemporaryDirectory() as directory, runner(alive=False):
            root = Path(directory)
            make_project(root, state={"status": "blocked", "run_id": "r1"}, events=blocked)
            app = BuildWheelApp(root)
            async with app.run_test(size=(80, 24)) as pilot:
                self.assertGreaterEqual(app.query_one("#main").size.height, 10)
                await pilot.press("l")
                await pilot.pause()
                self.assertGreaterEqual(app.query_one("#main").size.height, 8)

    async def test_a_crashed_run_offers_continue(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=False):
            root = Path(directory)
            make_project(root, **RUNNING)
            pass_audit(root, "report")
            app = BuildWheelApp(root)
            with mock.patch("build_wheel.tui.launch", return_value=("r1", mock.Mock())) as launch:
                async with app.run_test(size=(120, 40)) as pilot:
                    self.assertTrue(app.check_action("resume", ()))
                    self.assertFalse(app.check_action("start", ()))
                    await pilot.press("s", "s")
                    launch.assert_called_once_with(root)


if __name__ == "__main__":
    unittest.main()
