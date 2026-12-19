import json
import tempfile
import unittest
from pathlib import Path

from build_wheel.activity import RunStore
from build_wheel.graph import RunEngine
from build_wheel.models import Plan, run_order
from build_wheel.plan import template_plan
from build_wheel.runner import AgentResult, FakeRunner


def read_events(root: Path) -> list[dict]:
    return [json.loads(line) for line in RunStore(root).activity.path.read_text().splitlines()]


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

    def test_run_order_matches_the_engine_schedule(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["tasks"] = [
            {"id": "c", "role": "qa", "prompt": "c", "depends_on": ["b"]},
            {"id": "b", "role": "git", "prompt": "b", "depends_on": ["a"]},
            {"id": "d", "role": "qa", "prompt": "d"},
            {"id": "a", "role": "git", "prompt": "a"},
        ]
        plan = Plan.from_dict(data)
        with tempfile.TemporaryDirectory() as directory:
            runner = FakeRunner()
            RunEngine(Path(directory), plan, runner, "run1").run()
        self.assertEqual([request.task.id for request in runner.requests], [task.id for task in run_order(plan.tasks)])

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
            sent = [event for event in read_events(root) if event["event"] == "message_sent"]
            self.assertEqual([(event["to"], event["detail"]) for event in sent], [("coordinator", "done")])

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

    def test_recovery_is_told_which_task_failed(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        # listed out of run order: "a" runs first although "b" comes first in the list
        data["tasks"] = [{"id": "b", "role": "git", "prompt": "b", "depends_on": ["a"]}, {"id": "a", "role": "qa", "prompt": "a"}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = FakeRunner([AgentResult(1, "", "boom"), AgentResult(0, 'BUILD_WHEEL_RECOVERY {"action":"continue"}', "")])
            RunEngine(root, Plan.from_dict(data), runner, "run1").run()
            self.assertEqual(runner.requests[1].task.id, "recovery-a")
            self.assertIn("failed task 'a'", runner.requests[1].task.prompt)
            self.assertIn(("recovery_retry", "a"), [(event["event"], event["task"]) for event in read_events(root)])

    def test_a_task_that_keeps_failing_stops_the_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            retry = AgentResult(0, 'BUILD_WHEEL_RECOVERY {"action":"continue"}', "")
            failure = AgentResult(1, "", "boom")
            runner = FakeRunner([failure, retry, failure, retry, failure, retry, AgentResult(0, "", "")])
            result = RunEngine(root, self.make_plan(), runner, "run1").run()
            self.assertEqual(result["status"], "failed")
            self.assertEqual([item.task.id for item in runner.requests], ["first", "recovery-first"] * 2 + ["first"])
            self.assertIn("gave up after 3 attempts", read_events(root)[-2]["detail"])

    def test_a_stop_requested_during_a_failing_task_skips_recovery(self):
        class StopWhileRunning(FakeRunner):
            def run(self, request, role, project_root, runtime_dir):
                RunStore(project_root).request_stop()
                return super().run(request, role, project_root, runtime_dir)

        with tempfile.TemporaryDirectory() as directory:
            runner = StopWhileRunning([AgentResult(1, "", "boom")])
            result = RunEngine(Path(directory), self.make_plan(), runner, "run1").run()
            self.assertEqual(result["status"], "stopped")
            self.assertEqual([item.task.id for item in runner.requests], ["first"])

    def test_coordinator_can_add_an_existing_role_task(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = template_plan()
            data["project"] = {"brief": "demo", "acceptance": ["works"]}
            data["tasks"] = [{"id": "coordinate", "role": "coordinator", "prompt": "decompose"}]
            output = "\n".join(
                [
                    'BUILD_WHEEL_TASK {"id":"new-task","role":"qa","prompt":"check"}',
                    'BUILD_WHEEL_TASK {"id":"orphan","role":"qa","prompt":"x","depends_on":["missing"]}',
                ]
            )
            runner = FakeRunner([AgentResult(0, output, ""), AgentResult(0, "", "")])
            result = RunEngine(root, Plan.from_dict(data), runner, "run1").run()
            self.assertEqual(result["status"], "completed")
            self.assertEqual([item.task.id for item in runner.requests], ["coordinate", "new-task"])
            self.assertIn("new-task", RunStore(root).load()["completed"])


if __name__ == "__main__":
    unittest.main()
