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

from build_wheel.activity import RunStore
from build_wheel.cli import main


def make_checked_project(root: Path) -> None:
    if not (root / ".build_wheel" / "plan.json").exists():
        main(["init", str(root)])
    plan = json.loads((root / ".build_wheel" / "plan.json").read_text())
    plan["project"] = {"brief": "demo", "acceptance": ["works"]}
    plan["roles"]["coordinator"]["prompt"] = "Coordinate. Secret: the whole job."
    (root / ".build_wheel" / "plan.json").write_text(json.dumps(plan))


class CliTests(unittest.TestCase):
    def test_init_then_check_blocks_the_unedited_template(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(main(["init", str(root)]), 0)
            self.assertEqual(main(["check", str(root)]), 2)
            make_checked_project(root)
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
