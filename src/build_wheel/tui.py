"""One screen to review a plan, start the run, and watch it: run order or roles | details | activity."""

from __future__ import annotations

import functools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Any

from rich.style import Style
from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import DescendantBlur, DescendantFocus
from textual.screen import ModalScreen
from textual.widgets import DataTable, Footer, Input, Label, OptionList, Static, Tab, Tabs, Tree
from textual.widgets.tree import TreeNode

from .activity import RunStore
from .cli import LaunchError, decide, launch, reply, steer
from .graph import MessageStore
from .models import TIERS, Plan, PlanError, Task, ancestors, apply_changes, cell, effective_role, manual_dir, out_dir, report_file, run_order
from .plan import check_plan, load_models, load_plan, plan_path, set_role_runtime, set_role_tier, set_tier_model
from .plan_audit import audit_findings
from .runner import THINKING, pi_models

TASK_STYLE = {
    "done": ("✓", "green"),
    "running": ("●", "yellow"),
    "deciding": ("→", "magenta"),
    "failed": ("✗", "red"),
    "blocked": ("⊘", "red"),
    "queued": ("○", "grey50"),
}
WAITING = ("queued", "failed", "blocked")  # task statuses that still have a start ahead
RUN_STYLE = {"not started": "black on cyan", "running": "black on yellow", "completed": "black on green", "stopped": "black on dark_orange"}
EVENTS = {
    "run_started": ("▷", "", "run started"),
    "task_started": ("▶", "yellow", "{role} started {task}"),
    "task_completed": ("✓", "green", "{role} finished {task}"),
    "task_failed": ("✗", "red", "{role} failed {task}: {detail}"),
    "task_asked": ("?", "magenta", "{role} asks the coordinator about {task}: {detail}"),
    "task_blocked": ("⊘", "red", "{role} is blocked on {task}, needs: {detail}"),
    "marker_rejected": ("⚠", "yellow", "{role} line dropped in {task}: {detail}"),
    "task_created": ("+", "cyan", "{task} added for {role} {detail}"),
    "task_changed": ("±", "cyan", "coordinator changed {task}: {detail}"),
    "task_assigned": ("→", "cyan", "{task} assigned to {role} {detail}"),
    "review_round": ("✎", "magenta", "{role} reviewed {task}, {detail}"),
    "rerun": ("↺", "magenta", "{task} sent the work back, {detail}"),
    "rerun_rejected": ("■", "", "{task}: a person {detail}"),
    "not_converging": ("∞", "yellow", "{task} is going round: {detail}"),
    "task_kept": ("=", "green", "{task} not run again: {detail}"),
    "task_superseded": ("⊖", "", "{task} result dropped: {detail}"),
    "decision_requested": ("→", "magenta", "coordinator assessing {task}"),
    "decision_challenged": ("?", "magenta", "second look at {task} before asking you: {detail}"),
    "decision_retry": ("↻", "magenta", "coordinator retries {task} {detail}"),
    "decision_stopped": ("■", "red", "coordinator stopped the run at {task}: {detail}"),
    "decision_failed": ("✗", "red", "coordinator failed to decide on {task}: {detail}"),
    "user_command": ("→", "cyan", "you asked the coordinator: {detail}"),
    "coordinator_response": ("↩", "cyan", "coordinator: {detail}"),
    "rule_added": ("§", "cyan", "your rule from now on: {detail}"),
    "command_failed": ("!", "red", "command failed: {detail}"),
    "task_steered": ("↻", "cyan", "coordinator redirected {task}: {detail}"),
    "user_reply": ("↩", "cyan", "you replied on {task}: {detail}"),
    "user_attached": ("↩", "cyan", "you opened the coordinator on {task}: {detail}"),
    "user_detached": ("⊘", "red", "you left {task}: {detail}"),
    "deadlock": ("⊘", "red", "blocked: {detail}"),
    "run_finished": ("■", "", "run finished: {detail}"),
    "agent_tool": ("›", "cyan", "{role} · tool: {detail}"),
    "agent_text": ("·", "", "{role} · note: {detail}"),
    "agent_error": ("!", "yellow", "{role} · error: {detail}"),
}
# A tool error isn't a task failure. Only lifecycle events change a task's status.
LIFECYCLE = {
    "task_created", "task_assigned", "task_started", "task_completed", "task_blocked", "task_failed", "task_asked",
    "decision_requested", "decision_challenged", "decision_retry", "decision_failed", "decision_stopped",
    "task_superseded", "rerun", "rerun_rejected", "user_reply", "user_attached", "user_detached",
}
WAITING_FOR_PERSON = ("task_blocked", "user_attached", "user_detached")
FAILURES = ("task_failed", "decision_failed", "decision_stopped")
ATTENTION_EVENTS = {"task_blocked", *FAILURES}
ACTION_ERRORS = (LaunchError, OSError, ValueError)  # PlanError and bad JSON are ValueErrors
CONFIRM_SECONDS = 3
INDENT = "\n" + " " * 13  # continues a detail field under its value column
ACTIVITY_LINES = 200  # rows; tool calls in a row fold into one


@dataclass
class TaskView:
    task: Task
    status: str  # done | running | deciding | failed | blocked | queued
    starts: list[float] = field(default_factory=list)
    ended: float | None = None
    error: str = ""
    dynamic: bool = False
    instance: int | None = None  # which instance of a multi-instance role runs it, from its last start
    reviews: list[str] = field(default_factory=list)  # review rounds of its current run, oldest first


@dataclass
class RunView:
    root: Path
    now: float
    status: str  # not started | running | runner exited | completed | stopped | failed | blocked | state unreadable
    plan: Plan | None = None
    error: str = ""
    tasks: list[TaskView] = field(default_factory=list)  # in run order
    events: list[dict[str, Any]] = field(default_factory=list)
    unreadable: int = 0  # lines of the activity log that aren't events
    unread: list[dict[str, Any]] = field(default_factory=list)  # messages no task has read yet
    findings: list[tuple[str, str]] = field(default_factory=list)
    started_at: float | None = None
    stop_requested: bool = False
    iteration: int = 1
    proposal: dict | None = None  # a rerun waiting for a person
    faults: list[dict] = field(default_factory=list)  # what gates found wrong, as state.json keeps it
    asked: dict[str, dict] = field(default_factory=dict)  # task id -> the coordinator session that asked the person about it


def _read_state(path: Path) -> dict[str, Any] | None:
    """The saved run state: empty before the first run, None when it's there but damaged."""
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) else None


def _is_event(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("event"), str)
        and isinstance(value.get("time"), (int, float))
        and all(isinstance(value.get(key) or "", str) for key in ("role", "task", "to", "detail"))
    )


class EventLog:
    """The activity log's events, and how many lines aren't one. Each read parses only what was appended since the last:
    the log of a long run takes megabytes, and the screen refreshes every second."""

    def __init__(self, path: Path):
        self.path = path
        self._start_over()

    def _start_over(self, inode: int | None = None) -> None:
        self.events: list[dict[str, Any]] = []
        self.unreadable, self._offset, self._inode = 0, 0, inode

    def read(self) -> EventLog:
        try:
            with self.path.open("rb") as stream:
                stat = os.fstat(stream.fileno())
                if stat.st_ino != self._inode or stat.st_size < self._offset:
                    self._start_over(stat.st_ino)
                stream.seek(self._offset)
                added = stream.read()
        except OSError:
            self._start_over()
            return self
        whole = added[: added.rfind(b"\n") + 1]  # the last line may still be being written
        self._offset += len(whole)
        for line in whole.decode(errors="replace").split("\n"):
            try:
                event = json.loads(line)
            except ValueError:
                event = None
            if not _is_event(event):
                self.unreadable += bool(line.strip())
                continue
            if event["event"] == "message_sent":
                legacy = not event.get("to")  # older runs logged "to <role>" without the body
                event["recipient"] = (event.get("detail") or "").removeprefix("to ") if legacy else event["to"]
                event["body"] = "" if legacy else event.get("detail", "")
            self.events.append(event)
        return self


def _file_times(root: Path) -> dict[str, tuple[int, int]]:
    """Modification time and size of the run's own files, and of the project folder, which changes as .env files come and go."""
    times = {}
    for path in (root, *(root / ".build_wheel").glob("*")):
        try:
            stat = path.stat()
        except OSError:
            continue  # a temporary file, gone again
        times[path.name] = (stat.st_mtime_ns, stat.st_size)
    return times


def _unread(root: Path) -> list[dict[str, Any]]:
    try:
        return [item for item in MessageStore(root).load() if not item.get("read")]
    except (OSError, ValueError, AttributeError):
        return []


