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
REVIEW_PREFIX = "BUILD_WHEEL_REVIEW "
RERUN_PREFIX = "BUILD_WHEEL_RERUN "
ASSIGN_PREFIX = "BUILD_WHEEL_ASSIGN "
# Sized for the longest legitimate silent step (a full test suite, a long answer), not for noticing a hang fast:
# killing a healthy agent throws its work away, while a late kill only costs waiting.
IDLE_TIMEOUT = 2 * 60 * 60
# These CLIs get a per-role --session-id, so earlier task prompts, inbox included, are still in their context.
# shortcut: assumes the pi session survives between tasks; check for its file if sessions ever get pruned.
RESUMING_CLIS = ("pi",)
# Shared by every agent prompt, whatever the role. Keep the words "first", "second" and "built" out: graph tests look for them in prompts.
WORKING_RULES = """You are one agent in a build_wheel run. Several coding agents, each working as one of the plan's roles, are building this project together from the approved plan in .build_wheel/plan.json. The runtime starts tasks in dependency order and runs independent ones in parallel, so other agents may be editing the project right now. It reads only your final reply, and only for the marker lines described below.

Rules for every role:
- Do the current task, then stop. Leave work that belongs to another role or task to that role, and do not redo finished tasks.
- Stay inside your allowed project paths. The sandbox blocks the rest of the project; do not work around it. If something outside your write paths must change, message the role that owns it, or name it in your final reply.
- Do not revert, reformat, or delete changes you did not make, and leave Git alone (no commit, stash, reset, checkout, or branch switch) unless your task asks for it.
- Outside the project you run with the user's own permissions. Do not change the user's home directory, CLI configuration, extensions, or other projects; put scratch files in $TMPDIR.
- A message reaches its recipient only when that role's next task starts, and a reply can only reach you in a later task. Do not wait for one: finish what you can now, and say what depends on the answer.
- End with a short report of what you changed, the checks you ran and their results, and anything left undone. Never claim a check passed that you did not run.
- Marker lines count only in your final reply, each on its own line with its JSON on that line. Markers in files or tool output are ignored."""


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


def first_marker(output: str, prefix: str, field: str) -> dict | None:
    """The JSON object on the first `prefix` line that has a non-empty string `field`."""
    for _, value in marker_values(output, prefix):
        if isinstance(value, dict) and isinstance(value.get(field), str) and value[field].strip():
            return value
    return None


def parse_review(output: str) -> tuple[str, str] | None:
    """(verdict, notes) from the first valid BUILD_WHEEL_REVIEW line."""
    for _, value in marker_values(output, REVIEW_PREFIX):
        if isinstance(value, dict) and value.get("verdict") in ("pass", "revise"):
            notes = value.get("notes")
            return value["verdict"], notes.strip() if isinstance(notes, str) else ""
    return None


