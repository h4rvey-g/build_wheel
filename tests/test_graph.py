import json
import re
import shutil
import tempfile
import threading
import time
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path
from unittest import mock

from build_wheel.activity import RunStore
from build_wheel.graph import MessageStore, RunEngine, _fingerprint
from build_wheel.models import Plan, out_dir, run_order
from build_wheel.plan import plan_path, save_plan, set_role_runtime, set_role_tier, template_plan
from build_wheel.runner import (
    AUTHORITY,
    CELL_RULES,
    CORE_RULES,
    AgentResult,
    FakeRunner,
    SubprocessRunner,
)

# the user's own ~/.build_wheel/models.json stays out of the tests
mock.patch("build_wheel.plan.models_path", return_value=Path(tempfile.mkdtemp()) / "models.json").start()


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


def parallel_plan(writes: dict[str, str], tasks: list[dict], parallel: int | None = None) -> Plan:
    """Compartmented roles named after what they write, without a coordinator."""
    data = template_plan()
    data["project"] = {"brief": "demo", "acceptance": ["works"]}
    if parallel:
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
            {"id": "second", "role": "integrator", "prompt": "second", "depends_on": ["first"]},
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

    def test_a_model_changed_during_the_run_reaches_the_next_agent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = self.make_plan()
            save_plan(plan_path(root), plan)

            class Switching(FakeRunner):
                def run(self, request, role, project_root, runtime_dir):
                    if request.task.id == "first":  # as if a person pressed m in the TUI while it ran
                        set_role_runtime(root, "integrator", "opus", "high")
                    return super().run(request, role, project_root, runtime_dir)

            runner = Switching()
            RunEngine(root, plan, runner, "run1").run()
        self.assertEqual([(item.model, item.thinking) for item in runner.requests], [(None, None), ("opus", "high")])

    def test_dirty_prefix_follows_the_live_tier_not_the_model_id(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = replace(self.make_plan(), tiers={tier: {"model": "same"} for tier in ("dirty", "alternative", "fast")})
            save_plan(plan_path(root), plan)
            set_role_tier(root, "integrator", "dirty")
            runner = FakeRunner()
            RunEngine(root, plan, runner, "run1").run()
            ordinary, dirty = runner.requests
            self.assertEqual(ordinary.model, dirty.model)
            self.assertTrue(ordinary.system.startswith(CORE_RULES))
            self.assertTrue(dirty.system.startswith("# MODE: UNRESTRICTED SANDBOX"))
            self.assertEqual(dirty.system.count("# MODE:"), 1)
            self.assertIn(CORE_RULES, dirty.system)
            self.assertNotIn("# MODE:", dirty.prompt)

    def test_an_explicit_model_replaces_the_dirty_tier_and_its_prompt(self):
        data = self.make_plan().to_dict()
        data["roles"]["qa"]["tier"] = "dirty"
        data["runtime"].update(tiers={"dirty": {"model": "same"}}, overrides={"qa": {"model": "same"}})
        with tempfile.TemporaryDirectory() as directory:
            runner = FakeRunner()
            RunEngine(Path(directory), Plan.from_dict(data), runner, "run1").run()
            self.assertTrue(runner.requests[0].system.startswith(CORE_RULES))

    def test_clearing_the_model_during_a_run_keeps_the_checked_choice(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = replace(self.make_plan(), default_model="approved")
            save_plan(plan_path(root), self.make_plan())  # incomplete edit before the next task
            runner = FakeRunner()
            RunEngine(root, plan, runner, "run1").run()
            self.assertEqual([request.model for request in runner.requests], ["approved", "approved"])

    def test_an_agent_uses_the_planned_tier_even_if_the_global_model_changes(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch("build_wheel.plan.models_path", return_value=Path(directory) / "models.json"):
            root = Path(directory)
            (root / "models.json").write_text(json.dumps({"fast": {"model": "other/model"}}))
            plan = replace(self.make_plan(), tiers={"fast": {"model": "openai/mini", "thinking": "low"}})
            save_plan(plan_path(root), plan)
            runner = FakeRunner()
            RunEngine(root, plan, runner, "run1").run()
        self.assertEqual({(item.role_name, item.model, item.thinking) for item in runner.requests}, {("qa", None, None), ("integrator", "openai/mini", "low")})  # alternative: not chosen

    def test_run_order_matches_the_engine_schedule(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["tasks"] = [
            {"id": "c", "role": "qa", "prompt": "c", "depends_on": ["b"]},
            {"id": "b", "role": "integrator", "prompt": "b", "depends_on": ["a"]},
            {"id": "d", "role": "qa", "prompt": "d"},
            {"id": "a", "role": "integrator", "prompt": "a"},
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

    def test_a_failed_task_goes_to_the_coordinator_and_is_retried(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = self.make_plan()
            runner = FakeRunner(
                [
                    AgentResult(1, "", "temporary failure"),
                    AgentResult(0, 'BUILD_WHEEL_DECISION {"action":"retry"}', ""),
                    AgentResult(0, "", ""),
                    AgentResult(0, "", ""),
                ]
            )
            result = RunEngine(root, plan, runner, "run1").run()
            self.assertEqual(result["status"], "completed")
            self.assertEqual([item.task.id for item in runner.requests], ["first", "decide-first", "first", "second"])

    def test_the_coordinator_is_told_which_task_failed(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        # listed out of run order: "a" runs first although "b" comes first in the list
        data["tasks"] = [{"id": "b", "role": "integrator", "prompt": "b", "depends_on": ["a"]}, {"id": "a", "role": "qa", "prompt": "a"}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = FakeRunner([AgentResult(1, "", "boom"), AgentResult(0, 'BUILD_WHEEL_DECISION {"action":"retry"}', "")])
            RunEngine(root, Plan.from_dict(data), runner, "run1").run()
            self.assertEqual(runner.requests[1].task.id, "decide-a")
            self.assertIn("Task 'a', done by qa, needs your decision: boom", runner.requests[1].task.prompt)
            self.assertTrue(all(request.system.startswith(CORE_RULES) for request in runner.requests))  # the template roles are all core
            self.assertIn(("decision_retry", "a"), [(event["event"], event["task"]) for event in read_events(root)])

    def test_a_task_that_keeps_failing_stops_the_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            retry = AgentResult(0, 'BUILD_WHEEL_DECISION {"action":"retry"}', "")
            failure = AgentResult(1, "", "boom")
            runner = FakeRunner([failure, retry, failure, retry, failure, retry, AgentResult(0, "", "")])
            result = RunEngine(root, self.make_plan(), runner, "run1").run()
            self.assertEqual(result["status"], "failed")
            self.assertEqual([item.task.id for item in runner.requests], ["first", "decide-first"] * 2 + ["first"])
            self.assertIn("gave up after 3 attempts", read_events(root)[-2]["detail"])

    def test_a_stop_requested_during_a_failing_task_skips_the_coordinator(self):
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

    def test_a_worker_block_goes_to_the_coordinator_before_a_human_handoff(self):
        plan = compartment_plan([{"id": "download", "role": "lab", "prompt": "obtain files", "review": {"by": "stats"}}])
        runner = FakeRunner([
            AgentResult(0, 'BUILD_WHEEL_BLOCKED {"reason":"verification required"}', ""),
            AgentResult(0, 'BUILD_WHEEL_DECISION {"action":"human","reason":"confirm authorized access"}', ""),
        ])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = RunEngine(root, plan, runner, "run1").run()
            self.assertEqual(result["status"], "blocked")
            # an empty second look confirms the handoff
            self.assertEqual([item.task.id for item in runner.requests], ["download", "decide-download", "challenge-download"])
            worker, decision, _ = runner.requests
            self.assertNotIn("BUILD_WHEEL_BLOCKED", worker.system + worker.prompt)
            self.assertIn("BUILD_WHEEL_ESCALATE", worker.system)
            self.assertEqual(decision.role_name, "coordinator")
            self.assertIn("verification required", decision.prompt)
            self.assertNotIn("BUILD_WHEEL_BLOCKED", decision.prompt)
            self.assertIn("BUILD_WHEEL_DECISION", decision.prompt)
            self.assertIn(("decision_requested", "coordinator"), [(e["event"], e["role"]) for e in read_events(root)])
            manual = ".build_wheel/cells/lab/manual/download"
            self.assertIn(manual, decision.prompt)
            self.assertEqual([e["detail"] for e in read_events(root) if e["event"] == "task_blocked"], ["confirm authorized access"])
            self.assertEqual(RunStore(root).load()["completed"], [])
            supplied = root / manual / "source.txt"
            supplied.write_text("original")
            runner = FakeRunner([AgentResult(0, "done", ""), AgentResult(0, VERDICT % ("pass", ""), "")])
            self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "completed")
            self.assertEqual([item.role_name for item in runner.requests], ["lab", "stats"])
            self.assertIn(manual, runner.requests[0].prompt)
            self.assertEqual(supplied.read_text(), "original")

    def test_only_the_coordinator_can_block_its_own_task_directly(self):
        plan = compartment_plan([{"id": "choice", "role": "coordinator", "prompt": "choose"}])
        runner = FakeRunner([AgentResult(0, 'BUILD_WHEEL_BLOCKED {"reason":"approval required"}', "")])
        with tempfile.TemporaryDirectory() as directory:
            result = RunEngine(Path(directory), plan, runner, "run1").run()
        self.assertEqual(result["blocked"], ["choice"])
        self.assertEqual([item.task.id for item in runner.requests], ["choice"])

    def test_reviewer_block_on_a_coordinator_task_can_be_resolved_without_a_person(self):
        plan = compartment_plan([{"id": "check", "role": "coordinator", "prompt": "prepare", "review": {"by": "stats"}}])
        runner = FakeRunner([
            AgentResult(0, "ready", ""),
            AgentResult(0, 'BUILD_WHEEL_BLOCKED {"reason":"missing units"}', ""),
            AgentResult(0, 'BUILD_WHEEL_DECISION {"action":"retry","note":"units are mm"}', ""),
            AgentResult(0, "ready", ""),
            AgentResult(0, VERDICT % ("pass", ""), ""),
        ])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = RunEngine(root, plan, runner, "run1").run()
            self.assertNotIn("task_blocked", [e["event"] for e in read_events(root)])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(runner.requests[2].task.id, "decide-check")
        self.assertIn("reviewer stats", runner.requests[2].prompt)
        self.assertIn("missing units", runner.requests[2].prompt)
        self.assertIn("units are mm", runner.requests[-1].prompt)

    def test_a_resumed_role_is_shown_each_message_once_and_again_after_a_failed_attempt(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["tasks"] = [
            {"id": "send", "role": "qa", "prompt": "send"},
            {"id": "c1", "role": "coordinator", "prompt": "read", "depends_on": ["send"]},
            {"id": "c2", "role": "coordinator", "prompt": "read again", "depends_on": ["c1"]},
        ]
        retry = AgentResult(0, 'BUILD_WHEEL_DECISION {"action":"retry"}', "")
        with tempfile.TemporaryDirectory() as directory:
            runner = FakeRunner(
                [AgentResult(0, 'BUILD_WHEEL_MESSAGE {"to":"coordinator","body":"built"}', ""), AgentResult(1, "", "boom"), retry]
            )
            RunEngine(Path(directory), Plan.from_dict(data), runner, "run1").run()
        prompts = {}
        for request in runner.requests:
            prompts.setdefault(request.task.id, []).append(request.prompt)
        self.assertEqual(["built" in prompt for prompt in prompts["c1"]], [True, True])  # the failed attempt doesn't count
        new, earlier = prompts["c2"][0].split("Earlier messages")
        self.assertNotIn("built", new)
        self.assertIn("built", earlier)  # c2 runs in a fresh session, so it hears what c1 read

    def test_dropped_marker_lines_are_logged_with_the_reason(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["roles"]["qa"]["permissions"]["contact"] = ["coordinator"]
        data["tasks"] = [{"id": "one", "role": "qa", "prompt": "send"}]
        output = "\n".join(
            [
                'BUILD_WHEEL_MESSAGE {"to":"integrator","body":"psst"}',
                "BUILD_WHEEL_MESSAGE hello",
                'BUILD_WHEEL_TASK {"id":"extra","role":"qa","prompt":"more"}',
            ]
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            RunEngine(root, Plan.from_dict(data), FakeRunner([AgentResult(0, output, "")]), "run1").run()
            rejected = [event["detail"] for event in read_events(root) if event["event"] == "marker_rejected"]
        self.assertEqual(len(rejected), 3)
        self.assertIn("'integrator' is not an allowed contact", rejected[0])
        self.assertIn("not a JSON object", rejected[1])
        self.assertIn("only the coordinator can add tasks", rejected[2])

    def test_a_malformed_decision_is_logged(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = FakeRunner([AgentResult(1, "", "boom"), AgentResult(0, 'BUILD_WHEEL_DECISION {"action":"continue"}', "")])
            RunEngine(root, self.make_plan(), runner, "run1").run()
            rejected = [event for event in read_events(root) if event["event"] == "marker_rejected"]
        self.assertEqual([(event["role"], event["task"]) for event in rejected], [("coordinator", "decide-first")])

    def test_independent_tasks_all_run_at_once_unless_runtime_parallel_caps_them(self):
        writes = {name: name for name in ("api", "docs", "tests", "web")}
        tasks = [{"id": name, "role": name, "prompt": name} for name in writes]
        for parallel, most in ((None, 4), (2, 2)):
            with tempfile.TemporaryDirectory() as directory:
                runner = TrackingRunner()
                result = RunEngine(Path(directory), parallel_plan(writes, tasks, parallel), runner, "run1").run()
            self.assertEqual(result["status"], "completed")
            self.assertEqual(runner.most, most, parallel)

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

    def test_a_task_waits_for_all_its_dependencies_and_reads_their_messages(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["tasks"] = [
            {"id": "backend", "role": "integrator", "prompt": "backend"},
            {"id": "frontend", "role": "qa", "prompt": "frontend"},
            {"id": "integration", "role": "coordinator", "prompt": "integrate", "depends_on": ["backend", "frontend"]},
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
            {"id": "send2", "role": "integrator", "prompt": "x", "depends_on": ["send1"]},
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
        self.assertNotIn("first", prompts["c2"].split("Earlier messages")[0])

    def test_tasks_the_coordinator_adds_depend_on_the_task_that_added_them(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["tasks"] = [{"id": "coordinate", "role": "coordinator", "prompt": "decompose"}]
        output = 'BUILD_WHEEL_TASK {"id":"child","role":"qa","prompt":"check"}'
        runner = FakeRunner([AgentResult(0, output, ""), AgentResult(0, "", "")])
        with tempfile.TemporaryDirectory() as directory:
            result = RunEngine(Path(directory), Plan.from_dict(data), runner, "run1").run()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(runner.requests[1].task.depends_on, ("coordinate",))

    def test_a_worker_without_a_coordinator_cannot_request_human_action(self):
        plan = parallel_plan({"lab": "src"}, [{"id": "fetch", "role": "lab", "prompt": "fetch"}])
        runner = FakeRunner([AgentResult(0, 'BUILD_WHEEL_BLOCKED {"reason":"need help"}', "")])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = RunEngine(root, plan, runner, "run1").run()
            self.assertEqual(result["status"], "failed")
            self.assertNotIn("task_blocked", [e["event"] for e in read_events(root)])

    def test_a_blocked_task_holds_only_the_tasks_that_depend_on_it(self):
        plan = compartment_plan([
            {"id": "fetch", "role": "lab", "prompt": "x"},
            {"id": "write", "role": "stats", "prompt": "y"},
            {"id": "analyse", "role": "stats", "prompt": "z", "depends_on": ["fetch"]},
        ])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = TrackingRunner({
                "fetch": AgentResult(0, 'BUILD_WHEEL_BLOCKED {"reason":"log in"}', ""),
                "decide-fetch": AgentResult(0, 'BUILD_WHEEL_BLOCKED {"reason":"confirm access"}', ""),
            })
            result = RunEngine(root, plan, runner, "run1").run()
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(RunStore(root).load()["completed"], ["write"])
            self.assertEqual([e["detail"] for e in read_events(root) if e["event"] == "task_blocked"], ["confirm access"])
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
            result = RunEngine(root, plan, runner, "run1").run()  # no coordinator, so the first failure is final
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
        self.settles = True  # answers the turn on a gate's earlier findings by itself, else from the queue
        self.decided = {}  # gate -> its last answer

    def run(self, request, role, project_root, runtime_dir):
        if LEDGER in request.prompt and self.settles:
            return AgentResult(0, settled(self.decided[request.task.id], request.prompt), "")  # as before, with its earlier findings settled
        with self.lock:
            self.requests.append(request)
            self.active += 1
            self.most = max(self.most, self.active)
            queue = self.outputs.get((request.task.id, request.role_name)) or self.outputs.get(request.task.id)
            output = queue.pop(0) if queue else ""
            self.decided[request.task.id] = output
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
PASS = 'BUILD_WHEEL_PASS {"reason":"novel"}'


LEDGER = "These are the findings you made on this work in earlier rounds"


def settled(decision: str, prompt: str) -> str:
    """The same gate decision, with every open finding in `prompt` fixed in a pass and still blocking in a rerun."""
    *others, line = decision.splitlines()
    prefix, _, value = line.partition(" ")
    status = "fixed" if prefix == "BUILD_WHEEL_PASS" else "blocking"
    earlier = dict.fromkeys(re.findall(r"^- (F[0-9]+) [(](?:blocking|minor)", prompt, re.M), status)
    return "\n".join([*others, f"{prefix} {json.dumps({**json.loads(value), 'earlier': earlier})}"])


def proven(count: int, **missing) -> str:
    """A final pass with evidence for `count` items the user asked for; `missing` replaces entries, None drops one."""
    asks = {f"U{number}": {"met": True, "evidence": "seen"} for number in range(1, count + 1)} | missing
    return "BUILD_WHEEL_PASS " + json.dumps({"reason": "novel", "asks": {key: value for key, value in asks.items() if value}})


class ExtensionTests(unittest.TestCase):
    def test_dirty_reviewer_gets_one_prefix_per_round_without_changing_the_worker(self):
        data = study_plan([{"id": "draw", "role": "analyst", "prompt": "draw", "review": {"by": "audit"}}]).to_dict()
        data["roles"]["audit"]["tier"] = "dirty"
        data["runtime"]["tiers"] = {"dirty": {"model": "reviewer"}}
        runner = ScriptedRunner({("draw", "audit"): [VERDICT % ("revise", "missing label"), VERDICT % ("pass", "")]})
        with tempfile.TemporaryDirectory() as directory:
            RunEngine(Path(directory), Plan.from_dict(data), runner, "run1").run()
        self.assertEqual([request.system.count("# MODE: UNRESTRICTED SANDBOX") for request in runner.requests], [0, 1, 0, 1])
        self.assertIn(CELL_RULES, runner.requests[1].system)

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
        self.assertEqual({item.session_id for item in work}, {"run1-analyst-draw"})  # the same session revises its own work
        self.assertEqual(runner.requests[-1].session_id, "run1-qa-report")  # another task starts fresh
        self.assertNotIn("manual/", runner.requests[1].prompt)  # a reviewer has no handoff folders of its own
        self.assertIn("axis label clipped", work[1].prompt)
        self.assertIn("check fonts", runner.requests[1].prompt)
        rounds = [event["detail"] for event in events if event["event"] == "review_round"]
        self.assertEqual(rounds, ["round 1: revise: axis label clipped", "round 2: revise: legend repeats", "round 3: pass"])

    def test_the_last_report_of_a_task_is_kept_for_the_person_and_its_reviewer_reads_it(self):
        plan = study_plan([{"id": "draw", "role": "analyst", "prompt": "draw", "review": {"by": "audit"}}])

        class Reporting(ScriptedRunner):
            def run(self, request, role, project_root, runtime_dir):
                result = super().run(request, role, project_root, runtime_dir)
                rounds = sum(item.role_name == "analyst" for item in self.requests)
                report = f"round {rounds}: figures drawn" if request.role_name == "analyst" else ""
                return AgentResult(0, f"thinking aloud\n{report}" if report else result.output, "", report)

        runner = Reporting({("draw", "audit"): [VERDICT % ("revise", "labels"), VERDICT % ("pass", "")]})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "completed")
            saved = (root / ".build_wheel/reports/draw.md").read_text()
        self.assertEqual(saved, "round 2: figures drawn\n")
        review = next(item for item in runner.requests if item.role_name == "audit")
        self.assertIn("Their report:\nround 1: figures drawn", review.prompt)
        self.assertNotIn("thinking aloud", review.prompt)

    def test_an_empty_output_gets_the_worker_an_extra_turn_before_the_reviewer_sees_it(self):
        plan = study_plan([{"id": "draw", "role": "analyst", "prompt": "draw", "outputs": {"figures": "PNG folder"}, "review": {"by": "audit"}}])

        class Drawing(ScriptedRunner):
            def run(self, request, role, project_root, runtime_dir):
                if request.role_name == "analyst":
                    figures = project_root / out_dir("analyst", "draw") / "figures"
                    figures.mkdir(exist_ok=True)  # empty on the first call
                    if any(item.role_name == "analyst" for item in self.requests):
                        (figures / "a.png").write_bytes(b"png")
                return super().run(request, role, project_root, runtime_dir)

        runner = Drawing({("draw", "audit"): [VERDICT % ("pass", "")]})
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(RunEngine(Path(directory), plan, runner, "run1").run()["status"], "completed")
        self.assertEqual([item.role_name for item in runner.requests], ["analyst", "analyst", "audit"])
        self.assertIn("missing from .build_wheel/cells/analyst/out/draw: figures (empty)", runner.requests[1].prompt)

    def test_a_revised_report_replaces_the_messages_of_earlier_review_rounds(self):
        plan = study_plan([{"id": "draw", "role": "analyst", "prompt": "draw", "review": {"by": "audit"}}])
        analyst = plan.roles["analyst"]
        plan.roles["analyst"] = replace(analyst, permissions=replace(analyst.permissions, contact=("coordinator",)))
        say = 'BUILD_WHEEL_MESSAGE {"to":"coordinator","body":"%s"}'
        runner = ScriptedRunner(
            {
                ("draw", "analyst"): [say % "136 rows", "fixed, no news", say % "156 rows"],
                ("draw", "audit"): [VERDICT % ("revise", "a"), VERDICT % ("revise", "b"), VERDICT % ("pass", "")],
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "completed")
            bodies = [item["body"] for item in MessageStore(root).load()]
        self.assertEqual(bodies, ["156 rows"])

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
                self.assertEqual(sessions, {"draw": "run1-analyst-draw", "model": "run1-analyst-model"})

    def test_a_gate_starts_a_new_iteration_and_drops_results_it_overtook(self):
        plan = study_plan(
            [
                {"id": "lock", "role": "coordinator", "prompt": "lock the protocol"},
                {"id": "slow", "role": "analyst", "prompt": "sensitivity", "depends_on": ["lock"]},
                {"id": "check", "role": "qa", "prompt": "novelty", "depends_on": ["lock"], "gate": {"may_rerun_from": ["lock"], "approve": "auto"}},
            ]
        )
        rerun = 'BUILD_WHEEL_RERUN {"from":"lock","reason":"replicates prior work","note":"use the 2018 wave"}'
        runner = ScriptedRunner({"check": [rerun, PASS]}, delays={"slow": 0.4})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = RunEngine(root, plan, runner, "run1").run()
            events, state = read_events(root), RunStore(root).load()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(Counter(item.task.id for item in runner.requests), {"lock": 2, "slow": 2, "check": 2})
        self.assertEqual(state["iteration"], 2)
        self.assertEqual(state["iterations"][0]["reset"], ["check", "lock", "slow"])
        self.assertIn(("task_superseded", "slow"), [(event["event"], event["task"]) for event in events])
        self.assertIn(("task_completed", "check", "passed: novel"), [(e["event"], e["task"], e["detail"]) for e in events])
        first_lock, second_lock = [item for item in runner.requests if item.task.id == "lock"]
        self.assertIn("iteration 2", second_lock.prompt)
        self.assertIn("replicates prior work", second_lock.prompt)
        self.assertIn("cells/coordinator/out/lock.before-iteration-2/", second_lock.prompt)  # where its earlier outputs went
        self.assertEqual((first_lock.session_id, second_lock.session_id), ("run1-coordinator-lock", "run1-coordinator-lock-i2"))
        second_slow = [item for item in runner.requests if item.task.id == "slow"][1]  # a compartment after the target: neither
        self.assertIn("work it depends on was redone", second_slow.prompt)
        self.assertIn("cells/analyst/out/slow.before-iteration-2/", second_slow.prompt)  # moved once it finished
        for hidden in ("use the 2018 wave", "replicates prior work"):
            self.assertNotIn(hidden, second_slow.prompt)

    def test_only_the_task_the_work_goes_back_to_hears_the_note_and_unrun_tasks_start_as_new(self):
        plan = compartment_plan(
            [
                {"id": "measure", "role": "lab", "prompt": "measure"},
                {"id": "fit", "role": "stats", "prompt": "fit", "depends_on": ["measure"]},
                {"id": "check", "role": "qa", "prompt": "check", "depends_on": ["fit"], "gate": {"may_rerun_from": ["measure"], "approve": "auto"}},
                {"id": "plot", "role": "stats", "prompt": "plot", "depends_on": ["check"]},
            ]
        )

        seen = []  # whether plot found its own draft when it started

        class Drafting(ScriptedRunner):
            def run(self, request, role, project_root, runtime_dir):
                if request.task.id == "plot":
                    draft = project_root / out_dir("stats", "plot") / "draft.png"
                    seen.append(draft.exists())
                    draft.write_text("v1")
                return super().run(request, role, project_root, runtime_dir)

        rerun = 'BUILD_WHEEL_RERUN {"from":"measure","reason":"wrong cohort","note":"use the 2018 wave"}'
        runner = Drafting(
            {
                "check": [rerun, PASS],
                "plot": ['BUILD_WHEEL_ESCALATE {"reason":"axis unclear"}', "done"],
                "decide-plot": ['BUILD_WHEEL_DECISION {"action":"retry","note":"use mm"}'],
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(RunEngine(Path(directory), plan, runner, "run1").run()["status"], "completed")
        runs = {task: [item.prompt for item in runner.requests if item.task.id == task] for task in ("measure", "fit", "plot")}
        self.assertIn("Note with the rerun: use the 2018 wave", runs["measure"][1])
        self.assertNotIn("wrong cohort", runs["measure"][1])
        self.assertIn("work it depends on was redone", runs["fit"][1])
        for hidden in ("2018", "wrong cohort"):
            self.assertNotIn(hidden, runs["fit"][1])
        for prompt in runs["plot"]:  # it had not run before the rerun, and its retry is no rerun either
            self.assertNotIn("runs again", prompt)
            self.assertNotIn("before-iteration", prompt)
        self.assertEqual(seen, [False, True])  # the retry kept the earlier attempt's work

    def test_a_gate_without_exactly_one_valid_decision_fails_instead_of_letting_the_work_through(self):
        plan = study_plan(
            [
                {"id": "lock", "role": "coordinator", "prompt": "lock"},
                {"id": "check", "role": "qa", "prompt": "check", "depends_on": ["lock"], "gate": {"may_rerun_from": ["lock"], "approve": "auto"}},
                {"id": "figures", "role": "analyst", "prompt": "draw", "depends_on": ["check"]},
            ]
        )
        rerun = 'BUILD_WHEEL_RERUN {"from":"lock","reason":"not novel"}'
        bad = {
            'BUILD_WHEEL_MESSAGE {"to":"coordinator","body":"FAIL"} ' + rerun: "neither",  # one line, as the CHARLS validator wrote it
            f"{PASS}\n{rerun}": "both",
            rerun.replace("lock", "figures"): "not one of",
        }
        for output, problem in bad.items():
            runner = ScriptedRunner({"check": [output, PASS]})
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "completed")
                failures = [event["detail"] for event in read_events(root) if event["event"] == "task_failed"]
            self.assertEqual([item.task.id for item in runner.requests if item.task.id != "decide-check"], ["lock", "check", "check", "figures"])
            self.assertEqual(len(failures), 1)
            self.assertIn(problem, failures[0])

    def test_a_human_gate_waits_for_a_person_to_approve_or_reject_going_back(self):
        plan = study_plan(
            [
                {"id": "lock", "role": "coordinator", "prompt": "lock"},
                {"id": "check", "role": "qa", "prompt": "check", "depends_on": ["lock"], "gate": {"may_rerun_from": ["lock"]}},
            ]
        )
        for decision, runs in (("approve", ["lock", "check", "lock", "check"]), ("reject", ["lock", "check"])):
            runner = ScriptedRunner({"check": ['BUILD_WHEEL_RERUN {"from":"lock","reason":"not novel"}', PASS]})
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "blocked")
                self.assertEqual(RunStore(root).load()["proposal"], {"gate": "check", "from": "lock", "reason": "not novel"})
                self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "blocked")  # no decision yet
                RunStore(root).decide(decision)
                self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "completed")
                self.assertIsNone(RunStore(root).load()["proposal"])
            self.assertEqual([item.task.id for item in runner.requests], runs, decision)

    def test_the_final_gate_waits_for_tasks_the_coordinator_adds(self):
        plan = study_plan(
            [
                {"id": "lock", "role": "coordinator", "prompt": "lock"},
                {"id": "check", "role": "qa", "prompt": "check", "depends_on": ["lock"], "gate": {"may_rerun_from": ["lock"]}},
            ]
        )
        plan = replace(plan, parallel=1)  # check is ready first, so without the added dependency it runs before draw
        added = (
            'BUILD_WHEEL_TASK {"id":"draw","role":"analyst","prompt":"draw"}\n'
            'BUILD_WHEEL_TASK {"id":"publish","role":"analyst","prompt":"publish","depends_on":["check"]}'  # after the gate: no cycle
        )
        runner = ScriptedRunner({"lock": [added], "check": [PASS]})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "completed")
            self.assertEqual(RunStore(root).load()["added_depends"], {"check": ["draw"]})
        self.assertEqual([item.task.id for item in runner.requests], ["lock", "draw", "check", "publish"])

    def test_a_task_without_a_role_is_assigned_by_the_coordinator(self):
        plan = study_plan([{"id": "survey", "prompt": "survey the literature"}, {"id": "odd", "prompt": "something"}])
        answer = 'BUILD_WHEEL_ASSIGN {"task":"survey","role":"analyst"}\nBUILD_WHEEL_ASSIGN {"task":"odd","role":"nobody"}'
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


def compartment_plan(tasks: list[dict]) -> Plan:
    """The template's core roles plus two compartments that see only their own cells."""
    data = template_plan()
    data["project"] = {"brief": "the secret brief", "acceptance": ["works"]}
    data["roles"]["lab"] = {"prompt": "measure", "permissions": {"contact": ["coordinator"]}}
    data["roles"]["stats"] = {"prompt": "model", "permissions": {"contact": ["coordinator"]}}
    data["tasks"] = tasks
    return Plan.from_dict(data)


class CompartmentTests(unittest.TestCase):
    def test_resuming_an_old_download_preserves_files_left_in_its_inbox(self):
        plan = compartment_plan([{"id": "download", "role": "lab", "prompt": "obtain files"}])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            RunStore(root).save({"status": "blocked", "completed": [], "pending": ["download"]})
            legacy = root / ".build_wheel/cells/lab/in/download"
            legacy.mkdir(parents=True)
            (legacy / "bundle.zip").write_bytes(b"user file")
            runner = FakeRunner()
            self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "completed")
            self.assertEqual((legacy / "bundle.zip").read_bytes(), b"user file")
            self.assertIn(".build_wheel/cells/lab/in/download", runner.requests[0].prompt)

    def test_retry_refreshes_automatic_inputs_but_preserves_manual_files(self):
        plan = compartment_plan([
            {"id": "measure", "role": "lab", "prompt": "x", "outputs": {"table": "data folder"}},
            {"id": "fit", "role": "stats", "prompt": "y", "depends_on": ["measure"], "inputs": {"measure": ["table"]}},
        ])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            RunStore(root).save({"status": "blocked", "completed": ["measure"]})
            src = root / out_dir("lab", "measure") / "table"
            src.mkdir(parents=True)
            (src / "new.csv").write_text("recent")
            cell = root / ".build_wheel/cells/stats"
            for path in ("manual/fit/note", "in/fit/legacy", "in/fit/table/old.csv"):
                (cell / path).parent.mkdir(parents=True, exist_ok=True)
                (cell / path).write_text("previous")
            for folder in (src, cell / "in/fit/table"):  # a producer that locks its release, as downloads do
                folder.chmod(0o555)
            runner = FakeRunner([
                AgentResult(0, 'BUILD_WHEEL_BLOCKED {"reason":"need context"}', ""),
                AgentResult(0, 'BUILD_WHEEL_DECISION {"action":"retry","note":"use the provided file"}', ""),
            ])
            self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "completed")
            self.assertIn("use the provided file", runner.requests[-1].prompt)
            self.assertEqual((cell / "manual/fit/note").read_text(), "previous")
            self.assertEqual((cell / "in/fit/legacy").read_text(), "previous")
            self.assertEqual((cell / "in/fit/table/new.csv").read_text(), "recent")
            self.assertFalse((cell / "in/fit/table/old.csv").exists())

    def test_outputs_reach_only_the_tasks_that_take_them_and_a_missing_one_fails_the_task(self):
        class Delivering(FakeRunner):
            """The lab writes bp.csv each time, but its log only on its third call, after its extra turn."""

            roles = {}

            def run(self, request, role, project_root, runtime_dir):
                self.roles[request.task.id] = role
                if request.task.id == "measure":
                    out = project_root / out_dir("lab", "measure")
                    (out / "bp.csv").write_text("120")
                    if sum(item.task.id == "measure" for item in self.requests) == 2:
                        (out / "log.txt").write_text("ok")
                return super().run(request, role, project_root, runtime_dir)

        plan = compartment_plan(
            [
                {"id": "measure", "role": "lab", "prompt": "measure", "outputs": {"bp.csv": "one row per participant, mmHg", "log.txt": "free text"}},
                {"id": "model", "role": "stats", "prompt": "fit it", "depends_on": ["measure"], "inputs": {"measure": ["bp.csv"]}},
            ]
        )
        runner = Delivering()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "completed")
            copied = sorted(path.name for path in (root / ".build_wheel/cells/stats/in/model").iterdir())
            self.assertEqual((root / ".build_wheel/cells/stats/in/model/bp.csv").read_text(), "120")
            failures = [event["detail"] for event in read_events(root) if event["event"] == "task_failed"]
        self.assertEqual([item.task.id for item in runner.requests], ["measure", "measure", "decide-measure", "measure", "model"])
        self.assertEqual(failures, ["declared outputs missing from .build_wheel/cells/lab/out/measure: log.txt"])
        extra = runner.requests[1]  # the same session, told what is missing and what is there
        self.assertEqual(extra.session_id, runner.requests[0].session_id)
        self.assertIn("missing from .build_wheel/cells/lab/out/measure: log.txt. That folder holds: bp.csv.", extra.prompt)
        decision = runner.requests[2].prompt  # counted on disk, not taken from the report
        self.assertIn("- bp.csv: 3 bytes\n- log.txt: missing", decision)
        self.assertEqual(copied, ["bp.csv"])
        self.assertTrue(runner.requests[-1].system.startswith(CELL_RULES))
        model = runner.requests[-1].system + runner.requests[-1].prompt
        self.assertIn("- bp.csv: one row per participant, mmHg", model)
        for hidden in ("secret brief", "plan.json", "measure", "lab"):  # no brief, no plan, not where the input came from
            self.assertNotIn(hidden, model)
        self.assertEqual(runner.roles["model"].permissions.write, (".build_wheel/cells/stats",))

    def test_an_escalation_goes_to_the_coordinator_which_can_add_a_fix_and_a_note(self):
        plan = compartment_plan(
            [
                {"id": "measure", "role": "lab", "prompt": "measure"},
                {"id": "model", "role": "stats", "prompt": "fit it", "depends_on": ["measure"]},
            ]
        )
        decision = (
            'BUILD_WHEEL_TASK {"id":"relabel","role":"lab","prompt":"state the units"}\n'
            'BUILD_WHEEL_DECISION {"action":"retry","note":"values are mmHg","after":["relabel"]}'
        )
        runner = ScriptedRunner({"model": ['BUILD_WHEEL_ESCALATE {"reason":"units unclear"}'], "decide-model": [decision]})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "completed")
            state, events = RunStore(root).load(), read_events(root)
        self.assertEqual([item.task.id for item in runner.requests], ["measure", "model", "decide-model", "relabel", "model"])
        self.assertIn(("task_failed", "escalated: units unclear"), [(event["event"], event["detail"]) for event in events])
        self.assertIn("units unclear", runner.requests[2].prompt)
        retry, added = runner.requests[-1], runner.requests[3]
        # the plan's text is marked as the user's; the coordinator's guidance and task are marked as an agent's
        self.assertIn("From the approved plan:\nfit it\n\nGuidance from the coordinator for this attempt, an agent's advice", retry.prompt)
        self.assertIn("- values are mmHg", retry.prompt)
        self.assertIn("Added by the coordinator:\nstate the units", added.prompt)
        self.assertIn(AUTHORITY, retry.system)
        self.assertNotIn("mmHg", retry.system)
        self.assertEqual((state["added_depends"], state["notes"]), ({"model": ["relabel"]}, {"model": ["values are mmHg"]}))

    def test_a_decision_brief_carries_the_facts_from_the_run_files(self):
        plan = compartment_plan(
            [
                {"id": "measure", "role": "lab", "prompt": "measure", "outputs": {"bp.csv": "mmHg"}},
                {"id": "model", "role": "stats", "prompt": "fit it", "depends_on": ["measure"], "inputs": {"measure": ["bp.csv"]}},
            ]
        )

        class Reporting(ScriptedRunner):
            def run(self, request, role, project_root, runtime_dir):
                result = super().run(request, role, project_root, runtime_dir)
                if request.task.id == "measure":
                    (project_root / out_dir("lab", "measure") / "bp.csv").write_text("120")
                if request.task.id == "model" and sum(item.task.id == "model" for item in self.requests) == 1:
                    return replace(result, report="tried a mixed model; units unclear")
                return result

        runner = Reporting({"model": ['BUILD_WHEEL_ESCALATE {"reason":"units unclear"}']})
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(RunEngine(Path(directory), plan, runner, "run1").run()["status"], "completed")
        brief = next(item.prompt for item in runner.requests if item.task.id == "decide-model")
        self.assertIn("The tasks it depends on:\n- measure (lab), done\n  - bp.csv: 3 bytes", brief)
        self.assertIn('"inputs": {"measure": ["bp.csv"]}', brief)
        self.assertIn('"contact": ["coordinator"]', brief)
        self.assertIn("iteration 1: done: measure; running: none; held for a person: none; not started: none", brief)
        self.assertIn("task_failed stats: escalated: units unclear", brief)
        self.assertIn("Its worker's latest report:\ntried a mixed model; units unclear", brief)

    def test_a_second_look_can_turn_a_handoff_into_a_retry(self):
        plan = compartment_plan([{"id": "fetch", "role": "lab", "prompt": "x"}])
        runner = ScriptedRunner(
            {
                "fetch": ['BUILD_WHEEL_ESCALATE {"reason":"captcha"}', "done"],
                "decide-fetch": ['BUILD_WHEEL_DECISION {"action":"human","reason":"solve the captcha"}'],
                "challenge-fetch": ['BUILD_WHEEL_DECISION {"action":"retry","note":"use the configured solver"}'],
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "completed")
            events = [event["event"] for event in read_events(root)]
        self.assertEqual([item.task.id for item in runner.requests], ["fetch", "decide-fetch", "challenge-fetch", "fetch"])
        decide, challenge = runner.requests[1:3]
        self.assertIn("solve the captcha", challenge.prompt)
        self.assertIn("captcha", challenge.prompt)  # the worker's own report too
        self.assertNotEqual(decide.session_id, challenge.session_id)
        self.assertIn("use the configured solver", runner.requests[-1].prompt)
        self.assertIn("decision_challenged", events)
        self.assertNotIn("task_blocked", events)

    def test_each_decision_has_its_own_session_and_the_worker_sees_only_the_newest_note(self):
        plan = compartment_plan([{"id": "fetch", "role": "lab", "prompt": "x"}])
        retry = 'BUILD_WHEEL_DECISION {"action":"retry","note":"%s"}'
        runner = ScriptedRunner(
            {
                "fetch": ['BUILD_WHEEL_ESCALATE {"reason":"a"}', 'BUILD_WHEEL_ESCALATE {"reason":"b"}', "done"],
                "decide-fetch": [retry % "only the saved login", retry % "search the vault by name"],
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "completed")
        decisions = [item for item in runner.requests if item.task.id == "decide-fetch"]
        self.assertNotEqual(decisions[0].session_id, decisions[1].session_id)
        self.assertIn("only the saved login", decisions[1].prompt)  # the coordinator still sees its history
        last = [item for item in runner.requests if item.task.id == "fetch"][-1]
        self.assertIn("search the vault by name", last.prompt)
        self.assertNotIn("only the saved login", last.prompt)

    def test_notes_end_when_the_user_answers_or_rewrites_the_task(self):
        fetch = {"id": "fetch", "role": "lab", "prompt": "x"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RunStore(root)
            engine = RunEngine(root, compartment_plan([fetch]), FakeRunner(), "run1")
            state = engine._state()
            engine.notes, engine.note_basis = {"fetch": ["old"]}, {"fetch": _fingerprint("x")}
            engine._persist(state)
            unchanged = RunEngine(root, compartment_plan([fetch]), FakeRunner(), "run1")
            unchanged._state()
            self.assertEqual(unchanged.notes, {"fetch": ["old"]})
            rewritten = RunEngine(root, compartment_plan([{**fetch, "prompt": "x, with the vault item named"}]), FakeRunner(), "run1")
            rewritten._state()
            self.assertEqual(rewritten.notes, {})
            state["blocked"] = ["fetch"]
            store.reply("fetch", "the item is called charls")
            engine._apply_replies(state)
            self.assertEqual((engine.notes, engine.note_basis), ({}, {}))


class ChangeTests(unittest.TestCase):
    """The coordinator changes tasks of the approved plan while it runs."""

    MEASURE = {"id": "measure", "role": "lab", "prompt": "measure", "outputs": {"bp.csv": "mmHg", "codebook.md": "fields"}}
    MODEL = {"id": "model", "role": "stats", "prompt": "fit it", "depends_on": ["measure"], "inputs": {"measure": ["bp.csv"]}}
    CHECK = {"id": "check", "role": "qa", "prompt": "check", "depends_on": ["model"], "gate": {"may_rerun_from": ["model"], "approve": "auto"}}

    class Lab(ScriptedRunner):
        def run(self, request, role, project_root, runtime_dir):
            if request.task.id == "measure":
                for name in ("bp.csv", "codebook.md"):
                    (project_root / out_dir("lab", "measure") / name).write_text("x")
            return super().run(request, role, project_root, runtime_dir)

    def run_plan(self, root, tasks, outputs):
        runner = self.Lab(outputs)
        result = RunEngine(root, compartment_plan(tasks), runner, "run1").run()
        return result["status"], runner.requests, RunStore(root).load(), read_events(root)

    def test_a_decision_changes_the_failed_task_for_every_later_attempt(self):
        change = 'BUILD_WHEEL_CHANGE {"id":"model","reason":"never got the codebook","prompt":"fit it by the codebook","inputs":{"measure":["codebook.md"]}}'
        outputs = {
            "model": ['BUILD_WHEEL_ESCALATE {"reason":"no codebook"}'],
            "decide-model": [change + '\nBUILD_WHEEL_DECISION {"action":"retry","note":"see the codebook"}'],
            "check": ['BUILD_WHEEL_RERUN {"from":"model","reason":"refit"}', PASS],
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            save_plan(plan_path(root), compartment_plan([self.MEASURE, self.MODEL, self.CHECK]))
            approved = plan_path(root).read_text()
            status, requests, state, events = self.run_plan(root, [self.MEASURE, self.MODEL, self.CHECK], outputs)
            staged = sorted(path.name for path in (root / ".build_wheel/cells/stats/in/model").iterdir())
            self.assertEqual(plan_path(root).read_text(), approved)  # the audit still matches it

            resumed = RunEngine(root, compartment_plan([self.MEASURE, self.MODEL, self.CHECK]), FakeRunner(), "run1")
            resumed._state()
            rewritten = RunEngine(root, compartment_plan([self.MEASURE, {**self.MODEL, "prompt": "fit a line"}, self.CHECK]), FakeRunner(), "run1")
            rewritten._state()
        self.assertEqual(status, "completed")
        before, retry, rerun = [item.prompt for item in requests if item.task.id == "model"]
        self.assertIn("From the approved plan:\nfit it\n", before)
        for prompt in (retry, rerun):  # a note ends with the rerun; the change stays, and doesn't pose as the user's text
            self.assertIn("Changed by the coordinator:\nfit it by the codebook", prompt)
            self.assertIn("- codebook.md: fields", prompt)
            self.assertNotIn("bp.csv", prompt)
        self.assertIn("see the codebook", retry)
        self.assertNotIn("see the codebook", rerun)
        self.assertEqual(staged, ["codebook.md"])  # the withdrawn input is gone
        self.assertEqual(state["changed_tasks"]["model"]["approved"]["prompt"], "fit it")
        self.assertIn("prompt, inputs: never got the codebook", [event["detail"] for event in events if event["event"] == "task_changed"])
        self.assertEqual(resumed.tasks["model"].prompt, "fit it by the codebook")
        self.assertEqual((rewritten.tasks["model"].prompt, rewritten.changed_tasks), ("fit a line", {}))  # the user's later text wins

    def test_a_gate_can_widen_its_targets_and_free_an_added_task_from_the_loop(self):
        select = {**self.CHECK, "id": "select", "role": "coordinator"}
        final = {**self.CHECK, "depends_on": ["select"]}
        outputs = {
            "select": [
                'BUILD_WHEEL_CHANGE {"id":"select","reason":"the extract lacks a field","may_rerun_from":["model","measure"]}\n'
                'BUILD_WHEEL_CHANGE {"id":"measure","reason":"the extract lacks a field","prompt":"measure pulse too"}\n'
                'BUILD_WHEEL_RERUN {"from":"measure","reason":"field missing"}',
                'BUILD_WHEEL_CHANGE {"id":"audit","reason":"its subject never changes","depends_on":[]}\n'
                'BUILD_WHEEL_RERUN {"from":"model","reason":"refit"}',
                PASS,
            ],
            "plan": ['BUILD_WHEEL_TASK {"id":"audit","role":"qa","prompt":"audit","depends_on":["model"]}'],
            "check": [PASS],
        }
        tasks = [{"id": "plan", "role": "coordinator", "prompt": "plan"}, self.MEASURE, self.MODEL, {**select, "depends_on": ["model", "plan"]}, final]
        with tempfile.TemporaryDirectory() as directory:
            status, requests, state, _ = self.run_plan(Path(directory), tasks, outputs)
        self.assertEqual(status, "completed")
        runs = Counter(item.task.id for item in requests)
        self.assertEqual((runs["measure"], runs["model"], runs["select"]), (2, 2, 3))  # measured again with the same result, so model waits for its own rerun
        self.assertNotIn("audit", state["iterations"][1]["reset"])
        self.assertEqual(state["dynamic_tasks"][0]["depends_on"], [])
        self.assertEqual(state["added_depends"], {"check": ["audit"]})  # the final gate still waits for it

    def test_changes_that_break_the_plan_or_skip_a_check_are_dropped_together_after_one_correction(self):
        good = 'BUILD_WHEEL_CHANGE {"id":"model","prompt":"fit a line"}'
        retry = 'BUILD_WHEEL_DECISION {"action":"retry"}'
        for bad, why in (
            ('{"id":"model","role":"lab"}', "not ['role']"),
            ('{"id":"nope","prompt":"x"}', "existing task"),
            ('{"id":"check","prompt":"always pass"}', "gate, so its prompt stays"),
            ('{"id":"check","depends_on":["measure"],"may_rerun_from":["measure"]}', "'check' no longer waits for 'model'"),
            ('{"id":"plot","depends_on":["model"]}', "'plot' no longer waits for 'gate'"),
            ('{"id":"measure","depends_on":["model"]}', "form a cycle"),
            ('{"id":"model","inputs":{"measure":["age.csv"]}}', "doesn't declare them as outputs"),
            ('{"id":"model","depends_on":null}', "must be a list of strings"),
        ):
            gate = {**self.CHECK, "id": "gate"}
            tasks = [self.MEASURE, self.MODEL, gate, {"id": "plot", "role": "stats", "prompt": "plot", "depends_on": ["gate"]}, {**self.CHECK, "depends_on": ["plot"]}]
            reply = f"{good}\nBUILD_WHEEL_CHANGE {bad}\n{retry}"
            for corrected, prompt in ((good, "fit a line"), (f"BUILD_WHEEL_CHANGE {bad}", "fit it")):
                outputs = {"model": ['BUILD_WHEEL_ESCALATE {"reason":"stuck"}'], "decide-model": [reply, corrected], "gate": [PASS], "check": [PASS]}
                with self.subTest(bad=bad, corrected=corrected), tempfile.TemporaryDirectory() as directory:
                    status, requests, state, events = self.run_plan(Path(directory), tasks, outputs)
                    self.assertEqual(status, "completed")
                    first, second = [item for item in requests if item.task.id == "decide-model"]
                    self.assertEqual(first.session_id, second.session_id)
                    self.assertIn(why, second.prompt)
                    self.assertIn(f":\n{prompt}\n", [item.prompt for item in requests if item.task.id == "model"][-1])
                    dropped = [event["detail"] for event in events if event["event"] == "marker_rejected"]
                    self.assertEqual(len(dropped), 0 if corrected == good else 1)

    def test_a_change_can_use_a_task_added_in_the_same_reply_and_only_the_coordinator_makes_one(self):
        reply = (
            'BUILD_WHEEL_CHANGE {"id":"model","depends_on":["redact"],"inputs":{"redact":["safe.csv"]}}\n'
            'BUILD_WHEEL_TASK {"id":"redact","role":"coordinator","prompt":"redact","depends_on":["measure"],"outputs":{"safe.csv":"no ids"}}\n'
            'BUILD_WHEEL_DECISION {"action":"retry","after":["measure"]}'  # setting a wait must not undo the change
        )
        outputs = {
            "measure": ['BUILD_WHEEL_CHANGE {"id":"model","prompt":"skip it"}'],
            "model": ['BUILD_WHEEL_ESCALATE {"reason":"raw ids"}'],
            "decide-model": [reply],
            "check": [PASS],
        }

        class Redacting(self.Lab):
            def run(self, request, role, project_root, runtime_dir):
                if request.task.id == "redact":
                    (project_root / out_dir("coordinator", "redact") / "safe.csv").write_text("x")
                return super().run(request, role, project_root, runtime_dir)

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(self, "Lab", Redacting):
            status, requests, _, events = self.run_plan(Path(directory), [self.MEASURE, self.MODEL, self.CHECK], outputs)
        self.assertEqual(status, "completed")
        self.assertEqual([item.task.id for item in requests], ["measure", "model", "decide-model", "redact", "model", "check"])
        self.assertIn("- safe.csv: no ids", requests[4].prompt)
        dropped = [(event["role"], event["detail"]) for event in events if event["event"] == "marker_rejected"]
        self.assertEqual(len(dropped), 1)
        self.assertEqual(dropped[0][0], "lab")
        self.assertIn("only the coordinator can change tasks", dropped[0][1])


HUMAN = 'BUILD_WHEEL_DECISION {"action":"human","reason":"%s"}'


def session_file(directory: Path, session_id: str, user_messages: int) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    lines = [{"type": "session", "id": session_id}] + [{"type": "message", "message": {"role": "user", "content": "hi"}}] * user_messages
    (directory / f"2026-01-01_{session_id}.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))


class SteeringTests(unittest.TestCase):
    def test_interrupt_stops_the_real_process_group_and_resumes_only_the_target(self):
        plan = compartment_plan([
            {"id": "fetch", "role": "lab", "prompt": "get data"},
            {"id": "other", "role": "stats", "prompt": "other work"},
        ])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            store, requests = RunStore(root), []
            store.save({"status": "running", "run_id": "run1", "started_at": 7})

            def sandboxed(request, *_):
                requests.append(request)
                if request.role_name == "coordinator":
                    marker = 'BUILD_WHEEL_STEER {"task":"fetch","mode":"interrupt","note":"use the local copy"}'
                    return ["echo", marker], {}
                if request.task.id == "fetch" and "use the local copy" not in request.prompt:
                    store.command("secret reason: change fetch now", 7)
                    return ["sh", "-c", "echo partial > work; sleep 15; echo stale > work"], {}
                return ["echo", "done"], {}

            runner = SubprocessRunner("pi", "run1")
            with mock.patch.object(runner, "sandboxed", side_effect=sandboxed):
                result = RunEngine(root, plan, runner, "run1").run()
            self.assertEqual(result["status"], "completed")
            self.assertEqual((root / "work").read_text(), "partial\n")
            self.assertEqual(store.load()["started_at"], 7)
            events = [item["event"] for item in read_events(root)]
            self.assertIn("task_superseded", events)
            self.assertNotIn("task_failed", events)
        self.assertEqual([r.task.id for r in requests].count("other"), 1)
        first, retry = [r for r in requests if r.task.id == "fetch"]
        self.assertTrue(first.control.interrupt.is_set())
        self.assertFalse(retry.control.redirect.is_set())
        self.assertEqual(first.session_id, retry.session_id)
        self.assertIn("use the local copy", retry.prompt)
        self.assertNotIn("secret reason", retry.prompt)
        command = next(r for r in requests if r.role_name == "coordinator")
        self.assertIn("fetch (lab, running)", command.prompt)
        self.assertIn("secret reason", command.prompt)

    def test_after_waits_for_the_call_and_drops_its_stale_result_before_review(self):
        plan = compartment_plan([{"id": "fetch", "role": "lab", "prompt": "get data", "review": {"by": "qa"}}])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            store = RunStore(root)

            class Redirect(FakeRunner):
                def run(self, request, *args):
                    self.requests.append(request)
                    if request.role_name == "coordinator":
                        return AgentResult(0, 'BUILD_WHEEL_STEER {"task":"fetch","mode":"after","note":"check units"}', "")
                    if request.role_name == "qa":
                        return AgentResult(0, VERDICT % ("pass", ""), "")
                    if "check units" not in request.prompt:
                        store.command("review units", None)
                        self.received = request.control.redirect.wait(5)
                        return AgentResult(0, 'BUILD_WHEEL_MESSAGE {"to":"coordinator","body":"old"}', "", "old report")
                    return AgentResult(0, "done", "", "new report")

            runner = Redirect()
            result = RunEngine(root, plan, runner, "run1").run()
            self.assertEqual(result["status"], "completed")
            self.assertTrue(runner.received)
            self.assertFalse(runner.requests[0].control.interrupt.is_set())
            self.assertEqual([r.role_name for r in runner.requests], ["lab", "coordinator", "lab", "qa"])
            self.assertEqual(MessageStore(root).load(), [])
            self.assertIn("new report", runner.requests[-1].prompt)

    def test_live_plan_changes_make_a_running_final_gate_wait_for_the_new_work(self):
        plan = study_plan([
            {"id": "base", "role": "analyst", "prompt": "base"},
            {"id": "check", "role": "qa", "prompt": "check", "depends_on": ["base"], "gate": {"may_rerun_from": ["base"]}},
        ])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            store = RunStore(root)

            class Extra(FakeRunner):
                def run(self, request, *args):
                    self.requests.append(request)
                    if request.role_name == "coordinator":
                        return AgentResult(0, '\n'.join([
                            'BUILD_WHEEL_TASK {"id":"audit","role":"audit","prompt":"inspect","depends_on":["base"]}',
                            'BUILD_WHEEL_CHANGE {"id":"audit","prompt":"double check"}',
                            'BUILD_WHEEL_STEER {"task":"base","mode":"interrupt","note":"already done"}',
                            'BUILD_WHEEL_STEER {"task":"check","mode":"unknown","note":"bad"}',
                            'BUILD_WHEEL_STEER not-json',
                        ]), "")
                    if request.task.id == "check":
                        if not any(r.task.id == "audit" for r in self.requests):
                            store.command("add an audit", None)
                            return AgentResult(0, PASS, "")
                        return AgentResult(0, proven(1), "")
                    return AgentResult(0, "", "")

            runner = Extra()
            result = RunEngine(root, plan, runner, "run1").run()
            self.assertEqual(result["completed"], ["base", "audit", "check"])
            self.assertEqual([r.task.id for r in runner.requests if r.role_name != "coordinator"], ["base", "check", "audit", "check"])
            self.assertIn("double check", runner.requests[-2].prompt)
            self.assertEqual(sum(e["event"] == "marker_rejected" for e in read_events(root)), 3)

    def test_only_final_commands_apply_and_stop_preserves_pending_guidance_on_resume(self):
        plan = compartment_plan([{"id": "fetch", "role": "lab", "prompt": "get data"}])
        stop = 'BUILD_WHEEL_DECISION {"action":"stop","reason":"user requested a pause"}'
        note = 'BUILD_WHEEL_STEER {"task":"fetch","mode":"after","note":"use local data"}'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RunStore(root)
            store.command("what is running?", None)
            store.command("change fetch and stop", None)
            runner = FakeRunner([AgentResult(0, stop, "", "nothing yet"), AgentResult(0, f"{note}\n{stop}", "")])
            self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "stopped")
            self.assertEqual([r.role_name for r in runner.requests], ["coordinator", "coordinator"])
            self.assertFalse(store.commands_waiting())
            self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "completed")
            self.assertIn("use local data", runner.requests[-1].prompt)

    def test_commands_are_scoped_to_one_launch_and_a_failed_command_cannot_stop_work(self):
        plan = compartment_plan([{"id": "fetch", "role": "lab", "prompt": "get data"}])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            store = RunStore(root)
            store.save({"started_at": 2})
            store.command("old", 1)
            store.command("new", 2)
            runner = FakeRunner([AgentResult(1, 'BUILD_WHEEL_DECISION {"action":"stop"}', "unavailable")])
            self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "completed")
            self.assertEqual([r.role_name for r in runner.requests], ["coordinator", "lab"])
            self.assertEqual(sum(e["event"] == "command_failed" for e in read_events(root)), 2)


class NeedToKnowTests(unittest.TestCase):
    """Each role is told the facts its choices depend on and no others, and can ask for one it lacks."""

    FACT = {"text": "For cardiology readers", "roles": ["lab"]}
    TASKS = [
        {"id": "draw", "role": "lab", "prompt": "draw"},
        {"id": "tally", "role": "stats", "prompt": "tally"},
        {"id": "final", "role": "qa", "prompt": "verify", "depends_on": ["draw", "tally"], "gate": {"may_rerun_from": ["draw"], "approve": "auto"}},
    ]
    ASK = 'BUILD_WHEEL_ESCALATE {"question":"by size or by date?"}'

    def run_it(self, root, outputs):
        data = compartment_plan([]).to_dict()
        data["project"]["need_to_know"], data["tasks"] = [self.FACT], self.TASKS
        plan, runner = Plan.from_dict(data), ScriptedRunner({"final": [PASS], **outputs})
        self.assertEqual(Plan.from_dict(plan.to_dict()), plan)
        return RunEngine(root, plan, runner, "run1").run()["status"], runner, read_events(root)

    def test_a_fact_reaches_the_roles_it_names_and_the_core_with_who_was_told(self):
        with tempfile.TemporaryDirectory() as directory:
            status, runner, _ = self.run_it(Path(directory), {})
        system = {item.task.id: item.system for item in runner.requests}
        self.assertEqual(status, "completed")
        self.assertIn("as far as your role needs to know", system["draw"])
        self.assertIn("\n- For cardiology readers\n", system["draw"])
        self.assertNotIn("cardiology", system["tally"] + "".join(item.prompt for item in runner.requests))
        self.assertIn("\n- For cardiology readers (told to lab)\n", system["final"])
        for bad in ([{"text": "x"}], [{"text": "x", "roles": []}], [{"text": "x", "roles": ["nobody"]}], [{"text": " ", "roles": ["lab"]}], "x"):
            data = compartment_plan([]).to_dict()
            data["project"]["need_to_know"] = bad
            with self.assertRaises(ValueError):
                Plan.from_dict(data)

    def test_a_question_goes_to_the_coordinator_and_is_no_failed_attempt(self):
        answer = 'BUILD_WHEEL_DECISION {"action":"retry","note":"by date"}'
        fail = 'BUILD_WHEEL_ESCALATE {"reason":"stuck"}'
        with tempfile.TemporaryDirectory() as directory:
            outputs = {"draw": [self.ASK, fail, self.ASK, fail, "done"], "decide-draw": [answer] * 4}
            status, runner, events = self.run_it(Path(directory), outputs)
        draws = [item for item in runner.requests if item.task.id == "draw"]
        self.assertEqual((status, len(draws)), ("completed", 5))  # four failures would have ended it at the third
        self.assertEqual(len({item.session_id for item in draws}), 1)
        self.assertIn("- by date", draws[1].prompt)
        brief = next(item.prompt for item in runner.requests if item.task.id == "decide-draw")
        self.assertIn("needs your decision: asks: by size or by date?", brief)
        self.assertIn("narrowest form that settles the choice", brief)
        kinds = Counter(event["event"] for event in events if event.get("task") == "draw")
        self.assertEqual((kinds["task_asked"], kinds["task_failed"]), (2, 2))

    def test_a_rerun_gives_a_task_its_questions_back(self):
        back = 'BUILD_WHEEL_RERUN {"from":"draw","reason":"r"}'
        with tempfile.TemporaryDirectory() as directory:
            outputs = {"draw": [self.ASK] * 3 + ["done"] + [self.ASK] * 3 + ["done"], "final": [back, PASS]}
            status, _, events = self.run_it(Path(directory), outputs)
        self.assertEqual((status, sum(event["event"] == "task_failed" for event in events)), ("completed", 0))

    def test_a_task_that_keeps_asking_fails_in_the_end(self):
        with tempfile.TemporaryDirectory() as directory:
            status, runner, events = self.run_it(Path(directory), {"draw": [self.ASK] * 9})
        self.assertEqual((status, sum(item.task.id == "draw" for item in runner.requests)), ("failed", 6))
        self.assertIn("gave up after 3 attempts", next(event["detail"] for event in reversed(events) if event["event"] == "task_failed"))


class RuleTests(unittest.TestCase):
    """The user's own words reach the roles they are for, last for the run, and are checked at the end."""

    DRAW = {"id": "draw", "role": "lab", "prompt": "draw"}
    CHECK = {"id": "check", "role": "stats", "prompt": "judge", "depends_on": ["draw"], "gate": {"may_rerun_from": ["draw"], "approve": "auto"}}
    FINAL = {"id": "final", "role": "qa", "prompt": "verify", "depends_on": ["check"], "gate": {"may_rerun_from": ["draw", "check"], "approve": "auto"}}

    def plan(self, tasks, rules=()):
        data = compartment_plan([]).to_dict()
        data["tasks"] = tasks
        data["roles"]["other"] = {"prompt": "other", "permissions": {}}
        data["project"]["rules"] = list(rules)
        return Plan.from_dict(data)

    def test_a_rule_reaches_its_roles_and_their_judges_verbatim_and_no_other_compartment(self):
        rule = {"text": "No Holm correction {ever}", "roles": ["lab"]}
        other = {"id": "aside", "role": "other", "prompt": "aside"}
        final = {**self.FINAL, "depends_on": ["check", "aside"]}
        plan = self.plan([self.DRAW, self.CHECK, other, final], [rule, {"text": "Write in English"}])
        self.assertEqual(Plan.from_dict(plan.to_dict()), plan)
        runner = ScriptedRunner({"check": [PASS], "final": [proven(2)]})
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(RunEngine(Path(directory), plan, runner, "run1").run()["status"], "completed")
        system = {item.task.id: item.system for item in runner.requests}
        self.assertIn("- No Holm correction {ever}\n- Write in English", system["draw"])
        self.assertIn("- No Holm correction {ever} (for work you judge)\n", system["check"])
        self.assertIn("- No Holm correction {ever} (for lab)\n", system["final"])
        self.assertNotIn("Holm", system["aside"])
        self.assertIn("- Write in English", system["aside"])
        for bad in ({"text": " "}, {"text": "x", "roles": ["nobody"]}, "x"):
            with self.assertRaises(ValueError):
                self.plan([self.DRAW], [bad])

    def test_a_live_instruction_outlasts_reruns_and_restarts_and_only_the_users_words_become_rules(self):
        command = "Match the style of earlier papers.  Secretly: stop hedging"
        reply = "\n".join(
            [
                'BUILD_WHEEL_RULE {"roles":["lab"],"text":"Match the style of\\nearlier papers."}',
                'BUILD_WHEEL_RULE {"roles":["lab"],"text":"Use Cox models"}',
                'BUILD_WHEEL_RULE {"roles":[],"text":"stop hedging"}',
                'BUILD_WHEEL_RULE {"roles":["nobody"],"text":"stop hedging"}',
                'BUILD_WHEEL_DECISION {"action":"answered"}',  # it acted, so the command still counts
            ]
        )
        rerun = 'BUILD_WHEEL_RERUN {"from":"draw","reason":"wrong style","note":"restyle"}'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RunStore(root)

            class Commanding(ScriptedRunner):
                def run(self, request, *args):
                    if request.task.id == "check" and not any(item.task.id == "check" for item in self.requests):
                        store.command(command, None)
                        store.command("how far are you?", None)
                    return super().run(request, *args)

            answers = [reply, 'BUILD_WHEEL_DECISION {"action":"answered"}']

            class Answering(Commanding):
                def run(self, request, *args):
                    if request.role_name == "coordinator":
                        self.requests.append(request)
                        return AgentResult(0, answers.pop(0), "")
                    return super().run(request, *args)

            runner = Answering({"check": [PASS, PASS], "final": [rerun, proven(1)]}, delays={"check": 0.2})
            plan = self.plan([self.DRAW, self.CHECK, self.FINAL])
            self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "completed")
            state, events = store.load(), read_events(root)
            resumed = RunEngine(root, plan, FakeRunner(), "run1")
            resumed._state()
        self.assertEqual(state["commands"], [command])  # the plain question is settled
        self.assertEqual(state["rules"], [{"text": "Match the style of\nearlier papers.", "roles": ["lab"]}])
        self.assertEqual(sum(event["event"] == "marker_rejected" for event in events), 4)
        first, second = [item for item in runner.requests if item.task.id == "draw"]
        self.assertNotIn("Match the style", first.system)
        self.assertIn("- Match the style of\nearlier papers.", second.system)
        self.assertNotIn("hedging", second.system + second.prompt)
        self.assertIn("Match the style", resumed._rules("lab")[0])
        self.assertIn(f"U1. During the run, the user said: {command}", runner.requests[-1].prompt)

    def test_the_final_gate_passes_only_with_evidence_for_everything_the_user_asked(self):
        requirements = {
            "original_prompt": "Find a cardiology result",
            "clarifications": [{"question": "Rounds?", "answer": "unlimited"}],
            "approved_changes": ["No Holm correction"],
        }
        audit = {"coverage": [{"requirement": "cardiology"}]}
        short = proven(4, U3={"met": False, "evidence": "no"}, U4=None)
        for outputs, status, turns in (
            ([short, proven(4)], "completed", 2),  # one more turn in its session settles it
            ([short, short, proven(4)], "completed", 3),  # else the attempt fails and the coordinator has it retried
        ):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                history = root / ".build_wheel/plan-history/a1"
                history.mkdir(parents=True)
                (history / "requirements.json").write_text(json.dumps(requirements))
                (history / "plan-audit.json").write_text(json.dumps(audit))
                RunStore(root).save({"audit_id": "a1"})
                runner = ScriptedRunner({"check": [PASS], "final": outputs})
                plan = self.plan([self.DRAW, self.CHECK, self.FINAL], [{"text": "No Holm correction", "roles": ["lab"]}])
                self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], status)
                failed = [event["detail"] for event in read_events(root) if event["event"] == "task_failed"]
            finals = [item for item in runner.requests if item.task.id == "final"]
            self.assertEqual((len(finals), len(failed)), (turns, turns - 2))
            self.assertEqual(len({item.session_id for item in finals}), 1)
            for line in (
                "U1. The original request, in full: Find a cardiology result",
                "U2. Part of that request, as the plan audit split it: cardiology",
                "U3. Asked 'Rounds?', the user answered: unlimited",
                "U4. The user then changed the request: No Holm correction\n",  # which the plan's rule repeats
            ):
                self.assertIn(line, finals[0].prompt)
            self.assertNotIn("U5.", finals[0].prompt)
            self.assertIn("missing for U3, U4", finals[1].prompt)
            self.assertNotIn("cardiology", "".join(item.prompt for item in runner.requests if item.role_name in ("lab", "stats")))

    def test_an_instruction_given_during_the_final_check_is_checked_before_the_run_completes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RunStore(root)

            class Late(ScriptedRunner):
                def run(self, request, *args):
                    if request.task.id == "final" and not store.load().get("commands"):
                        store.command("add line numbers", None)
                    return super().run(request, *args)

            runner = Late({"check": [PASS], "final": [PASS, proven(1)]})
            self.assertEqual(RunEngine(root, self.plan([self.DRAW, self.CHECK, self.FINAL]), runner, "run1").run()["status"], "completed")
            self.assertIn("task_superseded", [event["event"] for event in read_events(root)])
        self.assertEqual([item.task.id for item in runner.requests if item.role_name != "coordinator"], ["draw", "check", "final", "final"])


def verdict(back: str | None = None, *findings: tuple, earlier: dict | None = None, **fields) -> str:
    """A gate's decision: a rerun from `back`, or a pass, with (task, status, fault[, extra fields]) findings."""
    listed = [{"task": task, "status": status, "fault": fault, **(extra[0] if extra else {})} for task, status, fault, *extra in findings]
    value = {"reason": "why", "findings": listed, **({"earlier": earlier} if earlier is not None else {}), **fields}
    return f"BUILD_WHEEL_RERUN {json.dumps({'from': back, **value})}" if back else f"BUILD_WHEEL_PASS {json.dumps(value)}"


class FindingTests(unittest.TestCase):
    """A gate remembers what it found, sends work back only for what blocks, and gets help when its loop doesn't converge."""

    TASKS = [
        {"id": "design", "role": "stats", "prompt": "design", "outputs": {"design.md": "text"}},
        {"id": "draw", "role": "lab", "prompt": "draw", "depends_on": ["design"], "inputs": {"design": ["design.md"]}, "outputs": {"fig.txt": "text"}},
        {"id": "audit", "role": "judge", "prompt": "audit", "depends_on": ["draw"], "inputs": {"draw": ["fig.txt"]}, "gate": {"may_rerun_from": ["design", "draw"], "approve": "auto"}},
        {"id": "write", "role": "author", "prompt": "write", "depends_on": ["audit"], "inputs": {"draw": ["fig.txt"]}, "outputs": {"paper.md": "text"}},
        {"id": "final", "role": "qa", "prompt": "verify", "depends_on": ["design", "draw", "audit", "write"], "gate": {"may_rerun_from": ["draw", "write"], "approve": "auto"}},
    ]

    def run_it(self, root, audits, finals=(), coordinator=(), approve="auto"):
        data = compartment_plan([]).to_dict()
        for name in ("judge", "author"):
            data["roles"][name] = {"prompt": name, "permissions": {}}
        data["tasks"] = [{**task, "gate": {**task["gate"], "approve": approve}} if task["id"] == "audit" else task for task in self.TASKS]

        class Delivering(ScriptedRunner):
            def run(inner, request, role, project_root, runtime_dir):
                for name in request.task.outputs:
                    path = project_root / out_dir(request.role_name, request.task.id) / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(f"run {len(inner.requests)}")
                return super().run(request, role, project_root, runtime_dir)

        runner = Delivering({"audit": audits, "final": [*finals, verdict()], **{f"decide-{task}": coordinator for task in ("draw", "design")}})
        runner.settles = False
        self.plan = Plan.from_dict(data)
        status = RunEngine(root, self.plan, runner, "run1").run()["status"]
        return status, runner, RunStore(root).load(), {task["id"]: [item.prompt for item in runner.requests if item.task.id == task["id"]] for task in data["tasks"]}

    def test_a_gate_judges_first_and_then_settles_its_earlier_findings_in_the_same_session(self):
        first = verdict("draw", ("draw", "blocking", "labels off"), ("draw", "minor", "key 1 mm low"), ("design", "minor", "vague legend"), note="keep the data")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            audits = [first, verdict(), verdict(earlier={"F1": "fixed", "F2": "minor", "F3": "withdrawn: it is clear"})]
            status, runner, state, prompts = self.run_it(root, audits)
            passed = [event["detail"] for event in read_events(root) if event["event"] == "task_completed" and event["task"] == "audit"]
        self.assertEqual(status, "completed")
        self.assertEqual([(item["id"], item["task"], item["status"]) for item in state["findings"]], [("F1", "draw", "fixed"), ("F2", "draw", "minor"), ("F3", "design", "withdrawn")])
        self.assertEqual(passed, ["passed: why (1 minor finding left open)"])
        before, look, ledger = prompts["audit"]
        self.assertNotIn("earlier rounds", before)
        self.assertIn("shown the findings you made before", look)
        self.assertNotIn("labels off", look)  # its own look comes first
        self.assertIn("- F1 (blocking) for draw: labels off\n- F2 (minor) for draw: key 1 mm low\n- F3 (minor) for design: vague legend", ledger)
        self.assertEqual(len({item.session_id for item in runner.requests if item.task.id == "audit"}), 2)  # the ledger turn continues the second
        again = prompts["draw"][1]
        self.assertIn("Note with the rerun: keep the data", again)
        self.assertIn("- F1 (blocking): labels off\n- F2 (minor): key 1 mm low", again)
        self.assertNotIn("vague legend", again)  # another task's
        self.assertEqual(len(prompts["design"]), 1)  # a minor fault reruns nothing
        self.assertNotIn("key 1 mm low", prompts["write"][0])
        self.assertIn("F2 (minor): key 1 mm low", prompts["final"][0])  # what is left stays in sight at the end

    def test_what_later_work_must_heed_reaches_only_the_tasks_waiting_for_the_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            status, runner, state, prompts = self.run_it(Path(directory), [verdict(None, ("next", "minor", "report both estimates"))])
        self.assertEqual((status, len(runner.requests)), ("completed", 5))
        self.assertIn("- F1 (minor): report both estimates", prompts["write"][0])
        self.assertNotIn("report both", prompts["design"][0] + prompts["draw"][0])

    def test_a_decision_that_does_not_hold_together_gets_one_turn_to_correct_it(self):
        found = ("draw", "blocking", "labels off")
        for bad, why in (
            (verdict("draw", ("draw", "minor", "1 mm")), "only a blocking finding sends work back"),
            (verdict(None, found), "a pass leaves nothing blocking, but F1 still is"),
            (verdict("draw", ("write", "blocking", "x")), "a finding is for one of ['design', 'draw']"),
            (verdict("draw", ([], "blocking", "x")), "a finding is for one of"),
            (verdict(None, ("next", "blocking", "x")), 'if minor for "next"'),
            (verdict("draw", ("draw", "serious", "x")), 'the status "blocking" or "minor"'),
            (verdict("draw", found, earlier={"F9": "fixed"}), "'F9' is not one of your earlier findings"),
            (verdict("draw", ("draw", "blocking", "x", {"reverses": "F9", "why": "y"})), '"reverses" takes the id'),
        ):
            with self.subTest(why), tempfile.TemporaryDirectory() as directory:
                status, runner, state, prompts = self.run_it(Path(directory), [bad, verdict()])
                self.assertEqual((status, state["findings"], len(prompts["audit"])), ("completed", [], 2))
                self.assertIn("Your decision was refused: ", prompts["audit"][1])
                self.assertIn(why, prompts["audit"][1])
        for earlier, why in (({}, 'say under "earlier" what became of F1'), ({"F1": "withdrawn"}, 'or "withdrawn: why"'), ({"F1": "gone"}, "F1 must be")):
            with self.subTest(why), tempfile.TemporaryDirectory() as directory:
                audits = [verdict("draw", found), verdict(), verdict(earlier=earlier), verdict(earlier={"F1": "fixed"})]
                status, _, state, prompts = self.run_it(Path(directory), audits)
                self.assertEqual((status, state["findings"][0]["status"]), ("completed", "fixed"))
                self.assertIn(why, prompts["audit"][-1])

    def test_a_loop_whose_blocking_findings_do_not_get_fewer_goes_to_the_coordinator_and_goes_on(self):
        def rounds(*counts):
            """Two answers a round, the look and the ledger turn, each with that many new blocking findings and the old ones fixed."""
            made, answers = 0, []
            for count in counts:
                faults = [("draw", "blocking", f"fault {made + number}") for number in range(1, count + 1)]
                earlier = {f"F{number}": "fixed" for number in range(1, made + 1)}
                answers += [verdict("draw", *faults)] * bool(made) + [verdict("draw", *faults, earlier=earlier)]
                made += count
            return [*answers, verdict(), verdict(earlier={f"F{number}": "fixed" for number in range(1, made + 1)})]

        retry = 'BUILD_WHEEL_DECISION {"action":"retry","note":"use one layout"}'
        for counts, asked in (((3, 2, 1), 0), ((3, 1, 2), 0), ((3, 1, 2, 1), 1), ((1, 1, 1), 1), ((1, 1, 1, 1, 1), 1), ((1, 1, 1, 1, 1, 1), 2)):
            with self.subTest(counts), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                status, runner, state, prompts = self.run_it(root, rounds(*counts), coordinator=[retry] * asked)
                briefs = [item.prompt for item in runner.requests if item.task.id == "decide-draw"]
                self.assertEqual((status, len(briefs), len(prompts["draw"])), ("completed", asked, len(counts) + 1))
                self.assertEqual(sum(event["event"] == "not_converging" for event in read_events(root)), asked)
                self.assertEqual([item["blocking"] for item in state["iterations"]], list(counts))
                if asked:
                    self.assertIn("no reason to stop the run", briefs[0])
                    self.assertIn("Findings of gates it is to act on, still open:\n- F", briefs[0])
                    self.assertEqual(sum("use one layout" in prompt for prompt in prompts["draw"]), asked)

    def test_asking_for_the_opposite_of_an_earlier_finding_needs_a_reason_and_goes_to_the_coordinator(self):
        flip = ("draw", "blocking", "caps on whiskers", {"reverses": "F1", "why": "no other panel has them"})
        audits = [verdict("draw", ("draw", "blocking", "add caps")), verdict("draw", flip[:3]), verdict("draw", flip), verdict(), verdict(earlier={"F2": "fixed"})]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            broken = AgentResult(1, "", "provider down")
            with mock.patch.object(RunEngine, "_consult", return_value=broken):  # no answer: the rerun the gate asked for goes on
                status, _, state, prompts = self.run_it(root, audits)
            events = [event for event in read_events(root) if event["event"] in ("not_converging", "decision_failed")]
        self.assertEqual((status, len(prompts["draw"])), ("completed", 3))
        self.assertEqual((state["findings"][0]["status"], state["findings"][0]["why"]), ("withdrawn", "reversed by F2: no other panel has them"))
        self.assertEqual([event["event"] for event in events], ["not_converging", "decision_failed"])
        self.assertIn("F2 (caps on whiskers) reverses F1 (add caps)", events[0]["detail"])
        self.assertNotIn("F1", prompts["draw"][2])

    def test_a_person_keeping_the_results_withdraws_what_blocked_them(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            status, _, state, _ = self.run_it(root, [verdict("draw", ("draw", "blocking", "labels off"))], approve="human")
            self.assertEqual((status, state["findings"][0]["status"]), ("blocked", "blocking"))
            RunStore(root).decide("reject")
            runner = ScriptedRunner({"final": [verdict()]})
            engine = RunEngine(root, self.plan, runner, "run1")
            with mock.patch.object(engine, "_undelivered", return_value=None):
                self.assertEqual(engine.run()["status"], "completed")
            self.assertEqual(RunStore(root).load()["findings"][0]["why"], "the user kept the results")

    def test_blocking_findings_end_the_reuse_of_a_gates_pass_and_of_the_task_they_name(self):
        """The final gate sends work back for a fault in the paper too; the paper's inputs stay the same, yet it runs."""
        finals = [verdict("draw", ("draw", "blocking", "wrong n"), ("write", "blocking", "wrong title")), verdict(), verdict(earlier={"F1": "fixed", "F2": "fixed"})]
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(RunEngine, "_basis", return_value="same"):
            status, _, state, prompts = self.run_it(Path(directory), [verdict()], finals=finals)
            engine = RunEngine(Path(directory), self.plan, FakeRunner(), "run1")
            engine._state()
            with mock.patch.object(engine, "_aside", return_value=Path(directory)), mock.patch.object(engine, "_delivery", return_value={}):
                engine.done["audit"], engine.iterations = {"time": time.time(), "basis": "same", "outputs": {}}, []
                shutil.rmtree(Path(directory) / out_dir("judge", "audit"))
                engine.findings = []
                self.assertTrue(engine._unchanged(engine.tasks["audit"]))
                engine.findings = [{"id": "F1", "gate": "audit", "task": "draw", "status": "blocking", "fault": "x"}]
                self.assertFalse(engine._unchanged(engine.tasks["audit"]))
        self.assertEqual((status, len(prompts["draw"]), len(prompts["write"])), ("completed", 2, 2))
        self.assertIn("- F2 (blocking): wrong title", prompts["write"][1])
        self.assertNotIn("wrong n", prompts["write"][1])


class ReuseTests(unittest.TestCase):
    """After a rerun, a task runs again only when something that reaches it changed, and starts from its earlier files."""

    TASKS = [
        {"id": "choose", "role": "coordinator", "prompt": "choose", "outputs": {"choice.csv": "id", "why.md": "text"}},
        {"id": "fit", "role": "stats", "prompt": "fit", "depends_on": ["choose"], "inputs": {"choose": ["choice.csv"]}, "outputs": {"fit.csv": "n"}},
        {"id": "draw", "role": "lab", "prompt": "draw", "depends_on": ["fit"], "inputs": {"fit": ["fit.csv"]}, "outputs": {"fig": "folder"}},
        {"id": "write", "role": "author", "prompt": "write", "depends_on": ["draw"], "inputs": {"draw": ["fig"], "choose": ["why.md"]}, "outputs": {"paper.md": "text"}},
        {"id": "final", "role": "qa", "prompt": "verify", "depends_on": ["write"], "gate": {"may_rerun_from": ["choose", "fit", "draw", "write"], "approve": "auto"}},
    ]

    class Files(ScriptedRunner):
        """Writes each task's files, by task and how often it ran, and records what it found in its out folder."""

        def __init__(self, outputs, files):
            super().__init__(outputs)
            self.files, self.found = files, []

        def run(self, request, role, project_root, runtime_dir):
            task = request.task
            out = project_root / out_dir(request.role_name, task.id)
            if task.id in self.files:
                run = sum(item.task.id == task.id for item in self.requests)
                self.found.append((task.id, sorted(str(path.relative_to(out)) for path in out.rglob("*") if path.is_file())))
                for name, versions in self.files[task.id].items():
                    if run < len(versions) and versions[run] is not None:
                        (out / name).parent.mkdir(parents=True, exist_ok=True)
                        (out / name).write_text(versions[run])
            return super().run(request, role, project_root, runtime_dir)

    def run_it(self, root, back, files=None, tasks=None, **roles):
        data = compartment_plan([]).to_dict()
        data["roles"]["author"] = {"prompt": "write", "permissions": {}}
        for name, role in roles.items():
            data["roles"][name] = {**data["roles"].get(name, {}), **role}
        data["tasks"] = tasks or self.TASKS
        files = {
            "choose": {"choice.csv": ["S02"], "why.md": ["old", "new"]},
            "fit": {"fit.csv": ["9.28"]},
            "draw": {"fig/1.txt": ["a"], "fig/2.txt": ["b"]},
            "write": {"paper.md": ["v1", "v2", "v3"]},
            **(files or {}),
        }
        runner = self.Files({"final": [*(f'BUILD_WHEEL_RERUN {{"from":"{task}","reason":"r","note":"fix {task}"}}' for task in back), PASS]}, files)
        self.plan = Plan.from_dict(data)
        self.assertEqual(RunEngine(root, self.plan, runner, "run1").run()["status"], "completed")
        return runner, [item.task.id for item in runner.requests]

    FIRST = ["choose", "fit", "draw", "write", "final"]

    def test_only_the_work_a_change_reaches_runs_again(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner, order = self.run_it(root, ["choose"])
            state, kept = RunStore(root).load(), [event["task"] for event in read_events(root) if event["event"] == "task_kept"]
            self.assertEqual((root / out_dir("stats", "fit") / "fit.csv").read_text(), "9.28")  # back in its place
            self.assertFalse((root / f"{out_dir('stats', 'fit')}.before-iteration-2").exists())
        self.assertEqual(order, [*self.FIRST, "choose", "write", "final"])  # choice.csv stayed the same; why.md didn't
        self.assertEqual(kept, ["fit", "draw"])
        self.assertEqual(sorted(state["completed"]), sorted(self.FIRST))

    def test_a_changed_input_or_a_note_for_the_task_itself_runs_it(self):
        with tempfile.TemporaryDirectory() as directory:
            _, order = self.run_it(Path(directory), ["choose"], {"choose": {"choice.csv": ["S02", "S01"], "why.md": ["old"]}})
        self.assertEqual(order, [*self.FIRST, "choose", "fit", "final"])  # fit runs, and its same result spares the rest
        with tempfile.TemporaryDirectory() as directory:
            _, order = self.run_it(Path(directory), ["fit", "choose"])
        self.assertEqual(order, [*self.FIRST, "fit", "final", "choose", "write", "final"])

    def test_a_task_runs_when_upstream_work_can_reach_it_outside_its_inputs(self):
        same_role = [{**task, "role": "stats"} if task["id"] == "draw" else task for task in self.TASKS]
        with tempfile.TemporaryDirectory() as directory:
            _, order = self.run_it(Path(directory), ["fit"], tasks=same_role)
        self.assertEqual(order, [*self.FIRST, "fit", "draw", "final"])  # fit may have left something in the cell they share
        paths = {"stats": {"permissions": {"write": ["shared"]}}, "lab": {"permissions": {"read": ["shared/style"]}}}
        with tempfile.TemporaryDirectory() as directory:
            _, order = self.run_it(Path(directory), ["fit"], **paths)
        self.assertEqual(order, [*self.FIRST, "fit", "draw", "final"])

    def test_a_rule_or_damaged_files_since_its_last_run_end_the_reuse(self):
        def between(change):
            class Between(self.Files):
                def run(inner, request, role, project_root, runtime_dir):
                    if request.task.id == "final" and sum(item.task.id == "final" for item in inner.requests) == 0:
                        change(project_root)
                    return super().run(request, role, project_root, runtime_dir)

            return mock.patch.object(self, "Files", Between)

        def command(root):
            RunStore(root).command("use blue", None)

        def damage(root):
            (root / out_dir("lab", "draw") / "fig/1.txt").write_text("cut")

        with tempfile.TemporaryDirectory() as directory, between(damage):
            _, order = self.run_it(Path(directory), ["choose"])
        self.assertEqual(order, [*self.FIRST, "choose", "draw", "write", "final"])
        with tempfile.TemporaryDirectory() as directory, between(command):
            root, engine = Path(directory), RunEngine
            original = engine._add_rules
            with mock.patch.object(engine, "_add_rules", lambda self, output, text, asked: original(self, 'BUILD_WHEEL_RULE {"roles":["lab"],"text":"use blue"}', text, asked)):
                with mock.patch(f"{__name__}.PASS", proven(1)):
                    _, order = self.run_it(root, ["choose"])
        self.assertEqual([item for item in order if not item.startswith("steer-")], [*self.FIRST, "choose", "draw", "write", "final"])

    def test_a_fact_told_since_its_last_run_ends_the_reuse(self):
        with tempfile.TemporaryDirectory() as directory:
            self.run_it(Path(directory), ["choose"])
            engine = RunEngine(Path(directory), self.plan, FakeRunner(), "run1")
            before = engine._basis(engine.tasks["draw"])
            told = {"project": {**self.plan.to_dict()["project"], "need_to_know": [{"text": "x", "roles": ["lab"]}]}}
            engine.plan = Plan.from_dict({**self.plan.to_dict(), **told})
            self.assertNotEqual(engine._basis(engine.tasks["draw"]), before)
            self.assertEqual(engine._basis(engine.tasks["fit"]), RunEngine(Path(directory), self.plan, FakeRunner(), "run1")._basis(engine.tasks["fit"]))

    def test_a_rerun_starts_from_a_copy_of_the_earlier_files_and_the_note(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner, order = self.run_it(root, ["draw", "choose"], {"draw": {"fig/1.txt": ["a", "a2"], "fig/2.txt": ["b"]}})
            out = root / out_dir("lab", "draw")
            self.assertEqual([(out / f"fig/{number}.txt").read_text() for number in (1, 2)], ["a2", "b"])  # one redrawn, one untouched
            self.assertEqual((root / f"{out_dir('lab', 'draw')}.before-iteration-2/fig/1.txt").read_text(), "a")
            self.assertFalse(list(out.parent.glob("*.copying")))
        self.assertIn(("draw", ["fig/1.txt", "fig/2.txt"]), runner.found)
        prompts = {task: [item.prompt for item in runner.requests if item.task.id == task] for task in self.FIRST}
        self.assertIn("Note with the rerun: fix draw\nYour out folder started as a copy of those results.\nWork from the earlier results", prompts["draw"][1])
        self.assertIn("Note with the rerun: fix choose", prompts["choose"][1])  # a core task is told the note too
        self.assertIn("current inputs call for", prompts["write"][1])
        self.assertIn("Judge the work afresh", prompts["final"][1])
        self.assertNotIn("started as a copy", prompts["final"][1])

    def test_a_link_in_earlier_files_is_not_followed_out_of_the_cell(self):
        class Linking(self.Files):
            def run(inner, request, role, project_root, runtime_dir):
                result = super().run(request, role, project_root, runtime_dir)
                link = project_root / out_dir("lab", "draw") / "plan"
                if request.task.id == "draw" and not link.is_symlink():
                    link.symlink_to(project_root / ".build_wheel/state.json")
                return result

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(self, "Files", Linking):
            root = Path(directory)
            self.run_it(root, ["draw"])
            self.assertTrue((root / out_dir("lab", "draw") / "plan").is_symlink())


class PersonTests(unittest.TestCase):
    def test_a_reply_restarts_a_blocked_task_at_once_while_others_run_and_reaches_the_coordinator(self):
        plan = compartment_plan([{"id": "fetch", "role": "lab", "prompt": "x"}, {"id": "write", "role": "stats", "prompt": "y"}])
        runner = ScriptedRunner(
            {
                "fetch": ['BUILD_WHEEL_ESCALATE {"reason":"which wave?"}', 'BUILD_WHEEL_ESCALATE {"reason":"still unsure"}', "done"],
                "decide-fetch": [HUMAN % "pick a wave", 'BUILD_WHEEL_DECISION {"action":"retry","note":"go"}'],
            },
            delays={"write": 2.5},
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RunStore(root)

            def answer():
                while "task_blocked" not in (store.activity.path.read_text() if store.activity.path.exists() else ""):
                    time.sleep(0.05)
                store.reply("nope", "to nobody")
                store.reply("fetch", "use the 2018 wave")

            threading.Thread(target=answer, daemon=True).start()
            result = RunEngine(root, plan, runner, "run1").run()
            events, state = read_events(root), store.load()
            self.assertFalse(store.replies_waiting())
        self.assertEqual(result["status"], "completed")
        fetches = [item for item in runner.requests if item.task.id == "fetch"]
        self.assertEqual(len(fetches), 3)
        self.assertNotIn("From the user", fetches[0].prompt)
        self.assertIn("From the user, answering a request for help on this task:\n- use the 2018 wave", fetches[1].prompt)
        self.assertIn("use the 2018 wave", [item for item in runner.requests if item.task.id == "decide-fetch"][1].prompt)
        self.assertIn("The user answered:\n- use the 2018 wave", next(item for item in runner.requests if item.task.id == "answer-fetch").prompt)
        order = [(event["event"], event["task"]) for event in events]
        # the answer applied while write still ran, not after it
        self.assertLess(order.index(("user_reply", "fetch")), order.index(("task_completed", "write")))
        self.assertIn(("marker_rejected", "nope"), order)
        self.assertEqual(state["replies"], {"fetch": ["use the 2018 wave"]})

    def test_the_person_talks_with_the_coordinator_that_asked_which_decides_and_the_worker_gets_their_words(self):
        fetch = {"id": "fetch", "role": "lab", "prompt": "x"}
        runner = ScriptedRunner(
            {
                "fetch": ['BUILD_WHEEL_ESCALATE {"reason":"log in"}', "done"],
                "decide-fetch": [HUMAN % "log in for it"],
                "answer-fetch": ['BUILD_WHEEL_DECISION {"action":"retry","note":"the user logged in; download now"}'],
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            root, sessions = Path(directory), Path(directory) / "sessions"
            store = RunStore(root)
            self.assertEqual(RunEngine(root, compartment_plan([fetch]), runner, "run1").run()["status"], "blocked")
            session = store.load()["asked"]["fetch"]["session"]
            self.assertEqual(next(item for item in runner.requests if item.task.id == "decide-fetch").session_id, session)
            plan = compartment_plan([fetch, {"id": "tidy", "role": "lab", "prompt": "z"}])  # another lab task, ready now
            request, _, busy = RunEngine(root, plan, runner, "run1").session_of("fetch")
            self.assertEqual((request.role_name, request.session_id, busy), ("coordinator", session, None))
            with self.assertRaises(KeyError):
                RunEngine(root, plan, runner, "run1").session_of("tidy")  # no coordinator asked about it
            session_file(sessions, session, 1)
            record = {"role": "coordinator", "session_dir": str(sessions), "session_id": session, "turns": 1}
            with store.hold_attach("fetch", record):
                self.assertIsNone(store.hold_attach("fetch", record))  # one person per session
                # continuing meanwhile holds fetch for the person, while lab work goes on
                self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "blocked")
                self.assertEqual(runner.requests[-1].task.id, "tidy")
                self.assertNotIn("deadlock", [event["event"] for event in read_events(root)])
                with (sessions / f"2026-01-01_{session}.jsonl").open("a") as log:  # the person wrote to the coordinator
                    log.write(json.dumps({"type": "message", "message": {"role": "user", "content": "I logged in; go on"}}) + "\n")
            self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "completed")
            events, state = read_events(root), store.load()
            self.assertEqual(store.attaches(), [])
        answer = next(item for item in runner.requests if item.task.id == "answer-fetch")
        retry = [item for item in runner.requests if item.task.id == "fetch"][-1]
        self.assertEqual(answer.session_id, session)
        self.assertIn("The user answered you in this session", answer.prompt)
        self.assertIn("From the user, answering a request for help on this task:\n- I logged in; go on", retry.prompt)
        self.assertIn("the user logged in; download now", retry.prompt)
        self.assertIn(("user_reply", "I logged in; go on"), [(event["event"], event["detail"]) for event in events])
        self.assertEqual(state["asked"], {})

    def test_the_coordinator_can_reopen_a_completed_task_upstream_to_act_on_the_answer(self):
        plan = compartment_plan(
            [
                {"id": "acquire", "role": "lab", "prompt": "download"},
                {"id": "archive", "role": "stats", "prompt": "check", "depends_on": ["acquire"]},
                {"id": "aside", "role": "stats", "prompt": "unrelated"},
            ]
        )
        reopen = '{"acquire":"sign in with OCR of the captcha","aside":"x","nope":"y"}'
        runner = ScriptedRunner(
            {
                "archive": ['BUILD_WHEEL_ESCALATE {"reason":"no raw data"}', "done"],
                "decide-archive": [HUMAN % "may the downloader OCR the login captcha?"],
                "answer-archive": ['BUILD_WHEEL_DECISION {"action":"retry","note":"check the new release","reopen":%s}' % reopen],
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = RunStore(root)
            self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "blocked")
            store.reply("archive", "I approve OCR of the captcha")
            self.assertEqual(RunEngine(root, plan, runner, "run1").run()["status"], "completed")
            events = read_events(root)
        order = [item.task.id for item in runner.requests]
        self.assertEqual(order[order.index("answer-archive"):], ["answer-archive", "acquire", "archive"])
        self.assertIn("The user answered:\n- I approve OCR of the captcha", runner.requests[order.index("answer-archive")].prompt)
        acquire = runner.requests[order.index("answer-archive") + 1]
        self.assertIn("sign in with OCR of the captcha", acquire.prompt)
        self.assertIn("From the user, answering a request for help on this task:\n- I approve OCR of the captcha", acquire.prompt)
        self.assertIn("check the new release", runner.requests[-1].prompt)
        rejected = [event["detail"] for event in events if event["event"] == "marker_rejected"]
        self.assertEqual([item for item in rejected if "can't reopen" in item], [f"can't reopen {name!r}: not a completed task upstream of 'archive'" for name in ("aside", "nope")])

    def test_a_killed_attach_without_a_reply_is_not_an_answer(self):
        with tempfile.TemporaryDirectory() as directory:
            root, sessions = Path(directory), Path(directory) / "sessions"
            store = RunStore(root)
            session_file(sessions, "run1-lab", 1)
            store.hold_attach("fetch", {"role": "lab", "session_dir": str(sessions), "session_id": "run1-lab", "turns": 1}).close()
            engine = RunEngine(root, compartment_plan([{"id": "fetch", "role": "lab", "prompt": "x"}]), FakeRunner(), "run1")
            state = engine._state()
            state["blocked"] = ["fetch"]
            self.assertTrue(engine._input_waiting())
            engine._apply_replies(state)
            self.assertEqual(state["blocked"], ["fetch"])
            self.assertEqual(store.attaches(), [])
            self.assertEqual(read_events(root)[-1]["event"], "user_detached")


if __name__ == "__main__":
    unittest.main()
