from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .models import Role, Task


MESSAGE_PREFIX = "BUILD_WHEEL_MESSAGE "
TASK_PREFIX = "BUILD_WHEEL_TASK "
BLOCKED_PREFIX = "BUILD_WHEEL_BLOCKED "
RECOVERY_PREFIX = "BUILD_WHEEL_RECOVERY "
# Sized for the longest legitimate silent step (a full test suite, a long answer), not for noticing a hang fast:
# killing a healthy agent throws its work away, while a late kill only costs waiting.
IDLE_TIMEOUT = 2 * 60 * 60
# These CLIs get a per-role --session-id, so earlier task prompts, inbox included, are still in their context.
# shortcut: assumes the pi session survives between tasks; check for its file if sessions ever get pruned.
RESUMING_CLIS = ("pi",)


@dataclass(frozen=True)
class Message:
    sender: str
    recipient: str
    body: str
    message_type: str = "message"
    collaboration_id: str | None = None
    in_reply_to: str | None = None
    artifact_refs: tuple[str, ...] = ()
    message_id: str | None = None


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


def marker_values(output: str, prefix: str) -> Iterator[tuple[str, Any]]:
    """(line, its JSON payload or None when that isn't JSON) for each line that starts with `prefix`."""
    for line in output.splitlines():
        line = line.strip()
        if line.startswith(prefix):
            try:
                yield line, json.loads(line.removeprefix(prefix))
            except json.JSONDecodeError:
                yield line, None


def parse_messages(
    output: str,
    sender: str,
    allowed: tuple[str, ...],
    collaboration_id: str | None = None,
) -> tuple[tuple[Message, ...], tuple[str, ...]]:
    """Messages to allowed contacts, and why each other message line was dropped."""
    messages: list[Message] = []
    rejected: list[str] = []
    for line, value in marker_values(output, MESSAGE_PREFIX):
        if not isinstance(value, dict):
            rejected.append(f"not a JSON object: {line}")
            continue
        if value.get("to") not in allowed:
            rejected.append(f"{value.get('to')!r} is not an allowed contact {list(allowed)}: {line}")
            continue
        if not isinstance(value.get("body"), str) or not value["body"].strip():
            rejected.append(f"empty body: {line}")
            continue
        message_type = value.get("type", "message")
        message_collaboration = value.get("collaboration_id")
        in_reply_to = value.get("in_reply_to")
        artifact_refs = value.get("artifact_refs", [])
        if not isinstance(message_type, str) or not message_type.strip():
            rejected.append(f"message type must be a non-empty string: {line}")
        elif message_collaboration is not None and not isinstance(message_collaboration, str):
            rejected.append(f"collaboration_id must be a string or null: {line}")
        elif collaboration_id and message_collaboration not in (None, collaboration_id):
            rejected.append(f"message collaboration {message_collaboration!r} does not match {collaboration_id!r}: {line}")
        elif in_reply_to is not None and not isinstance(in_reply_to, str):
            rejected.append(f"in_reply_to must be a string or null: {line}")
        elif not isinstance(artifact_refs, list) or not all(isinstance(item, str) and item.strip() for item in artifact_refs):
            rejected.append(f"artifact_refs must be a list of non-empty strings: {line}")
        else:
            messages.append(
                Message(
                    sender=sender,
                    recipient=value["to"],
                    body=value["body"].strip(),
                    message_type=message_type,
                    collaboration_id=message_collaboration,
                    in_reply_to=in_reply_to,
                    artifact_refs=tuple(artifact_refs),
                )
            )
    return tuple(messages), tuple(rejected)