def load_view(root: Path, now: float | None = None, log: EventLog | None = None) -> RunView:
    """Everything the screen shows, derived from the files a run writes. Never writes. `log` keeps what it read before."""
    store = RunStore(root)
    state = _read_state(store.state_path)
    status = "state unreadable" if state is None else state.get("status", "draft")
    state = state or {}
    log = (log or EventLog(store.activity.path)).read()
    events = log.events
    status = {"draft": "not started", "prepared": "not started"}.get(status, status)
    if status == "running" and not store.runner_alive():
        status = "runner exited"
    view = RunView(root, now or time.time(), status, events=events, unreadable=log.unreadable, unread=_unread(root), started_at=state.get("started_at"))
    view.stop_requested = store.stop_requested()
    view.faults = state.get("findings", [])
    view.iteration, view.proposal, view.asked = state.get("iteration", 1), state.get("proposal"), state.get("asked", {})
    try:
        view.plan = load_plan(plan_path(root))
    except PlanError as exc:
        view.error = str(exc)
        return view
    view.findings = check_plan(view.plan, root)
    view.findings.extend(audit_findings(root, view.plan))
    static_ids = {task.id for task in view.plan.tasks}
    tasks = list(view.plan.tasks)
    for raw in state.get("dynamic_tasks", []):
        try:
            task = Task.from_dict(raw)
        except PlanError:
            continue
        if task.id not in static_ids:
            tasks.append(task)
    current = {task.id: task for task in tasks}
    apply_changes(current, state.get("changed_tasks", {}))
    tasks = list(current.values())
    assignments = state.get("assignments", {})
    added = state.get("added_depends", {})
    for index, task in enumerate(tasks):
        if task.role is None and assignments.get(task.id) in view.plan.roles:
            task = replace(task, role=assignments[task.id])
        if extra := added.get(task.id):
            task = replace(task, depends_on=tuple(dict.fromkeys((*task.depends_on, *extra))))
        tasks[index] = task
    ordered = run_order(tasks)
    ordered += [task for task in tasks if task not in ordered]  # tasks that can never run go last
    lifecycle: dict[str, list[dict[str, Any]]] = {}
    reviews: dict[str, list[str]] = {}
    for event in events:
        if event.get("event") in LIFECYCLE:
            lifecycle.setdefault(event.get("task"), []).append(event)
        if event.get("event") == "task_started":
            reviews[event.get("task")] = []  # rounds count per run of the task
        elif event.get("event") == "review_round":
            reviews.setdefault(event.get("task"), []).append(event.get("detail", ""))
    completed = set(state.get("completed", []))
    for task in ordered:
        mine = lifecycle.get(task.id, [])
        last = mine[-1]["event"] if mine else ""
        if task.id in completed:
            task_status = "done"
        elif last == "task_started" and view.status == "running":
            task_status = "running"
        elif last == "decision_requested" and view.status == "running":
            task_status = "deciding"
        elif last in ("task_failed", "decision_failed", "decision_stopped"):
            task_status = "failed"
        elif last in WAITING_FOR_PERSON:
            task_status = "blocked"
        else:
            task_status = "queued"
        starts = [event["time"] for event in mine if event["event"] == "task_started"]
        since = starts[-1] if starts else 0
        error = next((event.get("detail", "") for event in reversed(mine) if event["time"] >= since and event["event"] in ATTENTION_EVENTS), "")
        question = view.asked.get(task.id, {}).get("reason", "")
        if task_status == "blocked" and question.startswith(error):
            error = question  # older logs cut it at 500 characters
        view.tasks.append(
            TaskView(
                task,
                task_status,
                starts=starts,
                ended=mine[-1]["time"] if mine and task_status in ("done", "failed", "blocked") else None,
                error=error,
                dynamic=task.id not in static_ids,
                instance=next((event.get("instance") for event in reversed(mine) if event["event"] == "task_started"), None),
                reviews=reviews.get(task.id, []),
            )
        )
    return view


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return ""
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m" if minutes >= 10 else f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def _task_time(view: RunView, item: TaskView) -> float | None:
    if not item.starts or item.status == "queued":
        return None
    return (item.ended or view.now) - item.starts[-1]


def _running(view: RunView) -> TaskView | None:
    return next((item for item in view.tasks if item.status == "running"), None)


def _reader(view: RunView, recipient: str, *, sent_at: float | None = None, after: str | None = None) -> str | None:
    """Where a message to `recipient` is read: inboxes are only read when the recipient's next task starts.

    `after` names the sending task: tasks run in parallel, so only a task that depends on it is sure to read it.
    """
    before = ancestors([item.task for item in view.tasks]) if after else {}
    for position, item in enumerate(view.tasks):
        if item.task.role != recipient:
            continue
        if after is not None:
            sure = after in before.get(item.task.id, ())
        else:
            sure = sent_at is None or item.status in WAITING or any(start >= sent_at for start in item.starts)
        if sure:
            return f"#{position + 1} {item.task.id}"
    return None


def _plan_errors(view: RunView) -> str:
    count = sum(level == "error" for level, _ in view.findings)
    return f"{count} plan error{'s' * (count != 1)}" if count else ""


def _to_continue(view: RunView) -> str:
    """The way on for a run that isn't running; plan errors switch `s` off."""
    if view.plan is None:
        return "fix the plan to continue"
    errors = _plan_errors(view)
    return f"fix {errors} to continue (project row)" if errors else "s to continue"


def render_attention(view: RunView, asking: str | None) -> Text:
    """What waits for a person, in full, with the keys that answer it: a proposed rerun, the question of the task
    `asking`, which `t` answers, or why the run can't go on by itself. Empty when nothing does."""
    text = Text()

    def add(headline: str, keys: str, body: str | Text = "") -> None:
        text.append("\n" if text else "").append(headline, "bold red").append(f" · {keys}" if keys else "", "bold")
        if body:
            text.append("\n").append(body)

    if view.status == "state unreadable":
        add("✗ Can't read .build_wheel/state.json", "starting is off, and progress shown here may be wrong", "Repair or restore the file; a fresh start would lose the run's progress.")
    if view.proposal:
        add(f"↺ {view.proposal.get('gate')} proposes going back to {view.proposal.get('from')}", "a approves, n keeps the results", view.proposal.get("reason", ""))
    waiting = [item for item in view.tasks if item.task.id == asking]
    for item in waiting:
        keys = "t to reply"
        if view.status == "blocked":
            keys += f", then {_to_continue(view)}" if _plan_errors(view) else ", or s to continue once done"
        gate = view.proposal["gate"] if view.proposal else None
        others = [other.task.id for other in view.tasks if other.status == "blocked" and other.task.id not in (asking, gate)]
        add(f"⊘ {asking} needs you", keys + (f" · also waiting: {', '.join(others)}" if others else ""), item.error)
    if view.status == "blocked" and not view.proposal and not waiting:
        add("⊘ No remaining task has its dependencies done", _plan_errors(view) and _to_continue(view))
    elif view.status == "failed":
        failure = next((event for event in reversed(view.events) if event["event"] in FAILURES), None)
        add("✗ The run failed", _to_continue(view), _event_line(view, failure) if failure else "")
    elif view.status == "runner exited":
        add("✗ The runner process is gone", _to_continue(view), "See .build_wheel/runner.log for the cause.")
    return text


def render_header(view: RunView) -> Text:
    """Stable facts on the left; running tasks go last, so a narrow screen cuts them first. render_attention has what needs a person."""
    text = Text()
    text.append(f" {view.status.upper()} ", RUN_STYLE.get(view.status, "white on red"))
    text.append(f"  {view.root.name}", "dim")
    active = Text()
    if view.plan is None:
        text.append(f"  {view.error}", "red")
        return text
    done = sum(item.status == "done" for item in view.tasks)
    total = len(view.tasks)
    if view.status == "not started":
        model = view.plan.default_model or "per-role models"
        text.append(f"  {total} tasks · {len(view.plan.roles)} roles · {view.plan.default_cli} · {model}" + (f" · {view.plan.parallel} at once" if view.plan.parallel else ""))
    elif view.status != "state unreadable":
        filled = round(16 * done / total) if total else 16
        text.append("  " + "█" * filled, "green")
        text.append("░" * (16 - filled), "grey35")
        text.append(f" {done}/{total}", "bold")
        if view.iteration > 1:
            text.append(f"   iteration {view.iteration}", "magenta")
        if view.status == "running" and view.started_at:
            text.append(f"   elapsed {_duration(view.now - view.started_at)}", "dim")
        for item in view.tasks:
            if item.status == "running":
                active.append(f"   ● {item.task.id} · {_worker(item)} · {_duration(view.now - item.starts[-1])}", "yellow")
            elif item.status == "deciding":
                active.append(f"   → coordinator assessing {item.task.id}", "magenta")
        finished = next((event for event in reversed(view.events) if event.get("event") == "run_finished"), None)
        reason = {
            "running": ("stopping after the running tasks" if view.stop_requested else "", "bold dark_orange"),
            "completed": (f"finished in {_duration(finished['time'] - view.started_at)}" if finished and view.started_at else "", "green"),
            "stopped": (f"stopped on request · {_to_continue(view)}", "dark_orange"),
        }.get(view.status, ("", ""))
        if reason[0]:
            text.append(f"   {reason[0]}", reason[1])
    warnings = sum(level == "warning" for level, _ in view.findings)
    if errors := _plan_errors(view):
        if view.status not in ("stopped", "failed", "runner exited"):  # those say it where they say how to continue
            text.append(f"   ✗ {errors}", "red")
    elif warnings and view.status == "not started":
        text.append(f"   ⚠ {warnings} plan warning{'s' * (warnings != 1)}", "yellow")
    return text.append_text(active)


def _worker(item: TaskView) -> str:
    """Who does the task: its role, the instance when the role has several, or a dash before the coordinator picks."""
    if item.task.role is None:
        return "—"
    return f"{item.task.role}#{item.instance}" if item.instance else item.task.role


def _project_mark(view: RunView) -> Text:
    levels = {level for level, _ in view.findings}
    if "error" in levels or view.plan is None:
        return Text("✗", "red")
    return Text("⚠", "yellow") if "warning" in levels else Text("◆", "cyan")


# column key -> header; role goes last: the column a narrow list loses
TASK_COLUMNS = {"mark": "", "number": "#", "task": "Task", "time": "↻ ✎ Time", "role": "Role"}


