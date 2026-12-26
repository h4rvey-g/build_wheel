import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from audit_fixture import pass_audit, verdict

from build_wheel.activity import RunStore
from build_wheel.cli import main
from build_wheel.runner import SubprocessRunner

# the user's own ~/.build_wheel/models.json stays out of the tests
mock.patch("build_wheel.plan.models_path", return_value=Path(tempfile.mkdtemp()) / "models.json").start()


def make_checked_project(root: Path, tasks=()) -> None:
    if not (root / ".build_wheel" / "plan.json").exists():
        main(["init", str(root)])
    plan = json.loads((root / ".build_wheel" / "plan.json").read_text())
    plan["project"] = {"brief": "demo", "acceptance": ["works"]}
    plan["roles"]["coordinator"]["prompt"] = "Coordinate. Secret: the whole job."
    plan["tasks"] = list(tasks) or [
        {"id": "build", "role": "integrator", "prompt": "build"},
        {"id": "verify", "role": "qa", "prompt": "verify", "depends_on": ["build"], "gate": {"may_rerun_from": ["build"]}},
    ]
    (root / ".build_wheel" / "plan.json").write_text(json.dumps(plan))
    if plan["tasks"][-1].get("gate"):
        pass_audit(root, "verify")


class CliTests(unittest.TestCase):
    def test_init_then_check_blocks_the_unedited_template(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(main(["init", str(root)]), 0)
            self.assertEqual(main(["check", str(root)]), 2)
            make_checked_project(root)
            with mock.patch.object(SubprocessRunner, "run", return_value=verdict()):
                self.assertEqual(main(["check", str(root)]), 0)
                self.assertEqual(main(["prepare", str(root)]), 0)  # old name still works
            self.assertEqual(main(["status", str(root)]), 0)

    def test_check_without_a_plan_creates_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(main(["check", directory]), 2)
            self.assertEqual(os.listdir(directory), [])

    def test_start_refuses_a_live_run_and_continues_a_crashed_one(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_checked_project(root)
            (root / ".build_wheel" / "state.json").write_text(json.dumps({"status": "running", "run_id": "r1"}))
            with mock.patch("build_wheel.cli.subprocess.Popen") as popen:
                popen.return_value.pid = 4242
                with mock.patch.object(RunStore, "runner_alive", return_value=True):
                    self.assertEqual(main(["start", str(root)]), 2)
                popen.assert_not_called()
                with mock.patch.object(RunStore, "runner_alive", return_value=False):
                    self.assertEqual(main(["resume", str(root)]), 0)  # old name still works
                popen.assert_called_once()
            self.assertEqual((root / ".build_wheel" / "pid").read_text(), "4242\n")

    def test_approve_and_reject_answer_a_proposed_rerun_and_continue_a_paused_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_checked_project(root)
            state = root / ".build_wheel" / "state.json"
            state.write_text(json.dumps({"status": "blocked", "run_id": "r1"}))
            self.assertEqual(main(["approve", str(root)]), 2)  # nothing proposed
            state.write_text(json.dumps({"status": "blocked", "run_id": "r1", "proposal": {"gate": "g", "from": "a", "reason": "r"}}))
            with mock.patch("build_wheel.cli.subprocess.Popen") as popen, mock.patch.object(RunStore, "runner_alive", return_value=False):
                popen.return_value.pid = 4242
                self.assertEqual(main(["reject", str(root)]), 0)
                popen.assert_called_once()
            self.assertEqual(RunStore(root).take_decision(), "reject")

    def test_steer_only_queues_nonempty_commands_for_this_live_run(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch("build_wheel.cli.launch") as launch:
            root = Path(directory)
            make_checked_project(root)
            store = RunStore(root)
            command = ["steer", directory, "  redirect build  "]
            self.assertEqual(main(command), 2)
            store.save({"status": "running", "run_id": "r1", "started_at": 123})
            with mock.patch.object(RunStore, "runner_alive", return_value=False):
                self.assertEqual(main(command), 2)
            with mock.patch.object(RunStore, "runner_alive", return_value=True):
                self.assertEqual(main(["steer", directory, "  "]), 2)
                self.assertEqual(main(command), 0)
                self.assertEqual(main(["steer", directory, "and verify"]), 0)
                store.request_stop()
                self.assertEqual(main(command), 2)
            self.assertEqual(list(store.take_commands(123)), ["redirect build", "and verify"])
            self.assertFalse(store.commands_waiting())
            launch.assert_not_called()

    def test_reply_answers_an_unfinished_task_and_continues_a_paused_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_checked_project(
                root,
                tasks=[
                    {"id": "fetch", "role": "integrator", "prompt": "x"},
                    {"id": "verify", "role": "qa", "prompt": "y", "depends_on": ["fetch"], "gate": {"may_rerun_from": ["fetch"]}},
                ],
            )
            (root / ".build_wheel" / "state.json").write_text(json.dumps({"status": "blocked", "run_id": "r1", "completed": []}))
            self.assertEqual(main(["reply", str(root), "nope", "hi"]), 2)
            self.assertFalse(RunStore(root).replies_waiting())
            with mock.patch("build_wheel.cli.subprocess.Popen") as popen, mock.patch.object(RunStore, "runner_alive", return_value=False):
                popen.return_value.pid = 4242
                self.assertEqual(main(["reply", str(root), "fetch", " use the 2018 wave "]), 0)
                popen.assert_called_once()
            self.assertEqual(RunStore(root).take_replies(), [("fetch", "use the 2018 wave")])

    def test_attach_opens_the_coordinator_session_that_asked_and_only_a_reply_there_continues_the_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()  # the CLI resolves the project path: /var is /private/var on macOS
            sessions = root / "sessions"
            make_checked_project(root, tasks=[{"id": "fetch", "role": "qa", "prompt": "x"}, {"id": "other", "role": "qa", "prompt": "y"}])
            asked = {"fetch": {"session": "r1-coordinator-decide-ab", "reason": "log in"}}
            (root / ".build_wheel" / "state.json").write_text(json.dumps({"status": "blocked", "run_id": "r1", "completed": [], "asked": asked}))
            sessions.mkdir()
            seen = []

            def person(writes: bool):
                """Stands in for interactive pi: checks the attach is held, then writes to the agent or leaves."""
                message = json.dumps({"type": "message", "message": {"role": "user", "content": "logged in"}})
                script = f"open({str(sessions / 't_r1-coordinator-decide-ab.jsonl')!r}, 'a').write({message!r} + '\\n')" if writes else "pass"

                def sandboxed(runner, request, role, project_root, runtime_dir, interactive=False):
                    seen.append((request.session_id, interactive, [live for _, _, live in RunStore(root).attaches()]))
                    return [sys.executable, "-c", script], dict(os.environ)

                return sandboxed

            with (
                mock.patch("build_wheel.cli.SubprocessRunner.session_dir", return_value=sessions),
                mock.patch("build_wheel.cli.launch", return_value=("r1", None)) as launch,
                mock.patch.object(RunStore, "runner_alive", return_value=False),
            ):
                with mock.patch("build_wheel.cli.SubprocessRunner.sandboxed", person(False)):
                    self.assertEqual(main(["attach", str(root), "fetch"]), 0)
                launch.assert_not_called()  # left without a word: it still waits
                self.assertEqual(RunStore(root).attaches(), [])
                with mock.patch("build_wheel.cli.SubprocessRunner.sandboxed", person(True)):
                    self.assertEqual(main(["attach", str(root), "fetch"]), 0)
                launch.assert_called_once_with(root)
            [(task, record, live)] = RunStore(root).attaches()
            self.assertEqual((task, record["role"], record["turns"], live), ("fetch", "coordinator", 0, False))  # left for the runner
            events = [json.loads(line)["event"] for line in (root / ".build_wheel" / "activity.jsonl").read_text().splitlines()]
            self.assertEqual(events, ["user_attached", "user_detached", "user_attached"])
            self.assertEqual(seen[0][:2], ("r1-coordinator-decide-ab", True))
            self.assertEqual(main(["attach", str(root), "nope"]), 2)
            self.assertEqual(main(["attach", str(root), "other"]), 2)  # no coordinator asked about it
            # a coordinator task is working now: no second coordinator beside it
            make_checked_project(root, tasks=[{"id": "fetch", "role": "qa", "prompt": "x"}, {"id": "tidy", "role": "coordinator", "prompt": "y"}])
            with (root / ".build_wheel" / "activity.jsonl").open("a") as log:
                log.write(json.dumps({"event": "task_started", "role": "coordinator", "task": "tidy"}) + "\n")
            with mock.patch.object(RunStore, "runner_alive", return_value=True), mock.patch("build_wheel.cli.subprocess.run") as run:
                self.assertEqual(main(["attach", str(root), "fetch"]), 2)
                run.assert_not_called()

    def test_on_a_mac_the_runner_keeps_the_machine_awake_until_it_exits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_checked_project(root)
            audit_id = json.loads((root / ".build_wheel/plan-audit.json").read_text())["audit_id"]
            RunStore(root).save({"audit_id": audit_id, "run_id": "r1"})
            with (
                mock.patch("build_wheel.cli.sys.platform", "darwin"),
                mock.patch("build_wheel.cli.subprocess.Popen") as popen,
                mock.patch("build_wheel.cli.RunEngine.run", return_value={"status": "stopped"}),
            ):
                self.assertEqual(main(["_run", str(root)]), 1)
            self.assertEqual(popen.call_args.args[0], ["caffeinate", "-i", "-w", str(os.getpid())])

    def test_status_reports_a_run_whose_runner_died(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_checked_project(root)
            (root / ".build_wheel" / "state.json").write_text(json.dumps({"status": "running", "run_id": "r1"}))
            output = io.StringIO()
            with redirect_stdout(output):
                main(["status", str(root)])
            self.assertEqual(json.loads(output.getvalue())["status"], "runner exited")

    def test_a_live_pid_only_counts_if_it_is_this_projects_runner(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".build_wheel").mkdir()
            store = RunStore(root)
            store.pid_path.write_text(f"{os.getpid()}\n")  # alive, but not a runner: a recycled pid
            self.assertFalse(store.runner_alive())
            runner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "build_wheel.cli", "_run", str(root)])
            try:
                store.pid_path.write_text(f"{runner.pid}\n")
                self.assertTrue(store.runner_alive())
            finally:
                runner.kill()
                runner.wait()
            self.assertFalse(store.runner_alive())


if __name__ == "__main__":
    unittest.main()
