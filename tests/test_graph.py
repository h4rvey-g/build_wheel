import json
import tempfile
import threading
import time
import unittest
from collections import Counter
from pathlib import Path

from build_wheel.activity import RunStore
from build_wheel.graph import RunEngine
from build_wheel.models import Plan, run_order
from build_wheel.plan import template_plan
from build_wheel.runner import WORKING_RULES, AgentResult, FakeRunner


def read_events(root: Path) -> list[dict]:
    return [json.loads(line) for line in RunStore(root).activity.path.read_text().splitlines()]


class TrackingRunner(FakeRunner):
    """Answers per task id after a delay, and records the most agents that ran at once."""

    def __init__(self, results=None, delays=None):
        super().__init__()
        self.by_task, self.delays = results or {}, delays or {}
        self.active = self.most = 0
        self.lock = threading.Lock()

    def run(self, request, role, project_root, runtime_dir):
        with self.lock:
            self.requests.append(request)
            self.active += 1
            self.most = max(self.most, self.active)
        time.sleep(self.delays.get(request.task.id, 0.2))
        with self.lock:
            self.active -= 1
        return self.by_task.get(request.task.id, AgentResult(0, "", ""))


def parallel_plan(writes: dict[str, str], tasks: list[dict], parallel: int = 3) -> Plan:
    """Roles named after what they write, without a recovery role."""
    data = template_plan()
    data["project"] = {"brief": "demo", "acceptance": ["works"]}
    data["runtime"]["parallel"] = parallel
    data["roles"] = {name: {"prompt": name, "permissions": {"write": [path]}} for name, path in writes.items()}
    data["tasks"] = tasks
    return Plan.from_dict(data)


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
        data["runtime"]["parallel"] = 1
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
            self.assertTrue(all(request.prompt.startswith(WORKING_RULES) for request in runner.requests))  # worker and recovery alike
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

    def test_a_blocked_task_stops_the_run_without_recovery_and_reruns_on_continue(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            blocked = AgentResult(0, 'BUILD_WHEEL_BLOCKED {"reason":"log in to CHARLS"}', "")
            runner = FakeRunner([blocked])
            result = RunEngine(root, self.make_plan(), runner, "run1").run()
            self.assertEqual(result["status"], "blocked")
            self.assertEqual([item.task.id for item in runner.requests], ["first"])
            self.assertIn(("task_blocked", "log in to CHARLS"), [(event["event"], event["detail"]) for event in read_events(root)])
            self.assertEqual(RunStore(root).load()["completed"], [])
            runner = FakeRunner()
            self.assertEqual(RunEngine(root, self.make_plan(), runner, "run1").run()["status"], "completed")
            self.assertEqual([item.task.id for item in runner.requests], ["first", "second"])

    def test_a_resumed_role_is_shown_each_message_once_and_again_after_a_failed_attempt(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["tasks"] = [
            {"id": "send", "role": "qa", "prompt": "send"},
            {"id": "c1", "role": "coordinator", "prompt": "read", "depends_on": ["send"]},
            {"id": "c2", "role": "coordinator", "prompt": "read again", "depends_on": ["c1"]},
        ]
        retry = AgentResult(0, 'BUILD_WHEEL_RECOVERY {"action":"continue"}', "")
        with tempfile.TemporaryDirectory() as directory:
            runner = FakeRunner(
                [AgentResult(0, 'BUILD_WHEEL_MESSAGE {"to":"coordinator","body":"built"}', ""), AgentResult(1, "", "boom"), retry]
            )
            RunEngine(Path(directory), Plan.from_dict(data), runner, "run1").run()
        prompts = {}
        for request in runner.requests:
            prompts.setdefault(request.task.id, []).append(request.prompt)
        self.assertEqual(["built" in prompt for prompt in prompts["c1"]], [True, True])  # the failed attempt doesn't count
        self.assertNotIn("built", prompts["c2"][0])

    def test_dropped_marker_lines_are_logged_with_the_reason(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["roles"]["qa"]["permissions"]["contact"] = ["coordinator"]
        data["tasks"] = [{"id": "one", "role": "qa", "prompt": "send"}]
        output = "\n".join(
            [
                'BUILD_WHEEL_MESSAGE {"to":"git","body":"psst"}',
                "BUILD_WHEEL_MESSAGE hello",
                'BUILD_WHEEL_TASK {"id":"extra","role":"qa","prompt":"more"}',
            ]
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            RunEngine(root, Plan.from_dict(data), FakeRunner([AgentResult(0, output, "")]), "run1").run()
            rejected = [event["detail"] for event in read_events(root) if event["event"] == "marker_rejected"]
        self.assertEqual(len(rejected), 3)
        self.assertIn("'git' is not an allowed contact", rejected[0])
        self.assertIn("not a JSON object", rejected[1])
        self.assertIn("only the coordinator can add tasks", rejected[2])

    def test_a_malformed_recovery_decision_is_logged(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = FakeRunner([AgentResult(1, "", "boom"), AgentResult(0, 'BUILD_WHEEL_RECOVERY {"action":"retry"}', "")])
            RunEngine(root, self.make_plan(), runner, "run1").run()
            rejected = [event for event in read_events(root) if event["event"] == "marker_rejected"]
        self.assertEqual([(event["role"], event["task"]) for event in rejected], [("recovery", "recovery-first")])

    def test_independent_tasks_run_at_once_up_to_the_parallel_limit(self):
        plan = parallel_plan(
            {"api": "src", "docs": "docs", "tests": "tests"},
            [{"id": "a", "role": "api", "prompt": "a"}, {"id": "d", "role": "docs", "prompt": "d"}, {"id": "t", "role": "tests", "prompt": "t"}],
            parallel=2,
        )
        with tempfile.TemporaryDirectory() as directory:
            runner = TrackingRunner()
            result = RunEngine(Path(directory), plan, runner, "run1").run()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(runner.most, 2)

    def test_tasks_that_share_a_role_or_a_write_path_never_overlap(self):
        plan = parallel_plan(
            {"app": "src", "api": "src/api"},
            [{"id": "a1", "role": "app", "prompt": "x"}, {"id": "a2", "role": "app", "prompt": "y"}, {"id": "b", "role": "api", "prompt": "z"}],
        )
        with tempfile.TemporaryDirectory() as directory:
            runner = TrackingRunner(delays={"a1": 0.1, "a2": 0.1, "b": 0.1})
            result = RunEngine(Path(directory), plan, runner, "run1").run()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(runner.most, 1)

    def test_collaboration_subtasks_wait_for_all_dependencies_and_receive_handoffs(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["collaborations"] = {
            "auth": {"owner": "coordinator", "participants": ["coordinator", "git", "qa"]}
        }
        data["tasks"] = [
            {"id": "backend", "role": "git", "prompt": "backend", "collaboration_id": "auth"},
            {"id": "frontend", "role": "qa", "prompt": "frontend", "collaboration_id": "auth"},
            {
                "id": "integration",
                "role": "coordinator",
                "prompt": "integrate",
                "depends_on": ["backend", "frontend"],
                "collaboration_id": "auth",
            },
        ]
        runner = TrackingRunner(
            {
                "backend": AgentResult(
                    0,
                    'BUILD_WHEEL_MESSAGE {"to":"coordinator","body":"backend ready","type":"artifact"}',
                    "",
                ),
                "frontend": AgentResult(
                    0,
                    'BUILD_WHEEL_MESSAGE {"to":"coordinator","body":"frontend ready","type":"artifact"}',
                    "",
                ),
            },
            delays={"backend": 0.05, "frontend": 0.1},
        )
        with tempfile.TemporaryDirectory() as directory:
            result = RunEngine(Path(directory), Plan.from_dict(data), runner, "run1").run()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(runner.requests[-1].task.id, "integration")
        self.assertEqual(runner.requests[-1].task.collaboration_id, "auth")
        self.assertIn("backend ready", runner.requests[-1].prompt)
        self.assertIn("frontend ready", runner.requests[-1].prompt)
        self.assertRegex(runner.requests[-1].prompt, r"id=[0-9a-f]{12}")
        self.assertEqual({request.task.id for request in runner.requests[:2]}, {"backend", "frontend"})

    def test_a_message_that_arrives_while_the_recipient_runs_is_kept_for_its_next_task(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["tasks"] = [
            {"id": "send1", "role": "qa", "prompt": "x"},
            {"id": "c1", "role": "coordinator", "prompt": "x", "depends_on": ["send1"]},
            {"id": "send2", "role": "git", "prompt": "x", "depends_on": ["send1"]},
            {"id": "c2", "role": "coordinator", "prompt": "x", "depends_on": ["c1", "send2"]},
        ]
        runner = TrackingRunner(
            {
                "send1": AgentResult(0, 'BUILD_WHEEL_MESSAGE {"to":"coordinator","body":"first"}', ""),
                "send2": AgentResult(0, 'BUILD_WHEEL_MESSAGE {"to":"coordinator","body":"second"}', ""),
            },
            delays={"send1": 0.05, "c1": 0.4, "send2": 0.1, "c2": 0.05},
        )
        with tempfile.TemporaryDirectory() as directory:
            RunEngine(Path(directory), Plan.from_dict(data), runner, "run1").run()
        prompts = {request.task.id: request.prompt for request in runner.requests}
        self.assertIn("first", prompts["c1"])
        self.assertNotIn("second", prompts["c1"])  # sent while c1 was already running
        self.assertIn("second", prompts["c2"])
        self.assertNotIn("first", prompts["c2"])

    def test_dynamic_subtasks_inherit_the_parent_collaboration(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["collaborations"] = {"auth": {"owner": "coordinator", "participants": ["coordinator", "qa"]}}
        data["tasks"] = [{"id": "coordinate", "role": "coordinator", "prompt": "decompose", "collaboration_id": "auth"}]
        output = 'BUILD_WHEEL_TASK {"id":"child","role":"qa","prompt":"check"}'
        runner = FakeRunner([AgentResult(0, output, ""), AgentResult(0, "", "")])
        with tempfile.TemporaryDirectory() as directory:
            result = RunEngine(Path(directory), Plan.from_dict(data), runner, "run1").run()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(runner.requests[1].task.collaboration_id, "auth")
        self.assertEqual(runner.requests[1].task.depends_on, ("coordinate",))

    def test_a_blocked_task_holds_only_the_tasks_that_depend_on_it(self):
        plan = parallel_plan(
            {"data": "data", "docs": "docs"},
            [
                {"id": "fetch", "role": "data", "prompt": "x"},
                {"id": "write", "role": "docs", "prompt": "y"},
                {"id": "analyse", "role": "docs", "prompt": "z", "depends_on": ["fetch"]},
            ],
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = TrackingRunner({"fetch": AgentResult(0, 'BUILD_WHEEL_BLOCKED {"reason":"log in"}', "")})
            result = RunEngine(root, plan, runner, "run1").run()
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(RunStore(root).load()["completed"], ["write"])
        self.assertNotIn("analyse", [request.task.id for request in runner.requests])

    def test_a_task_that_gives_up_stops_new_launches_but_running_tasks_finish(self):
        plan = parallel_plan(
            {"app": "src", "docs": "docs"},
            [
                {"id": "bad", "role": "app", "prompt": "x"},
                {"id": "slow", "role": "docs", "prompt": "y"},
                {"id": "later", "role": "app", "prompt": "z", "depends_on": ["slow"]},
            ],
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = TrackingRunner({"bad": AgentResult(1, "", "boom")}, delays={"bad": 0.05, "slow": 0.4})
            result = RunEngine(root, plan, runner, "run1").run()  # no recovery role, so the first failure is final
            self.assertEqual(result["status"], "failed")
            self.assertEqual(RunStore(root).load()["completed"], ["slow"])
        self.assertNotIn("later", [request.task.id for request in runner.requests])


class ScriptedRunner(FakeRunner):
    """Answers each call from a queue per (task, role) or per task, after a delay; records the most agents at once."""

    def __init__(self, outputs=None, delays=None):
        super().__init__()
        self.outputs = {key: list(value) for key, value in (outputs or {}).items()}
        self.delays = delays or {}
        self.active = self.most = 0
        self.lock = threading.Lock()

    def run(self, request, role, project_root, runtime_dir):
        with self.lock:
            self.requests.append(request)
            self.active += 1
            self.most = max(self.most, self.active)
            queue = self.outputs.get((request.task.id, request.role_name)) or self.outputs.get(request.task.id)
            output = queue.pop(0) if queue else ""
        time.sleep(self.delays.get(request.task.id, 0.01))
        with self.lock:
            self.active -= 1
        return AgentResult(0, output, "")


def study_plan(tasks: list[dict]) -> Plan:
    """The template roles plus an analyst with two instances and a figure auditor."""
    data = template_plan()
    data["project"] = {"brief": "demo", "acceptance": ["works"]}
    data["roles"]["analyst"] = {"prompt": "analyse", "instances": 2, "permissions": {"write": ["results"]}}
    data["roles"]["audit"] = {"prompt": "audit figures", "permissions": {"write": ["reviews"]}}
    data["tasks"] = tasks
    return Plan.from_dict(data)


VERDICT = 'BUILD_WHEEL_REVIEW {"verdict":"%s","notes":"%s"}'


class ExtensionTests(unittest.TestCase):
    def test_a_reviewed_task_goes_back_and_forth_until_the_reviewer_passes_it(self):
        plan = study_plan(
            [
                {"id": "draw", "role": "analyst", "prompt": "draw", "write": ["results/draw"], "review": {"by": "audit", "prompt": "check fonts"}},
                {"id": "report", "role": "qa", "prompt": "report", "depends_on": ["draw"]},
            ]
        )
        verdicts = [VERDICT % ("revise", "axis label clipped"), VERDICT % ("revise", "legend repeats"), VERDICT % ("pass", "")]
        runner = ScriptedRunner({("draw", "audit"): verdicts})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = RunEngine(root, plan, runner, "run1").run()
            events = read_events(root)
        self.assertEqual(result["status"], "completed")
        self.assertEqual([(item.task.id, item.role_name) for item in runner.requests], [("draw", "analyst"), ("draw", "audit")] * 3 + [("report", "qa")])
        work = [item for item in runner.requests if item.role_name == "analyst"]
        self.assertEqual({item.session_id for item in work}, {"run1-analyst"})  # the same session revises its own work
        self.assertIn("axis label clipped", work[1].prompt)
        self.assertIn("check fonts", runner.requests[1].prompt)
        rounds = [event["detail"] for event in events if event["event"] == "review_round"]
        self.assertEqual(rounds, ["round 1: revise: axis label clipped", "round 2: revise: legend repeats", "round 3: pass"])

    def test_instances_of_a_role_work_side_by_side_when_their_task_write_paths_differ(self):
        reviewed = {"by": "audit"}
        for writes, most in ((["results/draw"], ["results/model"]), 2), (([], []), 1):
            plan = study_plan(
                [
                    {"id": "draw", "role": "analyst", "prompt": "draw", "write": writes[0], "review": reviewed},
                    {"id": "model", "role": "analyst", "prompt": "model", "write": writes[1]},
                ]
            )
            runner = ScriptedRunner({("draw", "audit"): [VERDICT % ("pass", "")]}, delays={"draw": 0.1, "model": 0.3})
            with tempfile.TemporaryDirectory() as directory:
                self.assertEqual(RunEngine(Path(directory), plan, runner, "run1").run()["status"], "completed")
            self.assertEqual(runner.most, most, writes)
            if most == 2:
                sessions = {item.task.id: item.session_id for item in runner.requests if item.role_name == "analyst"}
                self.assertEqual(sessions, {"draw": "run1-analyst", "model": "run1-analyst-2"})

    def test_a_gate_starts_a_new_iteration_and_drops_results_it_overtook(self):
        plan = study_plan(
            [
                {"id": "lock", "role": "coordinator", "prompt": "lock the protocol"},
                {"id": "slow", "role": "analyst", "prompt": "sensitivity", "depends_on": ["lock"]},
                {"id": "check", "role": "qa", "prompt": "novelty", "depends_on": ["lock"], "gate": {"may_rerun_from": ["lock"], "approve": "auto"}},
            ]
        )
        runner = ScriptedRunner({"check": ['BUILD_WHEEL_RERUN {"from":"lock","reason":"replicates prior work"}']}, delays={"slow": 0.4})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = RunEngine(root, plan, runner, "run1").run()
            events, state = read_events(root), RunStore(root).load()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(Counter(item.task.id for item in runner.requests), {"lock": 2, "slow": 2, "check": 2})
        self.assertEqual(state["iteration"], 2)
        self.assertEqual(state["iterations"][0]["reset"], ["check", "lock", "slow"])
        self.assertIn(("task_superseded", "slow"), [(event["event"], event["task"]) for event in events])
        second_lock = [item for item in runner.requests if item.task.id == "lock"][1]
        self.assertIn("iteration 2", second_lock.prompt)
        self.assertIn("replicates prior work", second_lock.prompt)

    def test_a_human_gate_waits_for_a_person_to_approve_or_reject_going_back(self):
        plan = study_plan(
            [
                {"id": "lock", "role": "coordinator", "prompt": "lock"},
                {"id": "check", "role": "qa", "prompt": "check", "depends_on": ["lock"], "gate": {"may_rerun_from": ["lock"]}},
            ]
        )
        for decision, runs in (("approve", ["lock", "check", "lock", "check"]), ("reject", ["lock", "check"])):
            runner = ScriptedRunner({"check": ['BUILD_WHEEL_RERUN {"from":"lock","reason":"not novel"}']})
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "blocked")
                self.assertEqual(RunStore(root).load()["proposal"], {"gate": "check", "from": "lock", "reason": "not novel"})
                self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "blocked")  # no decision yet
                RunStore(root).decide(decision)
                self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "completed")
                self.assertIsNone(RunStore(root).load()["proposal"])
            self.assertEqual([item.task.id for item in runner.requests], runs, decision)

    def test_a_task_without_a_role_is_assigned_by_the_coordinator(self):
        plan = study_plan([{"id": "survey", "prompt": "survey the literature"}, {"id": "odd", "prompt": "something"}])
        answer = 'BUILD_WHEEL_ASSIGN {"task":"survey","role":"analyst"}\nBUILD_WHEEL_ASSIGN {"task":"odd","role":"recovery"}'
        runner = ScriptedRunner({"assign": [answer]})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = RunEngine(root, plan, runner, "run1").run()
            state, events = RunStore(root).load(), read_events(root)
        self.assertEqual(result["status"], "blocked")  # odd got no valid role, so a person must give it one
        self.assertEqual([(item.task.id, item.role_name) for item in runner.requests], [("assign", "coordinator"), ("survey", "analyst")])
        self.assertIn("survey the literature", runner.requests[0].prompt)
        self.assertEqual(state["assignments"], {"survey": "analyst"})
        self.assertIn(("task_blocked", "odd"), [(event["event"], event["task"]) for event in events])


if __name__ == "__main__":
    unittest.main()