def parse_task_requests(
    output: str,
    sender: str,
    allowed_roles: tuple[str, ...],
    existing_ids: set[str],
    allowed_collaborations: tuple[str, ...] | None = None,
) -> tuple[tuple[Task, ...], tuple[str, ...]]:
    """Tasks the coordinator added, validating dependencies after collecting the whole batch."""
    candidates: list[tuple[str, Task]] = []
    rejected: list[str] = []
    seen = set(existing_ids)
    for line, value in marker_values(output, TASK_PREFIX):
        if sender != "coordinator":
            rejected.append(f"only the coordinator can add tasks: {line}")
            continue
        try:
            task = Task.from_dict(value)
        except (ValueError, TypeError) as exc:
            rejected.append(f"{exc}: {line}")
            continue
        if task.id in seen:
            rejected.append(f"task id {task.id!r} already exists: {line}")
        elif task.role not in allowed_roles:
            rejected.append(f"unknown role {task.role!r}: {line}")
        elif (
            allowed_collaborations is not None
            and task.collaboration_id is not None
            and task.collaboration_id not in allowed_collaborations
        ):
            rejected.append(f"unknown collaboration {task.collaboration_id!r}: {line}")
        else:
            candidates.append((line, task))
            seen.add(task.id)

    candidate_ids = {task.id for _, task in candidates}
    valid: dict[str, Task] = {}
    for line, task in candidates:
        unknown = set(task.depends_on) - (set(existing_ids) | candidate_ids)
        if unknown:
            rejected.append(f"depends on unknown tasks {sorted(unknown)}: {line}")
        elif task.id in task.depends_on:
            rejected.append(f"task {task.id!r} depends on itself: {line}")
        else:
            valid[task.id] = task

    # A task depending on a rejected task is rejected too; otherwise it would enter the run permanently blocked.
    changed = True
    while changed:
        changed = False
        for line, task in candidates:
            if task.id not in valid:
                continue
            missing = set(task.depends_on) - (set(existing_ids) | set(valid))
            if missing:
                rejected.append(f"depends on rejected tasks {sorted(missing)}: {line}")
                del valid[task.id]
                changed = True

    tasks = [task for _, task in candidates if task.id in valid]

    # A batch may refer to another task declared later in the same output, but it may not contain a cycle.
    task_map = {task.id: task for task in tasks}
    remaining = {task.id: set(task.depends_on) & set(task_map) for task in tasks}
    while remaining:
        ready = {task_id for task_id, dependencies in remaining.items() if not dependencies}
        if not ready:
            break
        for task_id in ready:
            del remaining[task_id]
        for dependencies in remaining.values():
            dependencies.difference_update(ready)
    if remaining:
        for task in tasks:
            if task.id in remaining:
                rejected.append(f"dynamic task dependencies form a cycle at {task.id!r}")
        tasks = [task for task in tasks if task.id not in remaining]
    return tuple(tasks), tuple(rejected)


def parse_blocked(output: str) -> str | None:
    """The reason on the first BUILD_WHEEL_BLOCKED line. A malformed one still blocks, with its raw text as the reason."""
    for line, value in marker_values(output, BLOCKED_PREFIX):
        reason = value.get("reason") if isinstance(value, dict) else None
        return reason.strip() if isinstance(reason, str) and reason.strip() else line.removeprefix(BLOCKED_PREFIX)
    return None


