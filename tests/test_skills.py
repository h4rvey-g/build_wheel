import tempfile
import unittest
from pathlib import Path

from build_wheel.skills import LANGGRAPH_SKILLS, install_skills, skill_sources


class SkillInstallTests(unittest.TestCase):
    def test_installs_build_wheel_and_only_langgraph_skills(self):
        with tempfile.TemporaryDirectory() as directory:
            calls = []

            def fetch(url):
                calls.append(url)
                return f"# {url}\n"

            written = install_skills(Path(directory), fetch=fetch)
            names = sorted(path.parent.name for path in written)
            self.assertEqual(names, sorted(("build-wheel", *LANGGRAPH_SKILLS)))
            self.assertEqual(len(calls), len(LANGGRAPH_SKILLS) + 1)
            self.assertTrue((Path(directory) / "build-wheel" / "SKILL.md").exists())
            self.assertNotIn("langchain-fundamentals", names)

    def test_existing_skills_require_force(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "build-wheel" / "SKILL.md"
            target.parent.mkdir(parents=True)
            target.write_text("old")
            with self.assertRaises(FileExistsError):
                install_skills(Path(directory), fetch=lambda _: "new")
            install_skills(Path(directory), force=True, fetch=lambda _: "new")
            self.assertEqual(target.read_text(), "new")


if __name__ == "__main__":
    unittest.main()