def task_rows(view: RunView, selected: str | None = None) -> list[tuple[str, tuple[Text, ...]]]:
    """Rows of (mark, number, task, time, role), led by the project row.

    Beside the selected task's number, ↑ marks its direct upstream tasks and ↓ marks its direct dependents.
    """
    numbers = {item.task.id: position for position, item in enumerate(view.tasks, 1)}
    chosen = next((item.task for item in view.tasks if item.task.id == selected), None)
    rows = [("project", (_project_mark(view), Text(""), Text("project", "bold cyan"), Text(""), Text("plan check · brief", "dim")))]
    for item in view.tasks:
        symbol, color = TASK_STYLE[item.status]
        elapsed = Text(justify="right")
        if len(item.starts) > 1:
            elapsed.append(f"↻{len(item.starts) - 1} ", "magenta")
        if item.reviews:
            elapsed.append(f"✎{len(item.reviews)} ", "magenta")
        elapsed.append(_duration(_task_time(view, item)), color if item.status == "running" else "")
        relation = ""
        if chosen and item.task.id in chosen.depends_on:
            relation = "↑"
        elif chosen and chosen.id in item.task.depends_on:
            relation = "↓"
        number = Text(justify="right").append(relation, "bold cyan").append(str(numbers[item.task.id]), "bold cyan" if relation else "dim")
        rows.append((item.task.id, (Text(symbol, color), number, Text(item.task.id), elapsed, Text(_worker(item), "dim"))))
    return rows


ROLE_KEY = "role:"  # row keys of the roles page, apart from task ids
ROLE_COLUMNS = {"mark": "", "role": "Role", "working": "Working", "tasks": "Done"}


def role_rows(view: RunView) -> list[tuple[str, tuple[Text, ...]]]:
    """Rows of (mark, role, instances working, tasks done), led by the project row."""
    rows = [("project", (_project_mark(view), Text("project", "bold cyan"), Text(""), Text("plan check · brief", "dim")))]
    for name, role in (view.plan.roles.items() if view.plan else ()):
        mine = [item for item in view.tasks if item.task.role == name]
        working = sum(item.status == "running" for item in mine)
        reviewing = sum(item.status == "running" and item.task.review is not None and item.task.review.by == name for item in view.tasks)
        symbol, color = ("●", "yellow") if working or reviewing else ("⊘", "red") if any(item.status == "blocked" for item in mine) else ("○", "grey50")
        done = sum(item.status == "done" for item in mine)
        rows.append(
            (
                ROLE_KEY + name,
                (Text(symbol, color), Text(name), Text(f"{working}/{role.instances}" if working else "", justify="right"), Text(f"{done}/{len(mine)}", "dim")),
            )
        )
    return rows


def _runtime_line(view: RunView, role: str) -> str:
    plan = view.plan
    runtime = plan.runtime_for(role)
    kind = "own model" if plan.role_runtime.get(role, {}).get("model") else plan.roles[role].tier or "no model type"
    return f"{runtime['cli']} · {kind} · {_choice(runtime, 'model required')}"


def render_role(view: RunView, name: str) -> Text:
    plan = view.plan
    role = plan.roles[name]
    text = Text()
    text.append(f"{name}  ", "bold")
    mine = [item for item in view.tasks if item.task.role == name]
    running = [item for item in mine if item.status == "running"]
    text.append(f"{len(running)} of {role.instances} instance{'s' * (role.instances != 1)} working", "yellow" if running else "dim")
    text.append(f"\n{_runtime_line(view, name)}", "dim")
    text.append(f"\n{role.prompt}\n", "")
    for item in running:
        text.append(f"\n● {_worker(item)} on {item.task.id} · {_duration(_task_time(view, item))}", "yellow")
    writes = role.permissions.write
    reads = [path for path in role.permissions.read if path not in writes]
    senders = [other for other, peer in plan.roles.items() if name in peer.permissions.contact]
    text.append("\n\ncan write    " + (", ".join(writes) or "nothing (read-only)"))
    text.append("\ncan read     " + (", ".join(reads) or "only what it writes"))
    text.append("\nmessages to  " + (", ".join(role.permissions.contact) or "nobody"))
    text.append("\nhears from   " + (", ".join(senders) or "nobody"))
    reviewed_by = sorted({item.task.review.by for item in mine if item.task.review})
    reviews_for = [item.task.id for item in view.tasks if item.task.review and item.task.review.by == name]
    if reviewed_by:
        text.append("\nreviewed by  " + ", ".join(reviewed_by), "magenta")
    if reviews_for:
        text.append("\nreviews      " + ", ".join(reviews_for), "magenta")
    gates = [f"{item.task.id} → {', '.join(item.task.gate.may_rerun_from)}" for item in mine if item.task.gate]
    if gates:
        text.append("\nsends back   " + INDENT.join(gates), "magenta")
    text.append("\n\nTasks\n", "bold")
    for item in mine:
        symbol, color = TASK_STYLE[item.status]
        text.append(f"{symbol} {item.task.id}  ", color)
    if not mine:
        text.append("none yet" + ("; the coordinator may assign some" if any(item.task.role is None for item in view.tasks) else ""), "dim")
    return text


def render_project(view: RunView) -> Text:
    text = Text()
    if view.plan is None:
        if not plan_path(view.root).exists():
            text.append("No plan yet\n", "bold")
            text.append("Ask your coding agent to use the build-wheel skill to write .build_wheel/plan.json, or run build-wheel init.")
        else:
            text.append("The plan is invalid\n", "bold red")
            text.append(f"{view.error}\n\nPress e to edit .build_wheel/plan.json.")
        return text
    text.append("Plan check\n", "bold")
    found = {level: [message for each, message in view.findings if each == level] for level in ("error", "warning", "note")}
    for level, symbol, color in (("error", "✗ ", "red"), ("warning", "⚠ ", "yellow")):
        for message in found[level]:
            text.append(symbol, color).append(message + "\n")
    if not found["error"] and not found["warning"]:
        text.append("✓ no problems found\n", "green")
    notes = found["note"]
    if notes:
        text.append(f"· {len(notes)} note{'s' * (len(notes) != 1)} to confirm, below the brief\n", "cyan")
    text.append(f"\nAcceptance ({len(view.plan.acceptance)})\n", "bold")
    for number, check in enumerate(view.plan.acceptance, 1):
        text.append(f"{number:>2}. ", "dim")
        text.append(check + "\n")
    if view.plan.rules:
        text.append(f"\nYour rules ({len(view.plan.rules)})\n", "bold")
        for number, rule in enumerate(view.plan.rules, 1):
            text.append(f"{number:>2}. ", "dim")
            text.append(rule.text).append(f"  for {', '.join(rule.roles) or 'every role'}\n", "dim")
    if view.plan.need_to_know:
        text.append(f"\nWho is told what ({len(view.plan.need_to_know)}), besides the core\n", "bold")
        for number, fact in enumerate(view.plan.need_to_know, 1):
            text.append(f"{number:>2}. ", "dim")
            text.append(fact.text).append(f"  to {', '.join(fact.roles)}\n", "dim")
    text.append("\nBrief\n", "bold")
    text.append(view.plan.brief)
    if notes:
        text.append(f"\n\nNotes ({len(notes)})\n", "bold")
        for message in notes:
            text.append("· ", "cyan").append(message + "\n")
    return text


def render_task(view: RunView, task_id: str) -> Text:
    item = next(item for item in view.tasks if item.task.id == task_id)
    plan = view.plan
    symbol, color = TASK_STYLE[item.status]
    if item.task.role is None:
        text = Text()
        text.append(f"{item.task.id}  ", "bold")
        text.append(f"{symbol} {item.status}", color)
        text.append("\nno role yet: the coordinator picks one once its dependencies are done", "cyan")
        text.append("\nneeds        " + (", ".join(item.task.depends_on) or "nothing, can run first"))
        if item.error:
            text.append(f"\nneeds you    {item.error}", "red")
        text.append("\n\nPrompt\n", "bold")
        text.append(item.task.prompt)
        return text
    role = effective_role(plan.roles[item.task.role], item.task)
    text = Text()
    text.append(f"{item.task.id}  ", "bold")
    text.append(f"{symbol} {item.status}", color)
    elapsed = _task_time(view, item)
    if elapsed is not None:
        text.append(f" · {_duration(elapsed)}", color)
    if len(item.starts) > 1:
        text.append(f" · attempt {len(item.starts)}", "magenta")
    if item.dynamic:
        text.append("  added by the coordinator", "cyan")
    text.append(f"\n{_worker(item)} · {_runtime_line(view, item.task.role)}", "dim")
    outputs = _outputs(view, item) if item.starts else None
    text.append_text(_result(view, item, outputs))
    if faults := [fault for fault in view.faults if fault["status"] in ("blocking", "minor") and task_id in (fault["gate"], fault["task"])]:
        text.append("\n\nOpen findings", "bold")
        for fault in faults:
            text.append(f"\n{fault['id']} {fault['status']}", "red" if fault["status"] == "blocking" else "yellow")
            text.append(f" · {fault['gate']} → {fault['task'] or 'the work'}: {fault['fault']}")
    text.append("\n\nPlan", "bold")
    statuses = {other.task.id: other.status for other in view.tasks}
    waits, takes = Text(), []  # tasks it only waits for share a line; each one it takes files from has its own
    for source in dict.fromkeys((*item.task.depends_on, *item.task.inputs)):
        source_symbol, source_color = TASK_STYLE[statuses.get(source, "queued")]
        if names := item.task.inputs.get(source):
            takes.append(Text().append(f"{source_symbol} {source}", source_color).append(f": {', '.join(names)}"))
        else:
            waits.append(f"{source_symbol} {source}  ", source_color)
    text.append("\nneeds        ")
    text.append_text(Text(INDENT).join([waits, *takes] if waits else takes) if waits or takes else Text("nothing, can run first", "dim"))
    if item.status == "blocked" and not (view.proposal and view.proposal["gate"] == task_id):
        text.append(f"\nmanual files {manual_dir(item.task.role, task_id)}/")
    if item.task.outputs:
        text.append("\ndelivers     ")
        for number, (name, spec) in enumerate(item.task.outputs.items()):
            text.append(INDENT if number else "")
            if outputs:
                output_symbol, output_color, about = outputs.found[name]
                text.append(f"{output_symbol} ", output_color).append(f"{name}  ").append(about, "dim" if output_symbol == "✓" else output_color)
            else:
                text.append(name)
            text.append(f": {spec}")
    if item.task.review:
        text.append(f"\nreviewed by  {item.task.review.by}, until it passes", "magenta")
    if item.task.gate:
        approval = "a person approves" if item.task.gate.approve == "human" else "applied at once"
        text.append(f"\nsends back   to {', '.join(item.task.gate.may_rerun_from)} ({approval})", "magenta")
    if item.task.write:  # otherwise the same for every task of the role, which the Roles tab shows
        writes = role.permissions.write
        reads = [path for path in role.permissions.read if path not in writes]
        text.append("\ncan write    " + ", ".join(writes))
        text.append("\ncan read     " + (", ".join(reads) or "only what it writes"))
    text.append("\ncan message  ")
    for number, recipient in enumerate(role.permissions.contact):
        where = _reader(view, recipient, after=item.task.id)
        text.append(INDENT if number else "")
        text.append(recipient, "" if where else "grey42 strike")
        text.append(f" (read at {where})" if where else " (no later task sure to read it)", "dim" if where else "grey42")
    if not role.permissions.contact:
        text.append("nobody", "dim")
    inbox = _inbox(view, item)
    text.append(f"\ninbox        {len(inbox)} new message{'s' * (len(inbox) != 1)}")
    for sender, body in inbox:
        text.append(f"\n  {sender}: ", "blue").append(body)
    text.append("\n\nPrompt\n", "bold")
    text.append(item.task.prompt)
    return text


