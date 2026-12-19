import tempfile
import unittest
from pathlib import Path

from build_wheel.activity import RunStore
from build_wheel.graph import RunEngine
from build_wheel.models import Plan
from build_wheel.plan import template_plan
from build_wheel.runner import AgentResult, FakeRunner


class GraphTests(unittest.TestCase):
    def make_plan(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["tasks"] = [
            {"id": "first", "role": "qa", "prompt": "first"},
            {"id": "second", "role": "git", "prompt": "second", "depends_on": ["first"]},
        ]
        return Plan.from_dict(data)

    def test_graph_runs_tasks_in_dependency_order(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = FakeRunner([AgentResult(0, "", ""), AgentResult(0, "", "")])
            result = RunEngine(root, self.make_plan(), runner, "run1").run()
            self.assertEqual(result["status"], "completed")
            self.assertEqual([item.task.id for item in runner.requests], ["first", "second"])
            self.assertEqual(RunStore(root).load()["completed"], ["first", "second"])

    def test_messages_are_routed_only_to_allowed_contacts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = template_plan()
            data["project"] = {"brief": "demo", "acceptance": ["works"]}
            data["tasks"] = [{"id": "one", "role": "qa", "prompt": "send"}]
            runner = FakeRunner([AgentResult(0, 'BUILD_WHEEL_MESSAGE {"to":"coordinator","body":"done"}', "")])
            RunEngine(root, Plan.from_dict(data), runner, "run1").run()
            messages = (root / ".build_wheel" / "messages.json").read_text()
            self.assertIn("done", messages)

    def test_failed_task_is_sent_through_recovery_and_retried(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = self.make_plan()
            runner = FakeRunner(
                [
                    AgentResult(1, "", "temporary failure"),
                    AgentResult(0, 'BUILD_WHEEL_RECOVERY {"action":"continue"}', ""),
                    AgentResult(0, "", ""),
                    AgentResult(0, "", ""),
                ]
            )
            result = RunEngine(root, plan, runner, "run1").run()
            self.assertEqual(result["status"], "completed")
            self.assertEqual([item.task.id for item in runner.requests], ["first", "recovery-first", "first", "second"])

    def test_coordinator_can_add_an_existing_role_task(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = template_plan()
            data["project"] = {"brief": "demo", "acceptance": ["works"]}
            data["tasks"] = [{"id": "coordinate", "role": "coordinator", "prompt": "decompose"}]
            runner = FakeRunner(
                [
                    AgentResult(0, 'BUILD_WHEEL_TASK {"id":"new-task","role":"qa","prompt":"check"}', ""),
                    AgentResult(0, "", ""),
                ]
            )
            result = RunEngine(root, Plan.from_dict(data), runner, "run1").run()
            self.assertEqual(result["status"], "completed")
            self.assertEqual([item.task.id for item in runner.requests], ["coordinate", "new-task"])
            self.assertIn("new-task", RunStore(root).load()["completed"])


if __name__ == "__main__":
    unittest.main()
