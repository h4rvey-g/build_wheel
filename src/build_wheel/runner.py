from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .models import Role, Task


MESSAGE_PREFIX = "BUILD_WHEEL_MESSAGE "
MESSAGE_RE = re.compile(r"^BUILD_WHEEL_MESSAGE (\{.*\})$")
TASK_PREFIX = "BUILD_WHEEL_TASK "
TASK_RE = re.compile(r"^BUILD_WHEEL_TASK (\{.*\})$")


@dataclass(frozen=True)
class Message:
    sender: str
    recipient: str
    body: str


@dataclass(frozen=True)
class AgentRequest:
    role_name: str
    task: Task
    prompt: str
    session_id: str
    model: str | None = None
    cli: str = "pi"


@dataclass(frozen=True)
class AgentResult:
    exit_code: int
    output: str
    error: str
    messages: tuple[Message, ...] = ()

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


class AgentRunner(Protocol):
    def run(self, request: AgentRequest, role: Role, project_root: Path, runtime_dir: Path) -> AgentResult:
        ...


def assistant_text(stdout: str) -> str:
    """The agent's own words from a CLI's output, where the BUILD_WHEEL_* marker lines live.

    `pi --mode json` and `codex exec --json` print JSONL events and `claude --output-format json` prints
    one result object, so markers sit inside JSON strings. Prompt echoes and tool output are skipped, so
    the example markers in the prompt or a file's contents can't pose as the agent. Non-JSON lines pass
    through unchanged for plain-text CLIs.
    """
    texts: list[str] = []
    for line in stdout.splitlines():
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            texts.append(line)
            continue
        for record in parsed if isinstance(parsed, list) else [parsed]:  # some claude versions print an array
            if not isinstance(record, dict):
                continue
            message = record.get("message")
            item = record.get("item") or record.get("msg")
            if record.get("type") == "message_end" and isinstance(message, dict) and message.get("role") == "assistant":  # pi
                content = message.get("content")
                blocks = content if isinstance(content, list) else []
                texts.extend(
                    block["text"]
                    for block in blocks
                    if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
                )
            elif record.get("type") == "result" and isinstance(record.get("result"), str):  # claude
                texts.append(record["result"])
            elif isinstance(item, dict) and item.get("type") == "agent_message":  # codex: item.completed, or older msg events
                text = item.get("text") or item.get("message")
                if isinstance(text, str):
                    texts.append(text)
    return "\n".join(texts)


def parse_messages(output: str, sender: str, allowed: tuple[str, ...]) -> tuple[Message, ...]:
    messages: list[Message] = []
    for line in output.splitlines():
        match = MESSAGE_RE.match(line.strip())
        if not match:
            continue
        try:
            value = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        recipient = value.get("to")
        body = value.get("body")
        if isinstance(recipient, str) and recipient in allowed and isinstance(body, str) and body.strip():
            messages.append(Message(sender=sender, recipient=recipient, body=body.strip()))
    return tuple(messages)


def parse_task_requests(output: str, sender: str, allowed_roles: tuple[str, ...], existing_ids: set[str]) -> tuple[Task, ...]:
    if sender != "coordinator":
        return ()
    tasks: list[Task] = []
    seen = set(existing_ids)
    for line in output.splitlines():
        match = TASK_RE.match(line.strip())
        if not match:
            continue
        try:
            task = Task.from_dict(json.loads(match.group(1)))
        except (ValueError, TypeError):
            continue
        # A dependency on a task that doesn't exist could never be met and would block the run.
        if task.id in seen or task.role not in allowed_roles or not set(task.depends_on) <= seen:
            continue
        tasks.append(task)
        seen.add(task.id)
    return tuple(tasks)


def prompt_for(request: AgentRequest, role: Role, inbox: list[Message]) -> str:
    messages = "\n".join(f"- {item.sender}: {item.body}" for item in inbox) or "(empty)"
    task_instruction = ""
    if request.role_name == "coordinator":
        task_instruction = (
            "\nTo add a bounded task, emit one line exactly in this form:\n"
            f"{TASK_PREFIX}{{\"id\":\"task-id\",\"role\":\"role-id\",\"prompt\":\"task\",\"depends_on\":[]}}\n"
            "Only existing roles may be assigned.\n"
        )
    return f"""{role.prompt}

Current task:
{request.task.prompt}

Allowed project reads: {list(role.permissions.read)}
Allowed project writes: {list(role.permissions.write)}
Allowed contacts: {list(role.permissions.contact)}

Private inbox:
{messages}

When you need to contact an allowed role, emit one line exactly in this form:
{MESSAGE_PREFIX}{{"to":"role-id","body":"short message"}}
Do not put secrets, credentials, or full private transcripts in messages.
{task_instruction}"""