def _inbox(view: RunView, item: TaskView) -> list[tuple[str, str]]:
    """(sender, body) of the messages its next run will be the first to read, or its latest run was."""
    role = item.task.role
    if item.status in WAITING or not item.starts:
        return [(message.get("sender", ""), message.get("body", "")) for message in view.unread if message.get("recipient") == role]
    start, started, read = item.starts[-1], {}, 0.0  # read: when the role's last finished run started, and read all before it
    for event in view.events:
        if event["time"] >= start:
            break
        if event.get("role") == role and event["event"] == "task_started":
            started[event.get("task")] = event["time"]
        elif event.get("role") == role and event["event"] in ("task_completed", "task_blocked"):
            read = max(read, started.get(event.get("task"), 0))
    return [(event.get("role") or "", event["body"]) for event in view.events if event.get("recipient") == role and read < event["time"] <= start]


@dataclass
class Outputs:
    folder: str
    aside: bool  # a rerun moved the folder there
    found: dict[str, tuple[str, str, str]]  # name -> symbol, color, and its size or what's wrong


def _outputs(view: RunView, item: TaskView) -> Outputs:
    """What the latest attempt left of the declared outputs."""
    folder = out_dir(item.task.role, item.task.id)
    aside = False
    if item.status in WAITING and not (view.root / folder).exists():
        kept = {path.name.rpartition("-")[2]: path.name for path in (view.root / folder).parent.glob(f"{item.task.id}.before-iteration-*")}
        if latest := max((number for number in kept if number.isdigit()), key=int, default=None):
            folder, aside = folder.removesuffix(item.task.id) + kept[latest], True
    found = {}
    for name in item.task.outputs:
        try:
            found[name] = ("✓", "green", _size(view.root / folder / name))
        except FileNotFoundError:
            found[name] = ("✗", "red" if item.status == "done" else "grey50", "missing")
        except OSError:
            found[name] = ("?", "yellow", "unreadable")
    return Outputs(folder, aside, found)


MARKDOWN = re.compile(r"\*\*(?P<bold>.+?)\*\*|`(?P<code>[^`\n]+)`|\[(?P<label>[^\]\n]+)\]\((?P<target>[^)\n]+)\)|^#{1,6} (?P<heading>.+)$", re.M)


def _markdown(source: str) -> Text:
    """The Markdown agents write in reports: bold, code, links and headings. Lists and tables read well as written."""
    text, end = Text(), 0
    for match in MARKDOWN.finditer(source):
        text.append(source[end : match.start()])
        end = match.end()
        if strong := match["bold"] or match["heading"]:
            inner = _markdown(strong)
            inner.stylize("bold")
            text.append_text(inner)
        elif match["code"]:
            text.append(match["code"], "cyan")
        else:
            text.append(match["label"], "underline").append(f" ({match['target']})", "dim")
    return text.append(source[end:])


