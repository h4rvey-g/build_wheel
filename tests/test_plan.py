import tempfile
import unittest
from pathlib import Path

from build_wheel.models import Plan, PlanError
from build_wheel.plan import load_plan, save_plan, template_plan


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


if __name__ == "__main__":
    unittest.main()
