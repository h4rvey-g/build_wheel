import tempfile
import unittest
from pathlib import Path

from build_wheel.cli import main


class CliTests(unittest.TestCase):
    def test_init_creates_combined_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(main(["init", str(root)]), 0)
            self.assertTrue((root / ".build_wheel" / "plan.json").exists())
            self.assertEqual(main(["prepare", str(root)]), 0)
            self.assertEqual(main(["status", str(root)]), 0)


if __name__ == "__main__":
    unittest.main()