def _size(path: Path) -> str:
    if path.is_dir():
        # The screen refreshes every second; don't walk an entire results tree each time.
        count = sum(1 for _ in path.iterdir())
        return f"{count} item{'s' * (count != 1)}"
    size = float(path.stat().st_size)
    for unit in ("B", "KB", "MB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _result(view: RunView, item: TaskView, outputs: Outputs | None) -> Text:
    """Show the latest attempt, even while waiting for a rerun, until its new attempt starts."""
    task = item.task
    text = Text().append("\n\nResult", "bold")
    if outputs is None:
        return text.append("  not run yet", "dim")
    since = item.starts[-1]
    events = [event for event in view.events if event.get("task") == task.id and event["time"] >= since]
    text.append({"running": " · in progress", "queued": " · previous attempt"}.get(item.status, ""), "dim")
    if view.proposal and view.proposal.get("gate") == task.id:
        reason = view.proposal.get("reason", "")
        text.append(f"\nproposes     going back to {view.proposal.get('from')}: {reason} · a approves, n keeps the results", "yellow")
    elif item.error and item.status != "done":
        text.append(f"\n{'needs you' if item.status == 'blocked' else 'last error':<13}{item.error}", "red")
    for event in events:
        kind, detail = event.get("event"), event.get("detail", "")
        if kind == "user_reply":
            text.append(f"\nyou replied  {detail}", "cyan")
        elif kind == "rerun":
            text.append(f"\nsent back    {detail}", "magenta")
        elif kind == "rerun_rejected":
            text.append(f"\ndecision     {detail}", "magenta")
        elif kind == "task_completed" and task.gate and detail:
            text.append(f"\ngate         {detail}", "green")
        elif kind == "marker_rejected":
            text.append("\n⚠ Agent instruction dropped · see Activity", "yellow")
    if task.review and item.reviews:
        number, _, rest = item.reviews[-1].partition(": ")
        verdict = rest.partition(":")[0]
        outcome = "passed it" if verdict == "pass" else "asked for changes"
        text.append(f"\nreview       {task.review.by} {outcome} in {number}", "green" if verdict == "pass" else "magenta")
    if task.outputs:  # the plan below lists each one
        total = len(task.outputs)
        problems = [(name, *state) for name, state in outputs.found.items() if state[0] != "✓"]
        text.append("\ndelivered    ")
        if not problems:
            text.append(f"✓ all {total} outputs" if total > 1 else f"✓ {next(iter(task.outputs))}", "green")
        elif item.status == "running":
            text.append(f"{total - len(problems)} of {total} outputs so far")
        else:
            text.append(f"{total - len(problems)} of {total} outputs")
            for name, symbol, color, about in problems:
                text.append(f" · {symbol} {name} {about}", color)
        text.append(f"{INDENT}{'set aside for a rerun ' * outputs.aside}in {outputs.folder}/", "dim")

    report = view.root / report_file(task.id)
    body = ""
    try:
        if report.is_file() and report.stat().st_mtime >= since:
            lines = report.read_text(errors="replace").splitlines()
            body = "\n".join(line for line in lines if not line.lstrip().startswith("BUILD_WHEEL_")).strip()
    except OSError:
        text.append("\nReport unavailable", "yellow")
    if body:
        text.append("\n\nReport\n", "bold").append_text(_markdown(body))
    else:  # In progress, or a run from before reports were kept.
        notes = (event.get("detail", "") for event in reversed(events) if event.get("event") == "agent_text" and event.get("role") == task.role)
        note = next(notes, "")
        if note and not note.lstrip().startswith("BUILD_WHEEL_"):
            text.append("\n\nLast note · excerpt\n", "bold").append_text(_markdown(note))
    sent = (event for event in reversed(events) if event.get("event") == "message_sent")
    for number, event in enumerate(sent):
        text.append("\n\nsent         " if not number else INDENT)
        text.append(f"{event.get('role')} → {event['recipient']}: ", "blue")
        text.append(event.get("body", ""))
    if item.reviews:
        text.append("\n\nReview rounds", "bold")
        for detail in item.reviews:
            text.append(f"\n✎ {detail}", "green" if detail.split(": ")[1:2] == ["pass"] else "magenta")
    return text


def _stamped(event: dict, symbol: str, color: str, line: Text) -> Text:
    text = Text().append(time.strftime("%H:%M:%S  ", time.localtime(event.get("time", 0))), "dim")
    text.append(f"{symbol} ", color)
    return text.append_text(line)


def _event_line(view: RunView, event: dict) -> Text:
    kind = event.get("event", "")
    if kind == "message_sent":
        recipient = event["recipient"]
        line = Text().append(f"{event.get('role')} → {recipient}: ", "blue")
        line.append(event.get("body", ""))
        where = _reader(view, recipient, sent_at=event.get("time", 0))
        line.append(f"  (read at {where})" if where else "  (no reader)", "dim")
        return _stamped(event, "✉", "blue", line)
    symbol, color, template = EVENTS.get(kind, ("·", "", kind))
    fields = {key: event.get(key) or "" for key in ("role", "task", "detail")}
    if kind == "task_completed" and fields["detail"]:
        template += ": {detail}"
    if kind == "task_failed" and fields["detail"].startswith("escalated: "):
        symbol, color, template = "↗", "magenta", "{role} · {detail}"
    return _stamped(event, symbol, color, Text(template.format(**fields), color if color in ("red", "yellow") else ""))


def _day(event: dict) -> str:
    return f"{date.fromtimestamp(event['time']):%a %d %b}"


def _activity_line(view: RunView, selected: str, event: dict, calls: int = 1) -> Text:
    """_event_line without what the selection already says: an agent's step names its role only when it isn't the
    selected task's own, and on a role it names the task. `calls` folded into the row are led by the latest, `event`."""
    kind, role, task = event["event"], event.get("role") or "", event.get("task") or ""
    if not kind.startswith("agent_"):
        return _event_line(view, event)
    own = any(item.task.id == task == selected and item.task.role == role for item in view.tasks)
    who = task if selected.startswith(ROLE_KEY) else "" if own else role
    detail = (event.get("detail") or "").replace(f"{view.root}/", "")
    if role:
        detail = detail.replace(f"{cell(role)}/", "")
    symbol, color, _ = EVENTS.get(kind, ("·", "", ""))
    line = Text(f"{who} · " if who else "", color if color == "yellow" else "")
    line.append(f"{calls} calls, last: " if calls > 1 else "", "bold")
    line.append_text(_markdown(detail)) if kind == "agent_text" else line.append(detail)
    return _stamped(event, FOLDED if calls > 1 else symbol, color, line)


def render_calls(view: RunView, calls: tuple[int, ...]) -> Text:
    """The detail of a folded row; `calls` are newest first."""
    events = [view.events[index] for index in calls]
    text = Text().append(f"{len(events)} tool calls", "bold").append(f" by {events[0].get('role')} on {events[0].get('task')}")
    text.append("\n" + " to ".join(time.strftime("%H:%M:%S", time.localtime(event["time"])) for event in (events[-1], events[0])), "dim")
    tools = Counter((event.get("detail") or "?").split(maxsplit=1)[0] for event in events)
    text.append("\n\n" + " · ".join(f"{name} {count}" for name, count in tools.most_common()))
    text.append("\n\nLatest\n", "bold").append(events[0].get("detail") or "")
    return text.append("\n\nEnter lists them all.", "dim")


def activity_rows(view: RunView, selected: str) -> list[list[int]]:
    """activity_events, with an agent's consecutive tool calls of one day folded into one row; the newest ACTIVITY_LINES rows."""
    rows: list[list[int]] = []
    last = None
    for index in activity_events(view, selected):
        event = view.events[index]
        run = (event.get("role"), event.get("task"), date.fromtimestamp(event["time"])) if event["event"] == "agent_tool" else None
        if run and run == last:
            rows[-1].append(index)
        elif len(rows) == ACTIVITY_LINES:
            break
        else:
            rows.append([index])
        last = run
    return rows


def activity_events(view: RunView, selected: str) -> list[int]:
    """Indices of the events about the selection, newest first: a task's own, including the coordinator's decisions on
    it; a role's, with the messages it got; on the project row, the run's own and the coordinator's assignments."""
    tasks = {item.task.id for item in view.tasks}
    role = selected.removeprefix(ROLE_KEY) if selected.startswith(ROLE_KEY) else None
    found = []
    for index in reversed(range(len(view.events))):
        event = view.events[index]
        task = event.get("task")
        # The coordinator's CLI logs its decision under a synthetic task id.
        if task and event.get("role") == "coordinator" and task not in tasks and task.startswith(("decide-", "challenge-")):
            task = task.split("-", 1)[1]
        if role is not None:
            keep = role in (event.get("role"), event.get("recipient"))
        else:
            keep = task == selected if selected in tasks else task not in tasks or event["event"] == "task_steered"
        if keep:
            found.append(index)
    return found


FOLDED, UNFOLDED = "▸", "▾"


class ActivityTree(Tree[int | tuple[int, ...] | None]):
    """The selection's events, newest first, one line each; the detail pane shows the full highlighted event.

    A node holds its event's index, the indices of the tool calls folded into it, or None for a line between days."""

    ICON_NODE = ICON_NODE_EXPANDED = ""  # the label has the mark, so folded and single rows line up

    def render_label(self, node, base_style, style) -> Text:
        # A cursor nobody is using would grey out the top row, which is the one that most needs its colour.
        label = super().render_label(node, base_style, style if self.has_focus else Style())
        if node.allow_expand and node.is_expanded:
            label.plain = label.plain.replace(FOLDED, UNFOLDED, 1)
        indent = 0 if node.parent in (None, self.root) else self.guide_depth
        label.truncate(max(1, self.size.width - 2 - indent), overflow="ellipsis")
        return label


def initial_selection(view: RunView) -> str:
    for status in ("running", "deciding", "blocked", "failed"):
        found = next((item.task.id for item in view.tasks if item.status == status), None)
        if found:
            return found
    return "project"


MODAL_CSS = """
#runtime { width: 72; height: auto; padding: 0 1; border: round $accent; border-title-style: bold; background: $surface; }
#runtime Label { margin-top: 1; text-style: bold; }
#runtime OptionList { height: auto; max-height: 12; }
#runtime .hint { color: $text-muted; margin-top: 1; }
"""


@functools.cache
def _pi_models() -> list[tuple[str, str]]:
    # shortcut: read once per TUI, so models added to pi meanwhile need a restart; reread on each open if that bites
    return pi_models()


def _choice(entry: dict[str, str], unset: str) -> str:
    return (entry.get("model") or unset) + (f" · thinking {entry['thinking']}" if entry.get("thinking") else "")


class ModelScreen(ModalScreen[tuple[str | None, str | None, bool] | None]):
    """Pick a model from pi's list, or type one, then a thinking level. Enter moves on, and saves on the last list.

    Returns (model, thinking, for this project only). A None model clears the choice; None alone cancels.
    `here` None asks nothing about where to save; otherwise it preselects this project.
    """

    DEFAULT_CSS = "ModelScreen { align: center middle; }" + MODAL_CSS
    BINDINGS = (("escape", "dismiss", "Cancel"),)

    def __init__(self, title: str, cli: str, model: str | None, thinking: str | None, here: bool | None = None):
        super().__init__()
        self.title_text, self.cli, self.model, self.thinking, self.here = title, cli, model, thinking or "default", here
        self.candidates = _pi_models() if cli == "pi" else []
        if model and model not in dict(self.candidates):
            self.candidates = [(model, "current"), *self.candidates]
        self.shown: list[str | None] = []  # the model of each row of the model list; None is the default

    def compose(self) -> ComposeResult:
        with Vertical(id="runtime"):
            yield Label("Model")
            if self.candidates:
                yield Input(placeholder="type to filter pi's models, or a model id")
                yield OptionList(id="models")
            else:
                yield Input(self.model or "", placeholder="model id; empty clears this choice")
            yield Label("Thinking")
            yield OptionList("default", *THINKING[self.cli], id="thinking")
            if self.here is not None:
                yield Label("Save for")
                yield OptionList("this project and future plans", "this project only", id="scope")
            yield Static("Type to filter · Enter next · Tab moves · Esc cancels\nRun build-wheel check after edits before starting or resuming.", classes="hint")

    def on_mount(self) -> None:
        self.query_one("#runtime").border_title = self.title_text
        thinking = self.query_one("#thinking", OptionList)
        thinking.highlighted = next((i for i in range(thinking.option_count) if thinking.get_option_at_index(i).prompt == self.thinking), 0)
        if self.here is not None:
            self.query_one("#scope", OptionList).highlighted = int(self.here)
        if self.candidates:
            self._fill("")
            self.query_one("#models", OptionList).highlighted = self.shown.index(self.model) if self.model in self.shown else 0
        self.query_one(Input).focus()

    def _fill(self, text: str) -> None:
        """The default, pi's models that contain every typed word, then the typed id when it isn't one of pi's."""
        words = text.lower().split()
        found = [(model, about) for model, about in self.candidates if all(word in model.lower() for word in words)]
        typed = [(text.strip(), "as typed")] if text.strip() and text.strip() not in dict(self.candidates) else []
        rows = [(None, "clear"), *found, *typed]
        self.shown = [model for model, _ in rows]
        options = self.query_one("#models", OptionList)
        options.clear_options()
        options.add_options([Text.assemble(model or "clear", (f"  {about}" if model else "  remove this choice", "dim")) for model, about in rows])
        options.highlighted = 1 if len(rows) > 1 and words else 0

    def on_input_changed(self, event: Input.Changed) -> None:
        if self.candidates:
            self._fill(event.value)

    def on_input_submitted(self) -> None:
        self.query_one("#models" if self.candidates else "#thinking", OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        following = {"models": "#thinking", "thinking": "#scope" if self.here is not None else None}.get(event.option_list.id)
        if following:
            self.query_one(following, OptionList).focus()
            return
        if self.candidates:
            model = self.shown[self.query_one("#models", OptionList).highlighted or 0]
        else:
            model = self.query_one(Input).value.strip() or None
        thinking = self.query_one("#thinking", OptionList)
        level = thinking.get_option_at_index(thinking.highlighted or 0).prompt
        here = self.here is None or self.query_one("#scope", OptionList).highlighted == 1
        self.dismiss((model, None if level == "default" else level, here))


class RoleModelScreen(ModalScreen[str | None]):
    """A pi role's model: one of the model types, or a model of its own. Returns the type, "own", or None when cancelled."""

    DEFAULT_CSS = "RoleModelScreen { align: center middle; }" + MODAL_CSS
    BINDINGS = (("escape", "dismiss", "Cancel"),)

    def __init__(self, view: RunView, role: str):
        super().__init__()
        plan, self.role = view.plan, role
        own = plan.role_runtime.get(role, {})
        self.rows = [(tier.title(), _choice(plan.tiers.get(tier, {}), plan.default_model or "model required")) for tier in TIERS]
        self.rows.append(("Own model", _choice(own, "pick one…") if own.get("model") else "pick one…"))
        self.current = len(TIERS) if own.get("model") else TIERS.index(plan.roles[role].tier) if plan.roles[role].tier else 0

    def compose(self) -> ComposeResult:
        with Vertical(id="runtime"):
            yield OptionList(*(Text.assemble(f"{name:<12}", (choice, "dim")) for name, choice in self.rows))
            yield Static("Enter picks · Esc cancels · m on the project row sets each type's model", classes="hint")

    def on_mount(self) -> None:
        self.query_one("#runtime").border_title = f"{self.role} · model"
        self.query_one(OptionList).highlighted = self.current

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(TIERS[event.option_index] if event.option_index < len(TIERS) else "own")


class TiersScreen(ModalScreen[None]):
    """Set a model in this plan, optionally also as a default for future plans."""

    DEFAULT_CSS = "TiersScreen { align: center middle; }" + MODAL_CSS
    BINDINGS = (("escape", "dismiss", "Close"),)

    def __init__(self, root: Path):
        super().__init__()
        self.root = root

    def compose(self) -> ComposeResult:
        with Vertical(id="runtime"):
            yield OptionList()
            yield Static(
                "Enter picks a model · Esc closes\nSmart: planning, important or hard work · Fast: routine work · "
                "Alternative: independent reviews · Dirty: plan auditor",
                classes="hint",
            )

    def on_mount(self) -> None:
        self.query_one("#runtime").border_title = "Model types"
        self._fill()

    def _fill(self) -> None:
        plan = load_plan(plan_path(self.root))
        options = self.query_one(OptionList)
        highlighted = options.highlighted or 0
        options.clear_options()
        for tier in TIERS:
            entry = plan.tiers.get(tier, {})
            hint = " · plan-auditor" if tier == "dirty" else ""
            options.add_option(Text.assemble(f"{tier.title():<12}", _choice(entry, "not chosen"), (hint, "dim")))
        options.highlighted = highlighted

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        tier = TIERS[event.option_index]
        plan = load_plan(plan_path(self.root))
        cli = plan.default_cli if tier == "dirty" else "pi"
        if cli not in THINKING:
            self.app.notify(f"Unsupported plan auditor CLI: {cli}", severity="error")
            return
        entry = plan.tiers.get(tier, {})
        if not entry and cli == "pi":
            try:
                entry = load_models().get(tier, {})
            except (PlanError, OSError):
                pass  # global defaults are suggestions only
        scope = tier in plan.tiers if cli == "pi" else None
        screen = ModelScreen(f"{tier.title()} · {cli}", cli, entry.get("model"), entry.get("thinking"), here=scope)
        self.app.push_screen(screen, lambda result: self._save(tier, result))

    def _save(self, tier: str, result: tuple[str | None, str | None, bool] | None) -> None:
        if result is None:
            return
        model, thinking, here = result
        try:
            set_tier_model(self.root, tier, model, thinking)
            if not here:
                set_tier_model(None, tier, model, thinking)
        except (OSError, ValueError) as exc:  # PlanError and bad JSON are ValueErrors
            self.app.notify(str(exc), severity="error")
            return
        self._fill()


class HelpScreen(ModalScreen[None]):
    """What the symbols and keys mean."""

    DEFAULT_CSS = """
    HelpScreen { align: center middle; }
    #help { width: 76; height: auto; max-height: 90%; padding: 0 1; border: round $accent; border-title-style: bold; background: $surface; }
    """
    BINDINGS = (("escape,question_mark", "dismiss", "Close"),)

    def compose(self) -> ComposeResult:
        text = Text("Tasks\n", "bold")
        meanings = {"deciding": "the coordinator decides how it goes on", "blocked": "waits for you", "queued": "still to run, or to run again"}
        for status, (symbol, color) in TASK_STYLE.items():
            text.append(f"  {symbol}  ", color).append(status + (f": {meanings[status]}" if status in meanings else "") + "\n", "not bold")
        for symbol, meaning in (
            ("↻2", "it ran again twice"),
            ("✎1", "one review round in its latest run"),
            ("↑ ↓", "the selected task needs it · it needs the selected task"),
        ):
            text.append(f"  {symbol:<5}", "not bold magenta").append(meaning + "\n", "not bold")
        text.append("\nActivity\n")
        text.append(f"  {FOLDED}    ", "not bold cyan").append("tool calls in a row; Enter lists them\n", "not bold")
        text.append("  › · ! ✉  ", "not bold cyan").append("tool call · note · error · message\n", "not bold")
        text.append("\nKeys (the footer shows those that work now)\n")
        keys: dict[str, list[str]] = {}
        for key, _, does in BuildWheelApp.BINDINGS:
            keys.setdefault({"escape": "Esc", "question_mark": "?"}.get(key, key), []).append(does)
        for key, does in {"↑↓": ["Move"], "Tab": ["Next pane"], **keys}.items():
            text.append(f"  {key:<5}", "not bold cyan").append(" / ".join(does) + "\n", "not bold")
        yield VerticalScroll(Static(text), id="help")

    def on_mount(self) -> None:
        box = self.query_one("#help")
        box.border_title, box.border_subtitle = "Help", "↑↓ scroll · Esc closes"


class ReplyScreen(ModalScreen[str | None]):
    """A reply to a blocked task, or a live command to the coordinator when no task is specified."""

    DEFAULT_CSS = """
    ReplyScreen { align: center middle; }
    #reply { width: 80; height: auto; padding: 0 1; border: round $accent; border-title-style: bold; background: $surface; }
    #reply .question { color: $error; margin: 1 0; }
    #reply .hint { color: $text-muted; margin-top: 1; }
    """
    BINDINGS = (("escape", "dismiss", "Cancel"),)

    def __init__(self, task: str | None = None, question: str = "", talk: str = ""):
        super().__init__()
        self.task_id, self.question, self.talk = task, question, talk

    def compose(self) -> ComposeResult:
        with Vertical(id="reply"):
            if self.task_id is None:
                yield Input(placeholder="What should the coordinator do? Name any specific tasks.")
                yield Static("Enter sends · Esc cancels · The coordinator may interrupt running tools. See project Activity.", classes="hint")
                return
            yield Static(f"Needs: {self.question}", classes="question")
            yield Input(placeholder="your answer, or empty once you have done what it needs")
            yield Static(
                "Enter sends it · Esc cancels\n"
                "The coordinator that asked decides how the task goes on; its worker reads your reply but not the question above, so say it in full."
                + (f"\nTo talk it through with the coordinator instead, run in another terminal:\n{self.talk}" if self.talk else ""),
                classes="hint",
            )

    def on_mount(self) -> None:
        self.query_one("#reply").border_title = f"Reply to {self.task_id}" if self.task_id else "Command the coordinator"

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())


class BuildWheelApp(App[None]):
    TITLE = "build_wheel"
    CSS = """
    #status { height: 1; padding: 0 1; background: $panel; text-wrap: nowrap; text-overflow: ellipsis; }
    #attention { height: auto; max-height: 25%; padding: 0 1; border-left: thick $error; background: $surface; }
    #main { height: 1fr; }
    #sidebar { width: auto; max-width: 50%; }
    #tasks { width: auto; max-width: 100%; height: 1fr; }
    #detail { width: 1fr; padding: 0 1; }
    #activity { height: auto; max-height: 10; padding: 0 1; }
    #activity.short { max-height: 5; }
    #activity:focus { max-height: 50%; border: round $accent; }
    #activity.short:focus { max-height: 30%; }
    #tasks, #detail, #activity {
        border: round $primary-darken-1;
        border-title-color: $accent;
        border-title-style: bold;
    }
    #tasks:focus { border: round $accent; }
    """
    # Each key has one visible meaning at a time; check_action picks it from the run status.
    BINDINGS = [
        ("s", "start", "Start run"),
        ("s", "resume", "Continue run"),
        ("x", "stop", "Stop"),  # the confirmation says it waits for the running tasks
        ("a", "approve", "Approve going back"),
        ("n", "reject", "Keep the results"),
        ("c", "steer", "Coordinator"),
        ("t", "reply", "Reply"),
        ("e", "edit", "Edit plan"),
        ("m", "runtime", "Model"),
        ("l", "activity", "Activity"),
        ("escape", "back", "Back to list"),
        ("question_mark", "help", "Help"),
        ("q", "leave", "Quit"),
        ("q", "leave_running", "Quit (run keeps going)"),
    ]

    def __init__(self, root: Path):
        super().__init__()
        self.root = root
        self.event_log = EventLog(RunStore(root).activity.path)
        self.view = load_view(root, log=self.event_log)
        self.selected = initial_selection(self.view)
        running = _running(self.view)
        self.follow = running is not None and self.selected == running.task.id
        self.roles_page = False
        self._armed: tuple[str, float] | None = None
        self._row_keys: list[str] = []
        self._columns: list = []
        self._activity: tuple[str, list[list[int]]] | None = None  # what the activity pane shows: the selection and its rows
        self._activity_basis: tuple | None = None  # what those rows were made from
        self._shown: dict[str, Text] = {}
        self._keys: list[bool | None] = []
        self._files: dict[str, tuple[int, int]] = {}
        self._blocked = self._blocked_ids()  # already blocked when the screen opened: shown, not announced

    def compose(self) -> ComposeResult:
        yield Static(id="status")
        yield VerticalScroll(Static(id="attention-body"), id="attention", can_focus=False)
        with Horizontal(id="main"):
            with Vertical(id="sidebar"):
                yield Tabs(Tab("Tasks", id="tasks-tab"), Tab("Roles", id="roles-tab"))
                yield DataTable(id="tasks", cursor_type="row")
            yield VerticalScroll(Static(id="detail-body"), id="detail")
        yield ActivityTree("activity", id="activity")
        yield Footer(show_command_palette=False)

    def on_mount(self) -> None:
        activity = self.query_one(ActivityTree)
        activity.show_root = False
        self.refresh_view()
        self.query_one(DataTable).focus()
        self.set_interval(1.0, self._tick)

    def _tick(self) -> None:
        """Refresh each second while the run goes on, for its clocks; otherwise once a file the screen is drawn from changed."""
        if not self.is_mounted or isinstance(self.screen, ModalScreen):
            return  # see refresh_view; the change is still new once the dialog closes
        files = _file_times(self.root)
        if files != self._files or self.view.status == "running":
            self._files = files
            self.refresh_view()

    def refresh_view(self) -> None:
        if isinstance(self.screen, ModalScreen):
            return  # queries reach only the dialog; the screen catches up once it closes
        self.view = load_view(self.root, log=self.event_log)
        self.query_one("#roles-tab").disabled = self.view.plan is None
        running = _running(self.view)
        if self.follow and running:
            self.selected = running.task.id
        self._fill_table()
        self._show("#status", render_header(self.view))
        self._render_selection()
        self._refresh_keys()
        blocked = self._blocked_ids()
        for task in sorted(blocked - self._blocked):
            self.notify(f"{task} needs you · t to reply", severity="warning", timeout=10)
            self.bell()
        self._blocked = blocked

    def _refresh_keys(self) -> None:
        """Rebuild the footer when the keys that work have changed; Textual doesn't compare."""
        keys = [self.check_action(action, ()) for _, action, _ in self.BINDINGS]
        if keys != self._keys:
            self._keys = keys
            self.refresh_bindings()

    def _show(self, selector: str, text: Text) -> None:
        """Update a text only when it changed: every update lays the screen out again, and the screen refreshes each second."""
        if self._shown.get(selector) != text:
            self._shown[selector] = text
            self.query_one(selector, Static).update(text)

    def _fill_table(self) -> None:
        """The run order or the roles; the run order marks what the selected task waits for and what waits for it."""
        rows = role_rows(self.view) if self.roles_page else task_rows(self.view, self.selected)
        keys = [key for key, _ in rows]
        table = self.query_one(DataTable)
        table.border_title = "↑ needs · ↓ needed by" if not self.roles_page and self.selected != "project" else ""
        names = ROLE_COLUMNS if self.roles_page else TASK_COLUMNS
        if keys != self._row_keys or len(names) != len(self._columns):
            table.clear(columns=True)
            widths = {"mark": 1, "number": len(str(len(self.view.tasks))) + 1, "time": 12}
            self._columns = [
                table.add_column(Text(label, justify="right" if name in ("number", "time") else "left"), key=name, width=widths.get(name))
                for name, label in names.items()
            ]
            for key, cells in rows:
                table.add_row(*cells, key=key)
            self._row_keys = keys
        else:
            for key, cells in rows:
                for column, new in zip(self._columns, cells, strict=True):
                    old = table.get_cell(key, column)
                    if (old, old.style) != (new, new.style):  # Text compares without its base style
                        table.update_cell(key, column, new)
        if self.selected not in keys:
            self.selected = "project"
        if table.cursor_row != keys.index(self.selected):
            table.move_cursor(row=keys.index(self.selected))

    def _blocked_ids(self) -> set[str]:
        """Tasks waiting for a person's reply; a proposed rerun waits for approve or reject instead."""
        if self.view.status == "state unreadable":
            return set()  # a reply is checked against the state
        gate = self.view.proposal["gate"] if self.view.proposal else None
        return {item.task.id for item in self.view.tasks if item.status == "blocked" and item.task.id != gate}

    def _reply_target(self) -> str | None:
        """The selected task if it's blocked, else the first blocked one in run order."""
        blocked = self._blocked_ids()
        return self.selected if self.selected in blocked else next((item.task.id for item in self.view.tasks if item.task.id in blocked), None)

    def _render_selection(self) -> None:
        if self._activity and self._activity[0] != self.selected:
            self.query_one("#detail").scroll_home(animate=False)
        attention = render_attention(self.view, self._reply_target())
        self.query_one("#attention").display = bool(attention)
        self._show("#attention-body", attention)
        self.query_one(ActivityTree).set_class(bool(attention), "short")  # so both fit a small terminal
        self._render_activity()
        self._render_detail()

    def _highlighted(self) -> tuple[int, ...]:
        """The highlighted event, or the tool calls folded into the row, newest first."""
        tree = self.query_one(ActivityTree)
        data = tree.cursor_node.data if tree.has_focus and tree.cursor_node else None
        indices = () if data is None else data if isinstance(data, tuple) else (data,)
        return indices if all(index < len(self.view.events) for index in indices) else ()

    def _selected_role(self) -> str | None:
        if isinstance(self.focused, ActivityTree):
            highlighted = self._highlighted()
            return self.view.events[highlighted[0]].get("role") if highlighted else None
        if self.selected.startswith(ROLE_KEY):
            return self.selected.removeprefix(ROLE_KEY)
        return next((item.task.role for item in self.view.tasks if item.task.id == self.selected), None)

    def _render_detail(self) -> None:
        detail = self.query_one("#detail")
        if highlighted := self._highlighted():
            event = self.view.events[highlighted[0]]
            detail.border_title = f"Event · {_day(event)}"
            body = render_calls(self.view, highlighted) if len(highlighted) > 1 else _event_line(self.view, event)
        elif self.selected.startswith(ROLE_KEY) and self.view.plan:
            detail.border_title = "Role"
            body = render_role(self.view, self.selected.removeprefix(ROLE_KEY))
        elif any(item.task.id == self.selected for item in self.view.tasks):
            detail.border_title = "Task"
            body = render_task(self.view, self.selected)
        else:
            detail.border_title = "Project"
            body = render_project(self.view)
        self._show("#detail-body", body)

    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted) -> None:
        if event.control.has_focus:
            self.query_one("#detail").scroll_home(animate=False)
            self._render_detail()
            self._refresh_keys()

    def on_descendant_focus(self, event: DescendantFocus) -> None:
        if isinstance(event.widget, ActivityTree):
            self.query_one("#detail").scroll_home(animate=False)
            self._render_detail()
            self._refresh_keys()

    def on_descendant_blur(self, event: DescendantBlur) -> None:
        if isinstance(event.widget, ActivityTree) and self.is_mounted:
            self._render_detail()
            self._refresh_keys()

    def _render_activity(self) -> None:
        """The events of what's selected on the left. Keep the user's place while reading; otherwise show the newest."""
        view, events = self.view, self.view.events
        basis = (self.selected, len(events), view.unreadable, view.status, len(view.tasks))
        if basis == self._activity_basis:
            return
        self._activity_basis = basis
        tree = self.query_one(ActivityTree)
        rows = activity_rows(view, self.selected)
        name = self.selected.removeprefix(ROLE_KEY) if self.selected != "project" else "run"
        count = sum(map(len, rows))
        summary = f"latest {count} events" if len(rows) == ACTIVITY_LINES else f"{count} event{'s' * (count != 1)}"
        if rows and date.fromtimestamp(events[rows[0][0]]["time"]) != date.today():
            summary += f" · newest {_day(events[rows[0][0]])}"
        if bad := view.unreadable:
            summary += f" · {bad} unreadable line{'s' * (bad != 1)} in the log"
        tree.border_title = f"Activity · {name} · {summary}"
        if (self.selected, rows) == self._activity:
            return
        same = self._activity is not None and self._activity[0] == self.selected
        self._activity = (self.selected, rows)
        # New calls join a folded row at its newest end, so its oldest call identifies it.
        unfolded = {node.data[-1] for node in tree.root.children if isinstance(node.data, tuple) and node.is_expanded} if same else set()
        cursor = tree.cursor_node.data if tree.has_focus and tree.cursor_node else None
        place = None
        tree.move_cursor(None)
        tree.clear()
        day = None
        for row in rows:
            newest = events[row[0]]
            if day not in (None, _day(newest)):
                tree.root.add_leaf(Text(f"── {_day(newest)} ──", "dim"), None)
            day = _day(newest)
            label = _activity_line(view, self.selected, newest, len(row))
            if len(row) == 1:
                node = tree.root.add_leaf(label, row[0])
                place = node if cursor == row[0] else place
                continue
            node = tree.root.add(label, tuple(row))
            if isinstance(cursor, tuple) and cursor[-1] == row[-1]:
                place = node
            if row[-1] in unfolded or cursor in row:  # also when the call being read has just been folded in
                self._list_calls(node)
                node.expand()
                place = next((child for child in node.children if child.data == cursor), place)
        if not rows:
            hint = "Nothing yet. Press s to start the run." if view.status == "not started" else "Nothing here yet."
            tree.root.add_leaf(Text(hint, "dim"), None)
        tree.call_after_refresh(tree.move_cursor, place or tree.root.children[0])

    def _list_calls(self, node: TreeNode) -> None:
        """Fill a folded row when it first opens; a task can have thousands of calls nobody looks at."""
        if isinstance(node.data, tuple) and not node.children:
            for index in node.data:
                node.add_leaf(_activity_line(self.view, self.selected, self.view.events[index]), index)

    def on_tree_node_expanded(self, event: Tree.NodeExpanded) -> None:
        self._list_calls(event.node)

    def action_activity(self) -> None:
        self.query_one(ActivityTree).focus()

    def action_back(self) -> None:
        tree = self.query_one(ActivityTree)
        tree.move_cursor(tree.root.children[0])
        self.query_one(DataTable).focus()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        table = event.data_table
        # Refilling the table moves its cursor too; only where it rests now counts, and only on this screen.
        if table.screen is not self.screen or event.cursor_row != table.cursor_row or event.row_key.value == self.selected:
            return
        self.selected = event.row_key.value
        running = _running(self.view)
        self.follow = running is not None and self.selected == running.task.id
        self._fill_table()  # the marks around the selected task
        self._render_selection()
        self._refresh_keys()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Textual 8: True shows the key, None greys it out, False hides it."""
        if isinstance(self.screen, ModalScreen) and any(action == binding[1] for binding in self.BINDINGS):
            return False  # a key typed in a dialog must not start, stop or quit the run
        status = self.view.status
        running = status == "running"
        if action in ("start", "resume"):
            # A run blocked on a proposal needs a decision, not a plain continue.
            resumable = status in ("stopped", "failed", "runner exited") or (status == "blocked" and not self.view.proposal)
            if action == "start" and status != "not started" or action == "resume" and not resumable:
                return False
            return True if self.view.plan and not any(level == "error" for level, _ in self.view.findings) else None
        return {
            "stop": running and not self.view.stop_requested,
            "approve": bool(self.view.proposal),
            "reject": bool(self.view.proposal),
            "steer": running and not self.view.stop_requested and bool(self.view.plan and "coordinator" in self.view.plan.roles),
            "reply": self._reply_target() is not None,
            "edit": not running and plan_path(self.root).exists(),
            "runtime": self._runtime_role() is not None,
            "activity": bool(self.view.events) and not isinstance(self.focused, ActivityTree),
            "back": isinstance(self.focused, ActivityTree),
            "leave": not running,
            "leave_running": running,
        }.get(action, True)

    def _confirmed(self, action: str, prompt: str) -> bool:
        """Starting and stopping cost agent time, so they take the key twice."""
        now = time.monotonic()
        if self._armed and self._armed[0] == action and now - self._armed[1] < CONFIRM_SECONDS:
            self._armed = None
            return True
        self._armed = (action, now)
        self.notify(prompt, timeout=CONFIRM_SECONDS)
        return False

    def _launch(self) -> None:
        try:
            run_id, _ = launch(self.root)
        except ACTION_ERRORS as exc:
            self.notify(str(exc), severity="error")
            return
        self.follow = True
        self.notify(f"Run {run_id} started")
        self.refresh_view()

    def action_start(self) -> None:
        if self._confirmed("start", "Press s again to start the run"):
            self._launch()

    def action_resume(self) -> None:
        if self._confirmed("resume", "Press s again to continue the run"):
            self._launch()

    def action_stop(self) -> None:
        if self._confirmed("stop", "Press x again to stop after the running tasks"):
            RunStore(self.root).request_stop()
            self.refresh_view()

    def _decide(self, decision: str) -> None:
        try:
            self.notify(decide(self.root, decision))
        except ACTION_ERRORS as exc:
            self.notify(str(exc), severity="error")
        self.refresh_view()

    def action_approve(self) -> None:
        if self._confirmed("approve", "Press a again to go back and rerun"):
            self._decide("approve")

    def action_reject(self) -> None:
        if self._confirmed("reject", "Press n again to keep the results and go on"):
            self._decide("reject")

    def action_steer(self) -> None:
        def send(text: str | None) -> None:
            if text:
                try:
                    self.notify(steer(self.root, text))
                except ACTION_ERRORS as exc:
                    self.notify(str(exc), severity="error")

        self.push_screen(ReplyScreen(), send)

    def action_reply(self) -> None:
        """Open the coordinator session that asked, in a Rex float pane; elsewhere, or for other CLIs, ask for a typed reply."""
        task = self._reply_target()
        if task is None:
            return
        item = next(item for item in self.view.tasks if item.task.id == task)
        runtime = self.view.plan.role_runtime.get("coordinator", {})
        asked = task in self.view.asked or item.task.role == "coordinator"
        talk = asked and (runtime.get("cli") or self.view.plan.default_cli) == "pi"
        if talk and os.environ.get("REX_BLOCK") and shutil.which("rex") and self._open_session_pane(task):
            return
        hint = f"build-wheel attach {shlex.quote(str(self.root))} {shlex.quote(task)}" if talk else ""
        self.push_screen(ReplyScreen(task, item.error, hint), lambda answer: self._send_reply(task, answer))

    def _open_session_pane(self, task: str) -> bool:
        """A float pane over this window running build-wheel attach; closing it is safe at any point."""
        command = [sys.executable, "-m", "build_wheel.cli", "attach", str(self.root), task]
        # PATH alone, for pi and node: Rex saves a pane's env with it, so nothing secret goes there
        options = {"command": command, "cwd": str(self.root), "env": {"PATH": os.environ.get("PATH", "")}}
        layout = {"block": {"flavor": "com.superlogical.terminal.shell", "label": f"answer {task}", "options": options}}
        payload = {"bounds": [0.08, 0.08, 0.84, 0.84], "focus": True, "layout": layout}
        try:
            result = subprocess.run(
                ["rex", "api", "call", "-s", os.environ["REX_BLOCK"], "session.new_layer", "-"],
                input=json.dumps(payload), capture_output=True, text=True, timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.notify(f"Rex pane failed: {exc}", severity="error")
            return False
        if result.returncode:
            self.notify(f"Rex pane failed: {(result.stderr or result.stdout).strip()}", severity="error")
            return False
        self.notify(f"{task}: talk with the coordinator in the pane; close it when done")
        return True

    def _send_reply(self, task: str, answer: str | None) -> None:
        if answer is None:
            return
        try:
            self.notify(reply(self.root, task, answer))
        except ACTION_ERRORS as exc:
            self.notify(str(exc), severity="error")
        self.refresh_view()

    def on_tabs_tab_activated(self, event: Tabs.TabActivated) -> None:
        roles = event.tab.id == "roles-tab"
        if roles == self.roles_page:
            return  # The initial Tasks activation must keep the running task selected.
        self.roles_page, self.follow = roles, False
        self.selected = "project"
        self.refresh_view()
        self.query_one(DataTable).focus()

    def action_edit(self) -> None:
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
        problem = None
        with self.suspend():
            try:
                subprocess.run([*shlex.split(editor), str(plan_path(self.root))])
            except (OSError, ValueError) as exc:  # not installed, or a stray quote in the variable
                problem = exc
        if problem:
            self.notify(f"Can't open the editor {editor!r}: {problem}. Set VISUAL or EDITOR.", severity="error")
        self.refresh_view()

    def action_help(self) -> None:
        self.push_screen(HelpScreen())

    def _runtime_role(self) -> str | None:
        """What `m` sets up: "project" for the model types on the project row, else the role selected or highlighted,
        when build_wheel knows how to pass its CLI a model."""
        plan, role = self.view.plan, self._selected_role()
        if plan is not None and self.selected == "project" and not isinstance(self.focused, ActivityTree):
            return "project"
        if plan is None or role not in plan.roles:
            return None
        return role if plan.runtime_for(role)["cli"] in THINKING else None

    def action_runtime(self) -> None:
        role = self._runtime_role()
        if role == "project":
            self.push_screen(TiersScreen(self.root), lambda _: self.refresh_view())
        elif role is not None and self.view.plan.runtime_for(role)["cli"] == "pi":
            self.push_screen(RoleModelScreen(self.view, role), lambda choice: self._set_tier(role, choice))
        elif role is not None:
            self._pick_own(role)

    def _set_tier(self, role: str, choice: str | None) -> None:
        if choice == "own":
            self._pick_own(role)
        elif choice is not None:
            self._save_model(lambda: set_role_tier(self.root, role, choice), f"{role}: {choice}")

    def _pick_own(self, role: str) -> None:
        """A model of the role's own, over its model type."""
        cli, own = self.view.plan.runtime_for(role)["cli"], self.view.plan.role_runtime.get(role, {})
        screen = ModelScreen(f"{role} · own model · {cli}", cli, own.get("model"), own.get("thinking"))
        self.push_screen(screen, lambda result: self._save_own(role, result))

    def _save_own(self, role: str, result: tuple[str | None, str | None, bool] | None) -> None:
        if result is not None:
            model, thinking, _ = result
            done = f"{role}: {_choice({'model': model, 'thinking': thinking}, 'its model type')}"
            self._save_model(lambda: set_role_runtime(self.root, role, model, thinking), done)

    def _save_model(self, save: Callable[[], None], done: str) -> None:
        try:
            save()
        except (OSError, ValueError) as exc:  # PlanError and bad JSON are ValueErrors
            self.notify(str(exc), severity="error")
            return
        self.notify(done)
        self.refresh_view()

    def action_leave(self) -> None:
        self.exit()

    def action_leave_running(self) -> None:
        self.exit()


def run_tui(root: Path) -> None:
    BuildWheelApp(root).run()