def prompt_for(request: AgentRequest, role: Role, new: list[Message], earlier: list[Message]) -> str:
    """`new` are inbox messages no finished task of this role has read; `earlier` only reach CLIs that start fresh."""
    def listing(items: list[Message]) -> str:
        lines = []
        for item in items:
            metadata = f" [{item.message_type}]"
            if item.message_id:
                metadata += f" id={item.message_id}"
            if item.in_reply_to:
                metadata += f" reply-to={item.in_reply_to}"
            if item.artifact_refs:
                metadata += f" artifacts={', '.join(item.artifact_refs)}"
            lines.append(f"- {item.sender}{metadata}: {item.body}")
        return "\n".join(lines)

    messages = listing(new) or "(none)"
    if earlier and request.cli not in RESUMING_CLIS:
        messages += f"\n\nEarlier messages, already read in previous tasks:\n{listing(earlier)}"
    task_instruction = ""
    if request.role_name == "coordinator":
        task_instruction = (
            "\nTo add a bounded task, emit one line exactly in this form:\n"
            f"{TASK_PREFIX}{{\"id\":\"task-id\",\"role\":\"role-id\",\"prompt\":\"task\",\"depends_on\":[],\"collaboration_id\":\"collaboration-id\"}}\n"
            "Only existing roles and collaborations may be assigned. A dependency may refer to another task in the same batch.\n"
        )
    collaboration = request.task.collaboration_id or "(none)"
    collaboration_value = json.dumps(request.task.collaboration_id)
    return f"""{role.prompt}

Current task:
{request.task.prompt}

Collaboration: {collaboration}

Allowed project reads: {list(role.permissions.read)}
Allowed project writes: {list(role.permissions.write)}
Allowed contacts: {list(role.permissions.contact)}

Private inbox, new since your last task:
{messages}

When you need to contact an allowed role, emit one line exactly in this form:
{MESSAGE_PREFIX}{{"to":"role-id","body":"short message","type":"request|response|review|decision","collaboration_id":{collaboration_value},"in_reply_to":"message-id","artifact_refs":[]}}
Use the current collaboration id when one is present. Do not put secrets, credentials, or full private transcripts in messages.

If you cannot finish without something only a person can provide (access, credentials, a decision),
stop and emit one line exactly in this form. The run pauses until a person does it and continues the run:
{BLOCKED_PREFIX}{{"reason":"the exact action a person must take"}}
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
            # stream-json prints as the agent works, which is what the idle watchdog counts as activity
            command = ["claude", "--print", "--verbose", "--output-format", "stream-json", prompt]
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
            exit_code, stdout, stderr = run_until_idle(command, project_root, environment, IDLE_TIMEOUT)
        except OSError as exc:
            return AgentResult(127, "", str(exc))
        if exit_code is None:
            return AgentResult(124, assistant_text(stdout), f"no output for {IDLE_TIMEOUT // 60} minutes, stopped as stalled")
        return AgentResult(exit_code, assistant_text(stdout), stderr.strip()[-500:])


def run_until_idle(command: list[str], cwd: Path, env: dict[str, str], idle_timeout: float) -> tuple[int | None, str, str]:
    """Run `command` with no time limit, but stop its process group after `idle_timeout` seconds without output.

    Returns (exit code, or None when it was stopped as stalled, stdout, stderr). time.monotonic doesn't advance
    while the machine sleeps, so a laptop closed overnight doesn't read as a stalled agent.
    """
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",  # a decode error would kill the pump thread, and the full pipe would then hang the agent
        process_group=0,
    )
    last_output = time.monotonic()
    stdout: list[str] = []
    stderr: list[str] = []

    def pump(stream, sink: list[str]) -> None:
        nonlocal last_output
        for line in stream:
            sink.append(line)
            last_output = time.monotonic()

    pumps = [threading.Thread(target=pump, args=pair, daemon=True) for pair in ((process.stdout, stdout), (process.stderr, stderr))]
    for thread in pumps:
        thread.start()
    stalled = False
    while process.poll() is None:
        if time.monotonic() - last_output >= idle_timeout:
            stalled = True
            _stop_group(process)
            break
        time.sleep(min(1.0, idle_timeout / 10))
    process.wait()
    for thread in pumps:
        thread.join(timeout=5)  # a background child the agent started can hold the pipe open after the agent exits
    return None if stalled else process.returncode, "".join(stdout), "".join(stderr)


def _stop_group(process: subprocess.Popen) -> None:
    """SIGTERM the agent and its tools so the CLI can save its session, then SIGKILL whatever is left."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # the whole group is already gone


class FakeRunner:
    """Small test adapter and local smoke-test runner."""

    def __init__(self, results: list[AgentResult] | None = None):
        self.results = list(results or [AgentResult(0, "", "")])
        self.requests: list[AgentRequest] = []

    def run(self, request: AgentRequest, role: Role, project_root: Path, runtime_dir: Path) -> AgentResult:
        self.requests.append(request)
        return self.results.pop(0) if self.results else AgentResult(0, "", "")