def _project_path(project_root: Path, relative: str) -> Path:
    root = project_root.resolve()
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"permission path resolves outside project: {relative}")
    return path


def srt_settings(
    project_root: Path,
    role: Role,
    system_read: tuple[Path, ...] = (),
    system_write: tuple[Path, ...] = (),
) -> dict[str, object]:
    def absolute(relative: str) -> str:
        return str(_project_path(project_root, relative))

    home = Path.home().resolve()
    deny_read = {str(home), str(project_root.resolve())}
    allow_read = {absolute(path) for path in role.permissions.read}
    allow_read.update(str(path.resolve()) for path in system_read)
    allow_write = {absolute(path) for path in role.permissions.write}
    allow_write.update(str(path.resolve()) for path in system_write)
    return {
        "network": {"allowedDomains": [], "deniedDomains": []},
        "filesystem": {
            "denyRead": sorted(deny_read),
            "allowRead": sorted(allow_read),
            "allowWrite": sorted(allow_write),
            "denyWrite": [],
        },
    }


def seatbelt_profile(
    project_root: Path,
    role: Role,
    system_read: tuple[Path, ...] = (),
    system_write: tuple[Path, ...] = (),
    temporary_dir: Path | None = None,
) -> str:
    """Build the unrestricted-network macOS policy.

    shortcut: Anthropic SRT only supports allowlisted network egress; use SRT
    when a plan supplies a restricted network policy.
    """
    def quote(path: Path) -> str:
        return json.dumps(str(path.resolve()))

    root = project_root.resolve()
    read_paths = [_project_path(root, path) for path in role.permissions.read]
    for path in system_read:
        read_paths.extend((path, path.resolve()))
    write_paths = [_project_path(root, path) for path in role.permissions.write]
    for path in system_write:
        write_paths.extend((path, path.resolve()))
    lines = [
        "(version 1)",
        "(allow default)",
        f"(deny file-read* (subpath {quote(Path.home())}))",
        f"(deny file-read* (subpath {quote(root)}))",
        '(deny file-read* (subpath "/private/tmp"))',
        '(allow file-read-metadata (vnode-type DIRECTORY))',
        "(deny file-write*)",
    ]
    for path in read_paths:
        lines.append(f"(allow file-read* (subpath {quote(path)}))")
    for path in write_paths:
        lines.append(f"(allow file-write* (subpath {quote(path)}))")
    if temporary_dir is not None:
        lines.append(f"(allow file-read* file-write* (subpath {quote(temporary_dir)}))")
    for device in ("/dev/null", "/dev/tty", "/dev/zero", "/dev/random", "/dev/urandom"):
        lines.append(f"(allow file-read* file-write* (literal {json.dumps(device)}))")
    lines.append("(allow network*)")
    return "\n".join(lines) + "\n"


def existing_cli_paths(cli: str) -> tuple[Path, ...]:
    home = Path.home()
    candidates = {
        "pi": (home / ".pi" / "agent" / "auth.json", home / ".pi" / "agent" / "models.json", home / ".pi" / "agent" / "settings.json"),
        "codex": (home / ".codex" / "auth.json", home / ".codex" / "config.toml"),
        "claude": (home / ".claude" / ".credentials.json", home / ".claude" / "settings.json"),
    }.get(cli, ())
    return tuple(path for path in candidates if path.exists())


def prepare_pi_agent_dir(agent_dir: Path) -> None:
    agent_dir.mkdir(parents=True, exist_ok=True)
    source_dir = Path.home() / ".pi" / "agent"
    for name in ("auth.json", "models.json", "models-store.json"):
        source = source_dir / name
        target = agent_dir / name
        if source.exists() and not target.exists():
            target.write_bytes(source.read_bytes())
            target.chmod(0o600)
    settings_source = source_dir / "settings.json"
    settings_target = agent_dir / "settings.json"
    if settings_source.exists() and not settings_target.exists():
        try:
            settings = json.loads(settings_source.read_text())
            settings.pop("packages", None)
            settings_target.write_text(json.dumps(settings, indent=2) + "\n")
        except (OSError, json.JSONDecodeError):
            settings_target.write_bytes(settings_source.read_bytes())
        settings_target.chmod(0o600)


def cli_runtime_paths(cli: str) -> tuple[Path, ...]:
    """Return read-only executable dependencies without exposing session storage."""
    if cli != "pi":
        return ()
    home = Path.home()
    launcher = home / ".pi" / "agent" / "bin" / "pi"
    current_file = home / ".pi" / "agent" / "install" / "current-version"
    paths = [launcher, current_file]
    try:
        version = current_file.read_text().strip()
    except OSError:
        return tuple(path for path in paths if path.exists())
    release = home / ".pi" / "agent" / "install" / "releases" / version
    node = home / ".local" / "share" / "pi-node" / "current"
    paths.extend((release, node))
    return tuple(path for path in paths if path.exists())


