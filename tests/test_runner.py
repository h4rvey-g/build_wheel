import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from build_wheel.models import Permissions, Role, Task
from build_wheel.runner import (
    AgentRequest,
    SubprocessRunner,
    assistant_text,
    parse_messages,
    prepare_pi_agent_dir,
    seatbelt_profile,
    srt_settings,
)


class RunnerTests(unittest.TestCase):
    def test_pi_agent_state_is_copied_without_user_packages(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "home"
            source = home / ".pi" / "agent"
            target = home / ".build_wheel" / "role" / "agent"
            source.mkdir(parents=True)
            (source / "auth.json").write_text("{}")
            (source / "models.json").write_text('{"providers": {}}')
            (source / "models-store.json").write_text('{"openai": {}}')
            (source / "settings.json").write_text('{"packages": {"private": {}}, "defaultProvider": "openai"}')
            with patch("build_wheel.runner.Path.home", return_value=home):
                prepare_pi_agent_dir(target)
            self.assertEqual((target / "auth.json").read_text(), "{}")
            self.assertNotIn("packages", (target / "settings.json").read_text())
            self.assertFalse((target / "auth.json").is_symlink())

    def test_srt_policy_denies_home_and_allows_role_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            role = Role("work", Permissions.from_dict({"read": ["contracts"], "write": ["src"], "contact": []}))
            policy = srt_settings(root, role, system_read=(Path.home() / ".build_wheel" / "session",))
            self.assertIn(str(Path.home().resolve()), policy["filesystem"]["denyRead"])
            self.assertIn(str((root / "contracts").resolve()), policy["filesystem"]["allowRead"])
            self.assertIn(str((root / "src").resolve()), policy["filesystem"]["allowWrite"])

    def test_unrestricted_mac_profile_allows_network_and_denies_home(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            role = Role("test", Permissions.from_dict({"read": ["contracts"], "write": ["src"], "contact": []}))
            profile = seatbelt_profile(root, role)
            self.assertIn("(allow network*)", profile)
            self.assertIn(f'(deny file-read* (subpath "{Path.home()}"))', profile)
            self.assertIn("(deny file-write*)", profile)

    @unittest.skipUnless(shutil.which("sandbox-exec"), "macOS Seatbelt is not available")
    def test_subprocess_runner_uses_seatbelt_and_routes_messages(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "fake-agent"
            script.write_text('#!/bin/sh\nprintf \'BUILD_WHEEL_MESSAGE {"to":"coordinator","body":"ready"}\\n\'\n')
            script.chmod(0o755)
            role = Role("worker", Permissions.from_dict({"read": ["."], "write": ["."], "contact": ["coordinator"]}))
            task = Task("task", "worker", "work")
            request = AgentRequest("worker", task, "work", "run-worker", cli=str(script))
            result = SubprocessRunner(str(script), "run", sandbox="seatbelt").run(request, role, root, root / ".build_wheel")
            self.assertTrue(result.ok, result.error)
            self.assertEqual([(item.recipient, item.body) for item in result.messages], [("coordinator", "ready")])

    def test_messages_reject_unlisted_recipients(self):
        output = '\n'.join(
            [
                'BUILD_WHEEL_MESSAGE {"to":"backend","body":"allowed"}',
                'BUILD_WHEEL_MESSAGE {"to":"secret","body":"blocked"}',
            ]
        )
        messages = parse_messages(output, "frontend", ("backend",))
        self.assertEqual([(item.recipient, item.body) for item in messages], [("backend", "allowed")])

    def test_markers_are_read_from_the_agent_text_in_cli_json_output(self):
        marker = 'BUILD_WHEEL_MESSAGE {"to":"backend","body":"%s"}'
        pi = [
            {"type": "session", "version": 3},
            {"type": "message_end", "message": {"role": "user", "content": marker % "prompt example"}},
            {"type": "message_end", "message": {"role": "toolResult", "content": [{"type": "text", "text": marker % "file contents"}]}},
            {"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "Done.\n" + marker % "from pi"}]}},
        ]
        claude = [{"type": "result", "result": marker % "from claude"}, [{"type": "system"}, {"type": "result", "result": marker % "array"}]]
        codex = [
            {"type": "item.completed", "item": {"type": "agent_message", "text": marker % "from codex"}},
            {"id": "0", "msg": {"type": "agent_message", "message": marker % "from old codex"}},
        ]
        for records, expected in ((pi, ["from pi"]), (claude, ["from claude", "array"]), (codex, ["from codex", "from old codex"])):
            stdout = "\n".join(json.dumps(record) for record in records)
            messages = parse_messages(assistant_text(stdout), "frontend", ("backend",))
            self.assertEqual([item.body for item in messages], expected)
        self.assertEqual(assistant_text(marker % "plain"), marker % "plain")

    def test_unsupported_sandbox_backend_is_reported_as_such(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            role = Role("work", Permissions.from_dict({}))
            request = AgentRequest("worker", Task("task", "worker", "work"), "work", "run-worker")
            with patch("build_wheel.runner.shutil.which", return_value=None):
                result = SubprocessRunner("pi", "run", sandbox="native-linux").run(request, role, root, root / ".build_wheel")
            self.assertEqual(result.error, "unsupported sandbox backend: native-linux")


if __name__ == "__main__":
    unittest.main()
