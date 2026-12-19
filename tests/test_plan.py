import copy
import tempfile
import unittest
from pathlib import Path

from build_wheel.models import Plan, PlanError
from build_wheel.plan import check_plan, load_plan, save_plan, template_plan


class PlanTests(unittest.TestCase):
    def test_write_paths_are_effective_read_paths(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["tasks"] = [{"id": "one", "role": "qa", "prompt": "run checks"}]
        plan = Plan.from_dict(data)
        self.assertIn(".build_wheel", plan.roles["qa"].permissions.read)

    def test_paths_cannot_escape_project(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["roles"]["qa"]["permissions"]["read"] = ["../private"]
        with self.assertRaises(PlanError):
            Plan.from_dict(data)

    def test_round_trip(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["tasks"] = [{"id": "one", "role": "qa", "prompt": "run checks"}]
        plan = Plan.from_dict(data)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.json"
            save_plan(path, plan)
            self.assertEqual(load_plan(path).to_dict(), plan.to_dict())

    def test_parallel_must_be_a_whole_number_of_at_least_one(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        self.assertEqual(Plan.from_dict(data).parallel, 3)
        for bad in (0, True, 2.5, "4"):
            data["runtime"]["parallel"] = bad
            with self.assertRaisesRegex(PlanError, "runtime.parallel"):
                Plan.from_dict(data)

    def test_dependency_cycles_are_rejected(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["tasks"] = [
            {"id": "a", "role": "qa", "prompt": "a", "depends_on": ["b"]},
            {"id": "b", "role": "qa", "prompt": "b", "depends_on": ["a"]},
        ]
        with self.assertRaisesRegex(PlanError, "cycle"):
            Plan.from_dict(data)

    def test_collaboration_scopes_tasks_to_participant_roles_and_round_trips(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["collaborations"] = {
            "auth": {"owner": "coordinator", "participants": ["coordinator", "qa"], "max_messages": 4}
        }
        data["tasks"] = [
            {"id": "build", "role": "qa", "prompt": "build", "collaboration_id": "auth"},
            {"id": "report", "role": "coordinator", "prompt": "report", "depends_on": ["build"], "collaboration_id": "auth"},
        ]
        plan = Plan.from_dict(data)
        self.assertEqual(plan.collaborations["auth"].max_messages, 4)
        self.assertEqual(plan.tasks[1].collaboration_id, "auth")
        self.assertEqual(Plan.from_dict(plan.to_dict()).to_dict(), plan.to_dict())

    def test_collaboration_rejects_a_non_participant_task_role(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["collaborations"] = {"auth": {"owner": "coordinator", "participants": ["coordinator", "qa"]}}
        data["tasks"] = [{"id": "build", "role": "git", "prompt": "build", "collaboration_id": "auth"}]
        with self.assertRaisesRegex(PlanError, "not a participant"):
            Plan.from_dict(data)

    def test_check_warns_when_collaboration_members_cannot_report_or_hand_off(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["collaborations"] = {"auth": {"owner": "coordinator", "participants": ["coordinator", "git", "qa"]}}
        data["tasks"] = [
            {"id": "build", "role": "git", "prompt": "x", "collaboration_id": "auth"},
            {"id": "test", "role": "qa", "prompt": "y", "depends_on": ["build"], "collaboration_id": "auth"},
        ]
        reached = "\n".join(message for _, message in check_plan(Plan.from_dict(data), Path(".")))
        self.assertNotIn("collaboration auth", reached)  # the template lets every role contact every other
        data["roles"]["git"]["permissions"]["contact"] = ["coordinator"]  # can report, can't hand off to qa
        data["roles"]["qa"]["permissions"]["contact"] = []  # can't report to the owner
        findings = check_plan(Plan.from_dict(data), Path("."))
        warning = next(message for level, message in findings if "collaboration auth" in message and level == "warning")
        self.assertIn("git -> qa; qa -> coordinator", warning)

    def test_check_finds_template_dead_edges_shared_writes_and_secret_readers(self):
        data = template_plan()
        self.assertIn("error", [level for level, _ in check_plan(Plan.from_dict(data), Path("."))])
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["roles"]["qa"]["permissions"]["write"] = ["src"]
        data["roles"]["git"]["permissions"]["write"] = ["src/app"]
        # qa's task depends on git's, so git can reach qa, but no git task is sure to read what qa sends
        data["tasks"] = [{"id": "one", "role": "git", "prompt": "x"}, {"id": "two", "role": "qa", "prompt": "y", "depends_on": ["one"]}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env").write_text("")
            findings = check_plan(Plan.from_dict(data), root)
        messages = "\n".join(message for _, message in findings)
        self.assertNotIn("error", [level for level, _ in findings])
        self.assertIn("git -> coordinator, git; qa -> coordinator, git, qa", messages)
        self.assertIn("never runs unless the coordinator adds one: coordinator", messages)
        self.assertIn("two roles can write src/app: git (src/app), qa (src)", messages)
        self.assertIn(".env is readable by coordinator, git, qa", messages)

    def test_instances_task_writes_reviews_gates_and_unassigned_tasks_round_trip_and_are_checked(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["roles"]["analyst"] = {"prompt": "analyse", "instances": 2, "permissions": {"write": ["results"]}}
        data["tasks"] = [
            {"id": "lock", "role": "coordinator", "prompt": "lock"},
            {"id": "draw", "role": "analyst", "prompt": "draw", "depends_on": ["lock"], "write": ["results/draw"], "review": {"by": "qa", "prompt": "fonts"}},
            {"id": "model", "role": "analyst", "prompt": "model", "depends_on": ["lock"]},
            {"id": "check", "prompt": "check", "depends_on": ["draw"], "gate": {"may_rerun_from": ["lock"], "approve": "auto"}},
        ]
        plan = Plan.from_dict(data)
        self.assertEqual(Plan.from_dict(plan.to_dict()).to_dict(), plan.to_dict())
        self.assertEqual((plan.roles["analyst"].instances, plan.tasks[3].role), (2, None))
        with tempfile.TemporaryDirectory() as directory:
            messages = "\n".join(message for _, message in check_plan(plan, Path(directory)))
        self.assertIn("the coordinator picks the role at run time, so permissions and messages aren't checked here for: check", messages)
        self.assertIn("analyst has 2 instances, but these tasks write all of its paths, so they take turns: model", messages)
        for change, problem in (
            (lambda tasks: tasks[1].update(write=["scripts"]), "writes outside its role"),
            (lambda tasks: tasks[1]["review"].update(by="analyst"), "its own role"),
            (lambda tasks: tasks[1]["review"].update(by="nobody"), "unknown role 'nobody'"),
            (lambda tasks: tasks[3]["gate"].update(may_rerun_from=["model"]), "may only rerun tasks it depends on"),
            (lambda tasks: tasks[3]["gate"].update(approve="sometimes"), "gate.approve"),
        ):
            broken = copy.deepcopy(data)
            change(broken["tasks"])
            with self.assertRaisesRegex(PlanError, problem):
                Plan.from_dict(broken)
        broken = copy.deepcopy(data)
        broken["roles"]["analyst"]["instances"] = 0
        with self.assertRaisesRegex(PlanError, "instances"):
            Plan.from_dict(broken)
        del broken["roles"]["coordinator"]
        for role in broken["roles"].values():
            role["permissions"]["contact"] = []
        broken["roles"]["analyst"]["instances"] = 1
        broken["tasks"] = [{"id": "check", "prompt": "check"}]
        with self.assertRaisesRegex(PlanError, "need a coordinator"):
            Plan.from_dict(broken)


if __name__ == "__main__":
    unittest.main()