class SubprocessRunner:
    """Run an installed coding CLI through Anthropic Sandbox Runtime."""

    def __init__(self, cli: str, run_id: str, sandbox: str = "auto", network_mode: str = "unrestricted"):
        self.cli = cli
        self.run_id = run_id
        self.sandbox = sandbox
        self.network_mode = network_mode

    def _command(self, request: AgentRequest, session_dir: Path, agent_dir: Path) -> list[str]:
        prompt = request.prompt
        if request.cli == "pi":
            command = [
                "pi",
                "--print",
                "--mode",
                "json",
                "--agent-dir",
                str(agent_dir),
                "--no-extensions",
                "--no-mcp",
                "--session-id",
                request.session_id,
                "--session-dir",
                str(session_dir),
                prompt,
            ]
        elif request.cli == "codex":
            command = ["codex", "exec", "--json", prompt]
        elif request.cli == "claude":
            command = ["claude", "--print", "--output-format", "json", prompt]
        else:
            command = [request.cli, prompt]
        if request.model and request.cli in {"codex", "claude"}:
            command.insert(-1, "--model")
            command.insert(-1, request.model)
        return command

    def run(self, request: AgentRequest, role: Role, project_root: Path, runtime_dir: Path) -> AgentResult:
        backend = self.sandbox
        if backend == "auto":
            if sys.platform == "darwin":
                backend = "seatbelt" if self.network_mode == "unrestricted" else "srt"
            else:
                backend = "srt" if self.network_mode == "restricted" else "native-linux"
        if backend not in ("seatbelt", "srt"):
            return AgentResult(127, "", f"unsupported sandbox backend: {backend}")
        binary_name = "sandbox-exec" if backend == "seatbelt" else "srt"
        sandbox_binary = shutil.which(binary_name)
        if sandbox_binary is None:
            return AgentResult(127, "", f"required sandbox executable not found: {binary_name}")
        settings_path = runtime_dir / "sandbox" / f"{request.role_name}-{request.task.id}.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        session_dir = Path.home() / ".build_wheel" / "sessions" / self.run_id / request.role_name
        agent_dir = session_dir / "agent"
        temporary_dir = session_dir / "tmp"
        session_dir.mkdir(parents=True, exist_ok=True)
        agent_dir.mkdir(parents=True, exist_ok=True)
        temporary_dir.mkdir(parents=True, exist_ok=True)
        if request.cli == "pi":
            prepare_pi_agent_dir(agent_dir)
        if request.cli == "codex":
            auth = Path.home() / ".codex" / "auth.json"
            link = session_dir / "auth.json"
            if auth.exists() and not link.exists():
                link.symlink_to(auth)
        config_paths = () if request.cli == "pi" else existing_cli_paths(request.cli)
        system_read = (session_dir, temporary_dir, *config_paths, *cli_runtime_paths(request.cli))
        system_write = (session_dir, temporary_dir)
        agent_command = self._command(request, session_dir, agent_dir)
        if backend == "seatbelt":
            profile = seatbelt_profile(project_root, role, system_read, system_write, temporary_dir)
            command = [sandbox_binary, "-p", profile, *agent_command]
        else:
            settings_path.write_text(json.dumps(srt_settings(project_root, role, system_read, system_write), indent=2) + "\n")
            command = [sandbox_binary, "--settings", str(settings_path), *agent_command]
        environment = os.environ.copy()
        environment.update({"BUILD_WHEEL_ROLE": request.role_name, "BUILD_WHEEL_RUN_ID": self.run_id, "TMPDIR": str(temporary_dir)})
        if request.cli == "codex":
            environment["CODEX_HOME"] = str(session_dir)
        elif request.cli == "claude":
            environment["CLAUDE_CONFIG_DIR"] = str(session_dir)
        try:
            process = subprocess.run(command, cwd=project_root, env=environment, capture_output=True, text=True)
        except OSError as exc:
            return AgentResult(127, "", str(exc))
        output = assistant_text(process.stdout or "")
        messages = parse_messages(output, request.role_name, role.permissions.contact)
        return AgentResult(process.returncode, output, (process.stderr or "").strip()[-500:], messages)


class FakeRunner:
    """Small test adapter and local smoke-test runner."""

    def __init__(self, results: list[AgentResult] | None = None):
        self.results = list(results or [AgentResult(0, "", "")])
        self.requests: list[AgentRequest] = []

    def run(self, request: AgentRequest, role: Role, project_root: Path, runtime_dir: Path) -> AgentResult:
        self.requests.append(request)
        result = self.results.pop(0) if self.results else AgentResult(0, "", "")
        if result.output and not result.messages:
            result = AgentResult(
                result.exit_code,
                result.output,
                result.error,
                parse_messages(result.output, request.role_name, role.permissions.contact),
            )
        return result
