from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any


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
        collaboration_id: str | None = None,
        message_id: str | None = None,
        instance: int | None = None,
    ) -> None:
        record = {
            "time": time.time(),
            "event": event,
            "role": role,
            "task": task,
            "detail": detail[:500],
        }
        if to:
            record["to"] = to
        if collaboration_id:
            record["collaboration_id"] = collaboration_id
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