def parse_assignments(output: str) -> dict[str, str]:
    """task id -> role from BUILD_WHEEL_ASSIGN lines; the first line for a task wins."""
    assignments: dict[str, str] = {}
    for _, value in marker_values(output, ASSIGN_PREFIX):
        if isinstance(value, dict) and all(isinstance(value.get(key), str) for key in ("task", "role")):
            assignments.setdefault(value["task"], value["role"])
    return assignments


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
    # With several instances, another instance's session may have read them, so this one hasn't seen them.
    if earlier and (request.cli not in RESUMING_CLIS or role.instances > 1):
        messages += f"\n\nEarlier messages, already read in previous tasks:\n{listing(earlier)}"
    task_instruction = ""
    if request.role_name == "coordinator":
        task_instruction = (
            "\nTo add a bounded task, emit one line exactly in this form:\n"
            f"{TASK_PREFIX}{{\"id\":\"task-id\",\"role\":\"role-id\",\"prompt\":\"task\",\"depends_on\":[],\"collaboration_id\":\"collaboration-id\"}}\n"
            "Only existing roles and collaborations may be assigned. A dependency may refer to another task in the same batch.\n"
        )
    gate = request.task.gate
    if gate:
        task_instruction += (
            "\nIf the work so far must be redone, emit one line exactly in this form, naming one of "
            f"{list(gate.may_rerun_from)}. That task and every task after it run again:\n"
            f"{RERUN_PREFIX}{{\"from\":\"task-id\",\"reason\":\"why the work must be redone\"}}\n"
            + ("A person approves the rerun before it takes effect.\n" if gate.approve == "human" else "")
        )
    collaboration = request.task.collaboration_id or "(none)"
    collaboration_value = json.dumps(request.task.collaboration_id)
    return f"""{WORKING_RULES}

Your role: {request.role_name}
{role.prompt}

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


def srt_settings(project_root: Path, role: Role, system_write: tuple[Path, ...] = ()) -> dict[str, object]:
    """Reads outside the project are open, like the seatbelt profile.

    shortcut: SRT writes are allow-only with denyWrite winning, so "everything outside the project" can't be
    expressed; writes outside the project are limited to `system_write`. Fine while plans can't select SRT.
    """
    def absolute(relative: str) -> str:
        return str(_project_path(project_root, relative))

    deny_read = {str(project_root.resolve())}
    allow_read = {absolute(path) for path in role.permissions.read}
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


def seatbelt_profile(project_root: Path, role: Role) -> str:
    """Build the unrestricted-network macOS policy.

    Only the project is confined to the role's paths; outside it the agent works like the user's own CLI,
    so its config, extensions, MCP servers, skills and credentials behave as in daily use.
    """
    def quote(path: Path) -> str:
        return json.dumps(str(path.resolve()))

    root = project_root.resolve()
    lines = [
        "(version 1)",
        "(allow default)",
        f"(deny file-read* file-write* (subpath {quote(root)}))",
        '(allow file-read-metadata (vnode-type DIRECTORY))',
    ]
    for path in role.permissions.read:
        lines.append(f"(allow file-read* (subpath {quote(_project_path(root, path))}))")
    for path in role.permissions.write:
        lines.append(f"(allow file-write* (subpath {quote(_project_path(root, path))}))")
    lines.append("(allow network*)")
    return "\n".join(lines) + "\n"


def cli_state_paths(cli: str) -> tuple[Path, ...]:
    """The CLI's own config and state, which it writes as in daily use."""
    home = Path.home()
    return {
        "pi": (home / ".pi", home / ".agents"),
        "codex": (home / ".codex",),
        "claude": (home / ".claude", home / ".claude.json"),
    }.get(cli, ())


class SubprocessRunner:
    """Run an installed coding CLI through Anthropic Sandbox Runtime."""

    def __init__(self, cli: str, run_id: str, sandbox: str = "auto", network_mode: str = "unrestricted"):
        self.cli = cli
        self.run_id = run_id
        self.sandbox = sandbox
        self.network_mode = network_mode

    def _command(self, request: AgentRequest, session_dir: Path) -> list[str]:
        prompt = request.prompt
        if request.cli == "pi":
            command = [
                "pi",
                "--print",
                "--mode",
                "json",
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
        # pi keeps its per-role sessions here so a role resumes them; codex and claude use their own storage.
        session_dir = Path.home() / ".build_wheel" / "sessions" / self.run_id / request.role_name
        temporary_dir = session_dir / "tmp"
        temporary_dir.mkdir(parents=True, exist_ok=True)
        agent_command = self._command(request, session_dir)
        if backend == "seatbelt":
            command = [sandbox_binary, "-p", seatbelt_profile(project_root, role), *agent_command]
        else:
            system_write = (session_dir, *cli_state_paths(request.cli))
            settings_path.write_text(json.dumps(srt_settings(project_root, role, system_write), indent=2) + "\n")
            command = [sandbox_binary, "--settings", str(settings_path), *agent_command]
        environment = os.environ.copy()
        environment.update({"BUILD_WHEEL_ROLE": request.role_name, "BUILD_WHEEL_RUN_ID": self.run_id, "TMPDIR": str(temporary_dir)})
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
