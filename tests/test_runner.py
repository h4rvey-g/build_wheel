import json
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from build_wheel.models import Permissions, Role, Task
from build_wheel.runner import (
    CONTINUES,
    AgentRequest,
    Message,
    SubprocessRunner,
    agent_steps,
    assistant_messages,
    final_error,
    parse_blocked,
    parse_messages,
    parse_task_requests,
    pi_models,
    prompt_for,
    run_until_idle,
    seatbelt_profile,
    srt_settings,
    system_prompt,
    user_messages,
)


class RunnerTests(unittest.TestCase):
    def test_srt_policy_denies_the_project_and_allows_role_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            role = Role("work", Permissions.from_dict({"read": ["contracts"], "write": ["src"], "contact": []}))
            policy = srt_settings(root, role, system_write=(Path.home() / ".pi",))
            self.assertEqual(policy["filesystem"]["denyRead"], [str(root.resolve())])
            self.assertIn(str((root / "contracts").resolve()), policy["filesystem"]["allowRead"])
            self.assertIn(str((root / "src").resolve()), policy["filesystem"]["allowWrite"])
            self.assertIn(str((Path.home() / ".pi").resolve()), policy["filesystem"]["allowWrite"])

    def test_unrestricted_mac_profile_allows_network_and_denies_only_the_project(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            role = Role("test", Permissions.from_dict({"read": ["contracts"], "write": ["src"], "contact": []}))
            profile = seatbelt_profile(root, role)
            self.assertIn("(allow network*)", profile)
            self.assertIn(f'(deny file-read* file-write* (subpath "{root.resolve()}"))', profile)
            self.assertNotIn(str(Path.home()), profile.replace(str(root.resolve()), ""))

    @unittest.skipUnless(shutil.which("sandbox-exec"), "macOS Seatbelt is not available")
    def test_seatbelt_confines_the_project_to_role_paths_and_leaves_the_rest_open(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            root = base / "project"
            (root / "src").mkdir(parents=True)
            (root / "private").mkdir()
            (root / "secret.txt").write_text("hidden")
            outside = base / "outside.txt"
            outside.write_text("shared")
            profile = seatbelt_profile(root, Role("work", Permissions.from_dict({"write": ["src"]})))

            def sandboxed(script: str) -> int:
                return subprocess.run(["sandbox-exec", "-p", profile, "sh", "-c", script], cwd=base, capture_output=True).returncode

            self.assertEqual(sandboxed(f"cat '{outside}' && echo x >> '{outside}'"), 0)
            self.assertEqual(sandboxed(f"echo x > '{root}/src/a' && cat '{root}/src/a'"), 0)
            self.assertNotEqual(sandboxed(f"cat '{root}/secret.txt'"), 0)
            self.assertNotEqual(sandboxed(f"echo x > '{root}/new.txt'"), 0)
            # a process started in the project can open "." (the JVM needs it) and see the root's names, no deeper
            self.assertEqual(sandboxed(f"cd '{root}' && ls . | grep -qx secret.txt"), 0)
            self.assertNotEqual(sandboxed(f"ls '{root}/private'"), 0)

    @unittest.skipUnless(shutil.which("sandbox-exec"), "macOS Seatbelt is not available")
    def test_subprocess_runner_uses_seatbelt_and_routes_messages(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "fake-agent"
            tool = json.dumps({"type": "tool_execution_start", "toolName": "bash", "args": {"command": "make test"}})
            script.write_text(f"#!/bin/sh\necho '{tool}'\n" + 'printf \'BUILD_WHEEL_MESSAGE {"to":"coordinator","body":"ready"}\\n\'\n')
            script.chmod(0o755)
            role = Role("worker", Permissions.from_dict({"read": ["."], "write": ["."], "contact": ["coordinator"]}))
            task = Task("task", "worker", "work")
            request = AgentRequest("worker", task, "work", "run-worker", cli=str(script))
            result = SubprocessRunner(str(script), "run", sandbox="seatbelt").run(request, role, root, root / ".build_wheel")
            self.assertTrue(result.ok, result.error)
            messages, _ = parse_messages(result.output, "worker", role.permissions.contact)
            self.assertEqual([(item.recipient, item.body) for item in messages], [("coordinator", "ready")])
            step = json.loads((root / ".build_wheel" / "activity.jsonl").read_text())
            self.assertEqual((step["event"], step["role"], step["task"], step["detail"]), ("agent_tool", "worker", "task", "bash make test"))

    def test_each_cli_gets_the_model_and_thinking_level_in_its_own_flags(self):
        task = Task("t", "work", "do")
        expected = {
            "pi": ["--model", "m", "--thinking", "high", "do"],
            "claude": ["--model", "m", "--effort", "high", "do"],
            "codex": ["--model", "m", "-c", "model_reasoning_effort=high", "do"],
        }
        for cli, tail in expected.items():
            command = SubprocessRunner(cli, "run")._command(AgentRequest("work", task, "do", "s", model="m", cli=cli, thinking="high"), Path("/s"))
            self.assertEqual(command[-5:], tail)
        command = SubprocessRunner("pi", "run")._command(AgentRequest("work", task, "do", "s", cli="pi"), Path("/s"))
        self.assertNotIn("--model", command)
        self.assertNotIn("--thinking", command)
        self.assertEqual(SubprocessRunner("aider", "run")._command(AgentRequest("work", task, "do", "s", model="m", cli="aider"), Path("/s")), ["aider", "do"])
        # a person talking with the agent: pi's own screen on the same session, with the same model, and no prompt
        interactive = SubprocessRunner("pi", "run")._command(AgentRequest("work", task, "do", "s", model="m", cli="pi", thinking="high"), Path("/s"), True)
        self.assertEqual(interactive, ["pi", "--session-id", "s", "--session-dir", "/s", "--model", "m", "--thinking", "high"])

    def test_user_messages_are_the_user_texts_of_that_session(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            user = {"type": "message", "message": {"role": "user", "content": "task"}}
            parts = {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "approve OCR"}, {"type": "image"}]}}
            lines = [{"type": "session"}, user, {"type": "message", "message": {"role": "assistant", "content": "ok"}}, parts]
            (root / "t_run-lab.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines) + '{"half')
            (root / "t_run-lab-decide.jsonl").write_text(json.dumps(user) + "\n")
            self.assertEqual(user_messages(root, "run-lab"), ["task", "approve OCR"])
            self.assertEqual(user_messages(root / "missing", "run-lab"), [])

    def test_each_cli_gets_the_system_text_in_its_own_system_prompt(self):
        system = 'rules with "quotes"\nand a second line ✓'

        def command(cli):
            return SubprocessRunner(cli, "run")._command(AgentRequest("work", Task("t", "work", "do"), "do", "s", cli=cli, system=system), Path("/s"))

        for cli in ("pi", "claude"):
            self.assertEqual(command(cli)[-3:], ["--append-system-prompt", system, "do"])
        flag, value, prompt = command("codex")[-3:]
        self.assertEqual((flag, prompt), ("-c", "do"))
        self.assertEqual(tomllib.loads(value), {"developer_instructions": system})  # codex parses -c values as TOML
        self.assertEqual(command("aider"), ["aider", f"{system}\n\ndo"])

    def test_agent_steps_show_tool_calls_words_and_errors_from_each_cli(self):
        lines = [
            {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "Hel"}},
            {"type": "message_end", "message": {"role": "user", "content": "the prompt"}},
            {"type": "tool_execution_start", "toolName": "edit", "args": {"path": "a.py", "edits": []}},
            {"type": "tool_execution_end", "toolName": "bash", "isError": True, "result": {"content": [{"type": "text", "text": "exit\n 1"}]}},
            {"type": "message_end", "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "hm"}, {"type": "text", "text": "x" * 300}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "ls", "description": "list"}}]}},
            {"type": "user", "message": {"content": [{"type": "text", "text": "prompt"}, {"type": "tool_result", "is_error": True, "content": "denied"}]}},
            {"type": "item.started", "item": {"type": "command_execution", "command": "bash -lc ls", "status": "in_progress"}},
            {"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "a.py", "kind": "update"}]}},
            {"type": "item.completed", "item": {"type": "command_execution", "command": "make", "status": "failed"}},
        ]
        steps = [step for line in lines for step in agent_steps(json.dumps(line))] + agent_steps("plain text")
        self.assertEqual(
            steps,
            [
                ("agent_tool", "edit a.py"),
                ("agent_error", "bash failed: exit 1"),
                ("agent_text", "x" * 199 + "…"),
                ("agent_tool", "Bash ls"),
                ("agent_error", "tool failed: denied"),
                ("agent_tool", "command_execution bash -lc ls"),
                ("agent_tool", "file_change a.py"),
                ("agent_error", "command_execution failed: make"),
            ],
        )

    def test_messages_reject_unlisted_recipients(self):
        output = '\n'.join(
            [
                'BUILD_WHEEL_MESSAGE {"to":"backend","body":"allowed"}',
                'BUILD_WHEEL_MESSAGE {"to":"secret","body":"blocked"}',
            ]
        )
        messages, rejected = parse_messages(output, "frontend", ("backend",))
        self.assertEqual([(item.recipient, item.body) for item in messages], [("backend", "allowed")])
        self.assertEqual(len(rejected), 1)
        self.assertIn("'secret' is not an allowed contact", rejected[0])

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
            messages, _ = parse_messages("\n".join(assistant_messages(stdout)), "frontend", ("backend",))
            self.assertEqual([item.body for item in messages], expected)
        self.assertEqual(assistant_messages(f"{marker % 'plain'}\nsecond line"), [f"{marker % 'plain'}\nsecond line"])

    def test_task_lines_from_other_roles_or_with_unknown_dependencies_are_rejected_with_a_reason(self):
        line = 'BUILD_WHEEL_TASK {"id":"t","role":"qa","prompt":"p","depends_on":["missing"]}'
        self.assertEqual(parse_task_requests(line, "coordinator", ("qa",), set())[0], ())
        self.assertIn("depends on unknown tasks ['missing']", parse_task_requests(line, "coordinator", ("qa",), set())[1][0])
        self.assertIn("only the coordinator", parse_task_requests(line, "qa", ("qa",), set())[1][0])

    def test_messages_keep_their_metadata(self):
        output = 'BUILD_WHEEL_MESSAGE {"to":"backend","body":"review this","type":"review","in_reply_to":"m1","artifact_refs":["api.json"]}'
        messages, rejected = parse_messages(output, "frontend", ("backend",))
        self.assertEqual(messages, (Message("frontend", "backend", "review this", "review", "m1", ("api.json",)),))
        self.assertEqual(rejected, ())

    def test_dynamic_task_batch_allows_forward_dependencies_but_rejects_cycles(self):
        output = "\n".join(
            [
                'BUILD_WHEEL_TASK {"id":"second","role":"qa","prompt":"second","depends_on":["first"]}',
                'BUILD_WHEEL_TASK {"id":"first","role":"qa","prompt":"first"}',
            ]
        )
        tasks, rejected = parse_task_requests(output, "coordinator", ("qa",), set())
        self.assertEqual([task.id for task in tasks], ["second", "first"])
        self.assertEqual(rejected, ())
        cycle = "\n".join(
            [
                'BUILD_WHEEL_TASK {"id":"a","role":"qa","prompt":"a","depends_on":["b"]}',
                'BUILD_WHEEL_TASK {"id":"b","role":"qa","prompt":"b","depends_on":["a"]}',
            ]
        )
        tasks, rejected = parse_task_requests(cycle, "coordinator", ("qa",), set())
        self.assertEqual(tasks, ())
        self.assertIn("form a cycle", rejected[0])

    def test_blocked_reason_comes_from_json_or_the_raw_line(self):
        self.assertEqual(parse_blocked('x\nBUILD_WHEEL_BLOCKED {"reason":"log in to CHARLS"}'), "log in to CHARLS")
        self.assertEqual(parse_blocked("BUILD_WHEEL_BLOCKED need the API key"), "need the API key")
        self.assertIsNone(parse_blocked("all done"))
        self.assertEqual(parse_blocked('`BUILD_WHEEL_BLOCKED {"reason":"needs a code"}`'), "needs a code")

    def test_custom_coordinator_prompts_keep_the_last_resort_rule(self):
        role = Role("Coordinate an existing plan.", Permissions.from_dict({"read": [".build_wheel"]}))
        request = AgentRequest("coordinator", Task("t", "coordinator", "decide"), "decide", "s")
        system = system_prompt("coordinator", role)
        self.assertIn("Contact the user only as a last resort", system)
        self.assertIn("low-probability solution", system)
        self.assertIn("Never bypass required approvals", system)
        self.assertIn("BUILD_WHEEL_BLOCKED", prompt_for(request, role, [], []))  # the handoff names this task's manual folder
        self.assertNotIn("BUILD_WHEEL_BLOCKED", prompt_for(request, role, [], [], control=True))

    def test_earlier_inbox_messages_are_repeated_since_each_task_starts_a_fresh_session(self):
        role = Role("work", Permissions.from_dict({}))
        new, earlier = [Message("qa", "work", "fresh news")], [Message("qa", "work", "old news")]
        for cli in ("pi", "codex"):
            prompt = prompt_for(AgentRequest("work", Task("t", "work", "do"), "do", "s", cli=cli), role, new, earlier)
            self.assertIn("fresh news", prompt)
            self.assertIn("Earlier messages, already read in previous tasks:\n- qa [message]: old news", prompt)

    def test_a_pi_run_that_ends_on_a_failed_request_is_continued_in_its_session_and_else_fails(self):
        def pi_output(text: str, stop: str = "stop", error: str | None = None) -> str:
            message = {"role": "assistant", "content": [{"type": "text", "text": text}], "stopReason": stop}
            return json.dumps({"type": "message_end", "message": {**message, **({"errorMessage": error} if error else {})}}) + "\n"

        failed = pi_output("working", "error", "Request timed out.")
        self.assertEqual(final_error(failed), "Request timed out.")
        self.assertEqual(final_error(pi_output("x", "aborted")), "request aborted")
        self.assertIsNone(final_error(failed + pi_output("done")))  # pi's own retry got through
        self.assertIsNone(final_error('[{"type": "result"}]\nplain text'))
        role = Role("work", Permissions.from_dict({}))
        request = AgentRequest("worker", Task("task", "worker", "work"), "work", "run-worker-task")
        prompts = []

        def sandboxed(_, request, *args, **kwargs):
            prompts.append(request.prompt)
            return ["pi"], {}

        for outputs, expected in (
            ([failed, pi_output('done\nBUILD_WHEEL_MESSAGE {"to":"qa","body":"ok"}')], (0, "working\ndone")),
            ([failed] * (CONTINUES + 1), (1, "working\nworking\nworking")),
        ):
            prompts.clear()
            with tempfile.TemporaryDirectory() as directory, patch.object(SubprocessRunner, "sandboxed", sandboxed), patch(
                "build_wheel.runner.run_until_idle", side_effect=[(0, output, "") for output in outputs]
            ):
                root = Path(directory)
                result = SubprocessRunner("pi", "run").run(request, role, root, root / ".build_wheel")
            self.assertEqual((result.exit_code, result.output.split("\nBUILD_WHEEL")[0]), expected)
            self.assertEqual(result.report.split("\n")[0], expected[1].split("\n")[-1])  # its last message
            self.assertEqual(prompts[0], "work")
            self.assertTrue(all("Request timed out." in prompt and "Continue the current task" in prompt for prompt in prompts[1:]))
        self.assertIn("its last model request failed: Request timed out.", result.error)

    def test_idle_watchdog_stops_a_silent_agent_but_not_one_that_keeps_printing(self):
        with tempfile.TemporaryDirectory() as directory:
            chatty = ["sh", "-c", "for i in 1 2 3 4; do echo $i; sleep 0.3; done"]
            self.assertEqual(run_until_idle(chatty, Path(directory), {}, idle_timeout=1.0), (0, "1\n2\n3\n4\n", ""))
            silent = ["sh", "-c", "echo started; sleep 30"]
            self.assertEqual(run_until_idle(silent, Path(directory), {}, idle_timeout=0.5), (None, "started\n", ""))

    def test_pi_models_lists_provider_ids_from_pi_and_nothing_when_pi_fails(self):
        listing = (
            "provider      model                       context  max-out  thinking  images\n"
            "anthropic     claude-opus-5-5             1M       128K     yes       yes\n"
            "china_models  deepseek/deepseek-v4-flash  1M       65.5K    no        no\n"
        )
        with patch("build_wheel.runner.subprocess.run", return_value=subprocess.CompletedProcess([], 0, listing, "")):
            self.assertEqual(
                pi_models(),
                [("anthropic/claude-opus-5-5", "1M context · thinking"), ("china_models/deepseek/deepseek-v4-flash", "1M context")],
            )
        with patch("build_wheel.runner.subprocess.run", side_effect=FileNotFoundError("pi")):
            self.assertEqual(pi_models(), [])

    def test_scratch_of_a_finished_run_goes_and_its_transcripts_stay(self):
        with tempfile.TemporaryDirectory() as directory, patch("build_wheel.runner.Path.home", return_value=Path(directory)):
            runner = SubprocessRunner("pi", "run1")
            role_dir = runner.session_dir(AgentRequest("qa", Task("t", "qa", "x"), "x", "s"))
            (role_dir / "tmp").mkdir(parents=True)
            (role_dir / "tmp" / "auth.json").write_text("{}")
            (role_dir / "s.jsonl").write_text("{}")
            runner.clean_scratch()
            self.assertEqual([path.name for path in role_dir.iterdir()], ["s.jsonl"])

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
