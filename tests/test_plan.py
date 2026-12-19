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

    def test_dependency_cycles_are_rejected(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["tasks"] = [
            {"id": "a", "role": "qa", "prompt": "a", "depends_on": ["b"]},
            {"id": "b", "role": "qa", "prompt": "b", "depends_on": ["a"]},
        ]
        with self.assertRaisesRegex(PlanError, "cycle"):
            Plan.from_dict(data)

    def test_check_finds_template_dead_edges_shared_writes_and_secret_readers(self):
        data = template_plan()
        self.assertIn("error", [level for level, _ in check_plan(Plan.from_dict(data), Path("."))])
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["roles"]["qa"]["permissions"]["write"] = ["src"]
        data["roles"]["git"]["permissions"]["write"] = ["src/app"]
        # git runs before qa, so qa's messages to git can never be read
        data["tasks"] = [{"id": "one", "role": "git", "prompt": "x"}, {"id": "two", "role": "qa", "prompt": "y"}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env").write_text("")
            findings = check_plan(Plan.from_dict(data), root)
        messages = "\n".join(message for _, message in findings)
        self.assertNotIn("error", [level for level, _ in findings])
        self.assertIn("qa -> coordinator, git", messages)
        self.assertIn("never runs unless the coordinator adds one: coordinator", messages)
        self.assertIn("two roles can write src/app: git (src/app), qa (src)", messages)
        self.assertIn(".env is readable by coordinator, git, qa", messages)


if __name__ == "__main__":
    unittest.main()
