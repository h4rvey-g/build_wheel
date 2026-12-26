from __future__ import annotations

import fcntl
import json
import os
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any


FOR_A_PERSON = ("task_blocked", "decision_stopped", "user_command", "coordinator_response")  # a person acts on these, so they are kept whole


class ActivityLog:
    def __init__(self, path: Path):
        self.path = path

    def emit(
        self,
        event: str,
        *,
        role: str | None = None,
        task: str | None = None,
        detail: str = "",
        to: str | None = None,
        message_id: str | None = None,
        instance: int | None = None,
    ) -> None:
        record = {
            "time": time.time(),
            "event": event,
            "role": role,
            "task": task,
            "detail": detail if event in FOR_A_PERSON else detail[:500],
        }
        if to:
            record["to"] = to
        if message_id:
            record["message_id"] = message_id
        if instance:
            record["instance"] = instance
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as stream:
            stream.write(json.dumps(record, separators=(",", ":")) + "\n")


def atomic_json_write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    os.replace(temporary, path)


class RunStore:
    def __init__(self, root: Path):
        self.root = root
        self.state_path = root / ".build_wheel" / "state.json"
        self.stop_path = root / ".build_wheel" / "stop.request"
        self.pid_path = root / ".build_wheel" / "pid"
        self.decision_path = root / ".build_wheel" / "decision"
        self.replies_path = root / ".build_wheel" / "replies"
        self.commands_path = root / ".build_wheel" / "commands"
        self.attached_path = root / ".build_wheel" / "attached"
        self.activity = ActivityLog(root / ".build_wheel" / "activity.jsonl")

    def load(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {"status": "draft", "completed": [], "pending": []}
        return json.loads(self.state_path.read_text())

    def save(self, state: dict[str, Any]) -> None:
        atomic_json_write(self.state_path, state)

    def request_stop(self) -> None:
        self.stop_path.parent.mkdir(parents=True, exist_ok=True)
        self.stop_path.write_text("stop\n")

    def stop_requested(self) -> bool:
        return self.stop_path.exists()

    def clear_stop(self) -> None:
        self.stop_path.unlink(missing_ok=True)

    def decide(self, decision: str) -> None:
        """A person's answer to a proposed rerun; the runner applies it, at once if it is running."""
        self.decision_path.parent.mkdir(parents=True, exist_ok=True)
        self.decision_path.write_text(decision + "\n")

    def take_decision(self) -> str | None:
        try:
            decision = self.decision_path.read_text().strip()
        except OSError:
            return None
        self.decision_path.unlink(missing_ok=True)
        return decision if decision in ("approve", "reject") else None

    def command(self, text: str, started_at: float | None) -> Path:
        """One file per instruction. A resume reuses the run id, but not the launch time."""
        path = self.commands_path / f"{time.time_ns()}-{uuid.uuid4().hex}.json"
        atomic_json_write(path, {"text": text, "started_at": started_at})
        return path

    def commands_waiting(self) -> bool:
        return any(self.commands_path.glob("*.json"))

    def take_commands(self, started_at: float | None) -> Iterator[str]:
        for path in sorted(self.commands_path.glob("*.json")):
            try:
                command = json.loads(path.read_text())
                text = command["text"]
                if command["started_at"] != started_at or not isinstance(text, str) or not text.strip():
                    raise ValueError("stale or empty command")
            except (OSError, ValueError, KeyError, TypeError):
                self.activity.emit("command_failed", detail="discarded an unreadable or stale command")
                path.unlink(missing_ok=True)
                continue
            path.unlink(missing_ok=True)
            yield text.strip()

    def reply(self, task: str, text: str) -> None:
        """A person's answer to a blocked task. One file per reply, so the TUI and the runner never write the same file."""
        atomic_json_write(self.replies_path / f"{time.time_ns()}.json", {"task": task, "text": text})

    def replies_waiting(self) -> bool:
        return any(self.replies_path.glob("*.json"))

    def take_replies(self) -> list[tuple[str, str]]:
        """(task, text) of each waiting reply, oldest first; each is removed once read."""
        replies = []
        for path in sorted(self.replies_path.glob("*.json")):
            try:
                value = json.loads(path.read_text())
                replies.append((str(value["task"]), str(value.get("text") or "").strip()))
            except (OSError, ValueError, KeyError, TypeError):
                pass  # unreadable: dropping it beats waking the run for it forever
            path.unlink(missing_ok=True)
        return replies

    def hold_attach(self, task: str, record: dict[str, Any]) -> IO[str] | None:
        """Mark `task` as answered by a person in its agent's session, until the returned file closes. None if someone is already.

        The lock dies with the process, so a pane closed or killed in any way frees it.
        """
        self.attached_path.mkdir(parents=True, exist_ok=True)
        stream = (self.attached_path / f"{task}.json").open("a+")
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            stream.close()
            return None
        stream.seek(0)
        stream.truncate()
        stream.write(json.dumps(record))
        stream.flush()
        return stream

    def attaches(self) -> list[tuple[str, dict[str, Any], bool]]:
        """(task, record, live) for each attach; live while its process holds the lock."""
        found = []
        for path in sorted(self.attached_path.glob("*.json")):
            try:
                with path.open() as stream:
                    try:
                        fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        live = False
                    except OSError:
                        live = True
                    record = json.loads(stream.read() or "null")
            except (OSError, ValueError):
                continue
            if isinstance(record, dict):  # empty while the attach is still starting
                found.append((path.stem, record, live))
        return found

    def end_attach(self, task: str) -> None:
        (self.attached_path / f"{task}.json").unlink(missing_ok=True)

    def runner_alive(self) -> bool:
        """Whether the runner recorded in the pid file is still running this project.

        Matching the command line, not just the pid, keeps a recycled pid or a zombie from reading as alive.
        """
        try:
            pid = int(self.pid_path.read_text())
            command = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout
        except (OSError, ValueError):
            return False
        return command.strip().endswith(f"build_wheel.cli _run {self.root}")
