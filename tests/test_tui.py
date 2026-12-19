import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from build_wheel.activity import RunStore
from build_wheel.models import Plan
from build_wheel.plan import plan_path, save_plan, template_plan
from build_wheel.tui import BuildWheelApp, load_view, render_activity, render_header, render_task


def make_project(root: Path, state=None, events=()) -> None:
    data = template_plan()
    data["project"] = {"brief": "demo project", "acceptance": ["checks pass"]}
    data["tasks"] = [
        {"id": "build", "role": "qa", "prompt": "build it"},
        {"id": "review", "role": "git", "prompt": "review it", "depends_on": ["build"]},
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
        {"time": 22, "event": "task_started", "role": "git", "task": "review", "detail": ""},
    ],
)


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
        self.assertIn("● review · git · 1m00s", render_header(view).plain)
        activity = render_activity(view).plain
        self.assertTrue(activity.split("\n")[0].endswith("git started review"))  # newest first
        self.assertIn("qa → coordinator: built and tested  (read at #3 report)", activity)
        self.assertNotIn("qa →", render_activity(view, role="git").plain)
        self.assertIn("qa (no later task sure to read it)", render_task(view, "report").plain)  # no qa task depends on report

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
                    {"time": 20, "event": "task_blocked", "role": "qa", "task": "build", "detail": "log in to CHARLS"},
                ],
            )
            view = load_view(root)
        self.assertEqual(view.tasks[0].status, "blocked")
        self.assertIn("build needs: log in to CHARLS", render_header(view).plain)
        self.assertIn("blocked on   log in to CHARLS", render_task(view, "build").plain)
        self.assertIn("qa is blocked on build, needs: log in to CHARLS", render_activity(view).plain)

    def test_task_detail_shows_collaboration_context(self):
        with tempfile.TemporaryDirectory() as directory, runner(alive=False):
            root = Path(directory)
            data = template_plan()
            data["project"] = {"brief": "demo", "acceptance": ["checks pass"]}
            data["collaborations"] = {
                "auth": {"owner": "coordinator", "participants": ["coordinator", "qa"]}
            }
            data["tasks"] = [
                {"id": "build", "role": "qa", "prompt": "build", "collaboration_id": "auth"},
                {"id": "report", "role": "coordinator", "prompt": "report", "depends_on": ["build"], "collaboration_id": "auth"},
            ]
            save_plan(plan_path(root), Plan.from_dict(data))
            view = load_view(root)
        detail = render_task(view, "report").plain
        self.assertIn("collaboration auth", detail)
        self.assertIn("needs        ○ build", detail)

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
