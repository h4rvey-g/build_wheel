"""One screen to review a plan, start the run, and watch it: run order or roles | details | activity."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import DataTable, Footer, Static, Tree

from .activity import RunStore
from .cli import LaunchError, decide, launch
from .models import Plan, PlanError, Task, ancestors, effective_role, run_order
from .plan import check_plan, load_plan, plan_path

TASK_STYLE = {
    "done": ("✓", "green"),
    "running": ("●", "yellow"),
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
    "task_blocked": ("⊘", "red", "{role} is blocked on {task}, needs: {detail}"),
    "marker_rejected": ("⚠", "yellow", "{role} line dropped in {task}: {detail}"),
    "task_created": ("+", "cyan", "{task} added for {role} {detail}"),
    "task_assigned": ("→", "cyan", "{task} assigned to {role} {detail}"),
    "review_round": ("⟲", "magenta", "{role} reviewed {task}, {detail}"),
    "rerun": ("↺", "magenta", "{task} sent the work back, {detail}"),
    "rerun_rejected": ("■", "", "{task}: a person {detail}"),
    "task_superseded": ("⊖", "", "{task} result dropped: {detail}"),
    "recovery_retry": ("↻", "magenta", "recovery retries {task}"),
    "recovery_stopped": ("■", "red", "recovery stopped the run at {task}"),
    "recovery_failed": ("✗", "red", "recovery failed on {task}: {detail}"),
    "collaboration_limit": ("⚠", "yellow", "{role} reached the collaboration message limit in {task}: {detail}"),
    "deadlock": ("⊘", "red", "blocked: {detail}"),
    "run_finished": ("■", "", "run finished: {detail}"),
}
STEPS = {"agent_tool": ("›", "cyan"), "agent_text": ("“", ""), "agent_error": ("✗", "red")}  # what an agent does inside a task
CONFIRM_SECONDS = 3
ACTIVITY_LINES = 200


@dataclass
class TaskView:
    task: Task
    status: str  # done | running | failed | blocked | queued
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
    status: str  # not started | running | runner exited | completed | stopped | failed | blocked
    plan: Plan | None = None
    error: str = ""
    tasks: list[TaskView] = field(default_factory=list)  # in run order
    events: list[dict[str, Any]] = field(default_factory=list)
    findings: list[tuple[str, str]] = field(default_factory=list)
    started_at: float | None = None
    stop_requested: bool = False
    iteration: int = 1
    proposal: dict | None = None  # a rerun waiting for a person


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return default  # missing, or caught mid-write by an older runner


def load_view(root: Path, now: float | None = None) -> RunView:
    """Everything the screen shows, derived from the files a run writes. Never writes."""
    store = RunStore(root)
    state = _read_json(store.state_path, {})
    events = []
    try:
        lines = store.activity.path.read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            pass  # a line still being appended
    for event in events:
        if event.get("event") == "message_sent":
            legacy = not event.get("to")  # older runs logged "to <role>" without the body
            event["recipient"] = (event.get("detail") or "").removeprefix("to ") if legacy else event["to"]
            event["body"] = "" if legacy else event.get("detail", "")
    status = state.get("status", "draft")
    status = {"draft": "not started", "prepared": "not started"}.get(status, status)
    if status == "running" and not store.runner_alive():
        status = "runner exited"
    view = RunView(root, now or time.time(), status, events=events, started_at=state.get("started_at"))
    view.stop_requested = store.stop_requested()
    view.iteration, view.proposal = state.get("iteration", 1), state.get("proposal")
    try:
        view.plan = load_plan(plan_path(root))
    except PlanError as exc:
        view.error = str(exc)
        return view
    view.findings = check_plan(view.plan, root)
    static_ids = {task.id for task in view.plan.tasks}
    tasks = list(view.plan.tasks)
    for raw in state.get("dynamic_tasks", []):
        try:
            task = Task.from_dict(raw)
        except PlanError:
            continue
        if task.id not in static_ids:
            tasks.append(task)
    assignments = state.get("assignments", {})
    tasks = [replace(task, role=assignments.get(task.id)) if task.role is None and assignments.get(task.id) in view.plan.roles else task for task in tasks]
    ordered = run_order(tasks)
    ordered += [task for task in tasks if task not in ordered]  # tasks that can never run go last
    lifecycle: dict[str, list[dict[str, Any]]] = {}
    reviews: dict[str, list[str]] = {}
    for event in events:
        if event.get("event") in ("task_started", "task_completed", "task_failed", "task_blocked"):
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
        elif last == "task_failed":
            task_status = "failed"
        elif last == "task_blocked":
            task_status = "blocked"
        else:
            task_status = "queued"
        view.tasks.append(
            TaskView(
                task,
                task_status,
                starts=[event["time"] for event in mine if event["event"] == "task_started"],
                ended=mine[-1]["time"] if last in ("task_completed", "task_failed", "task_blocked") else None,
                error=next((event.get("detail", "") for event in reversed(mine) if event["event"] in ("task_failed", "task_blocked")), ""),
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
    if recipient == "recovery":
        return "the next failure"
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


def render_header(view: RunView) -> Text:
    text = Text()
    text.append(f" {view.status.upper()} ", RUN_STYLE.get(view.status, "white on red"))
    if view.plan is None:
        text.append(f"  {view.error}", "red")
        return text
    done = sum(item.status == "done" for item in view.tasks)
    total = len(view.tasks)
    if view.status == "not started":
        model = view.plan.default_model or "default model"
        text.append(f"  {total} tasks · {len(view.plan.roles)} roles · {view.plan.default_cli} · {model} · {view.plan.parallel} at once")
    else:
        filled = round(16 * done / total) if total else 16
        text.append("  " + "█" * filled, "green")
        text.append("░" * (16 - filled), "grey35")
        text.append(f" {done}/{total}", "bold")
        if view.iteration > 1:
            text.append(f"   iteration {view.iteration}", "magenta")
        for item in view.tasks:
            if item.status == "running":
                text.append(f"   ● {item.task.id} · {_worker(item)} · {_duration(view.now - item.starts[-1])}", "yellow")
            elif item.status == "blocked":
                text.append(f"   ⊘ {item.task.id} needs: {item.error}", "red")
        finished = next((event for event in reversed(view.events) if event.get("event") == "run_finished"), None)
        failure = next((event for event in reversed(view.events) if event.get("event") == "task_failed"), {})
        waiting_on_people = any(item.status == "blocked" for item in view.tasks)
        reason = {
            "running": ("stopping after the running tasks" if view.stop_requested else "", "bold dark_orange"),
            "completed": (f"finished in {_duration(finished['time'] - view.started_at)}" if finished and view.started_at else "", "green"),
            "failed": (f"{failure.get('task', '')}: {failure.get('detail', '')}", "red"),
            "blocked": (
                "a approves going back, n keeps the results"
                if view.proposal
                else "s to continue once done"
                if waiting_on_people
                else "no remaining task has its dependencies done",
                "red",
            ),
            "stopped": ("stopped on request · s to continue", "dark_orange"),
            "runner exited": ("the runner process is gone (see .build_wheel/runner.log) · s to continue", "bold red"),
        }.get(view.status, ("", ""))
        if reason[0]:
            text.append(f"   {reason[0]}", reason[1])
        if view.status == "running" and view.started_at:
            text.append(f"   elapsed {_duration(view.now - view.started_at)}", "dim")
    errors = sum(level == "error" for level, _ in view.findings)
    warnings = len(view.findings) - errors
    if errors:
        text.append(f"   ✗ {errors} plan error{'s' * (errors != 1)}", "red")
    elif warnings and view.status == "not started":
        text.append(f"   ⚠ {warnings} plan warning{'s' * (warnings != 1)}", "yellow")
    text.append(f"   {view.root.name}", "dim")
    return text


def _worker(item: TaskView) -> str:
    """Who does the task: its role, the instance when the role has several, or a dash before the coordinator picks."""
    if item.task.role is None:
        return "—"
    return f"{item.task.role}#{item.instance}" if item.instance else item.task.role


def _project_row(view: RunView) -> tuple[str, tuple[Text, Text, Text, Text]]:
    levels = {level for level, _ in view.findings}
    mark = ("✗", "red") if "error" in levels or view.plan is None else ("⚠", "yellow") if levels else ("◆", "cyan")
    return "project", (Text(*mark), Text("project", "bold cyan"), Text(""), Text("plan check · brief", "dim"))


def task_rows(view: RunView) -> list[tuple[str, tuple[Text, Text, Text, Text]]]:
    """Rows of (mark, task, time, role), led by the project row."""
    rows = [_project_row(view)]
    for item in view.tasks:
        symbol, color = TASK_STYLE[item.status]
        elapsed = Text(_duration(_task_time(view, item)), color if item.status == "running" else "", justify="right")
        if item.reviews:
            elapsed = Text(f"⟲{len(item.reviews)} ", "magenta", justify="right") + elapsed
        if len(item.starts) > 1:
            elapsed = Text(f"↻{len(item.starts) - 1} ", "magenta", justify="right") + elapsed
        rows.append((item.task.id, (Text(symbol, color), Text(item.task.id), elapsed, Text(_worker(item), "dim"))))
    return rows


ROLE_KEY = "role:"  # row keys of the roles page, apart from task ids


def role_rows(view: RunView) -> list[tuple[str, tuple[Text, Text, Text, Text]]]:
    """Rows of (mark, role, instances working, tasks done), led by the project row."""
    rows = [_project_row(view)]
    for name, role in (view.plan.roles.items() if view.plan else ()):
        mine = [item for item in view.tasks if item.task.role == name]
        working = sum(item.status == "running" for item in mine)
        reviewing = sum(item.status == "running" and item.task.review is not None and item.task.review.by == name for item in view.tasks)
        symbol, color = ("●", "yellow") if working or reviewing else ("⊘", "red") if any(item.status == "blocked" for item in mine) else ("○", "grey50")
        done = sum(item.status == "done" for item in mine)
        rows.append(
            (
                ROLE_KEY + name,
                (Text(symbol, color), Text(name), Text(f"{working}/{role.instances}", justify="right"), Text(f"{done}/{len(mine)} tasks", "dim")),
            )
        )
    return rows


def render_role(view: RunView, name: str) -> Text:
    plan = view.plan
    role = plan.roles[name]
    text = Text()
    text.append(f"{name}  ", "bold")
    mine = [item for item in view.tasks if item.task.role == name]
    running = [item for item in mine if item.status == "running"]
    text.append(f"{len(running)} of {role.instances} instance{'s' * (role.instances != 1)} working", "yellow" if running else "dim")
    text.append(f"\n{role.prompt}\n", "")
    for item in running:
        text.append(f"\n● {_worker(item)} on {item.task.id} · {_duration(_task_time(view, item))}", "yellow")
    writes = role.permissions.write
    reads = [path for path in role.permissions.read if path not in writes]
    senders = [other for other, peer in plan.roles.items() if name in peer.permissions.contact]
    text.append("\n\ncan write    " + (", ".join(writes) or "nothing (read-only)"))
    text.append("\ncan read     " + (", ".join(reads) or "only what it writes"))
    text.append("\nmessages to  " + (", ".join(role.permissions.contact) or "nobody"))
    text.append("\nmessages from " + (", ".join(senders) or "nobody"))
    collaborations = [f"{item.id} (owner {item.owner})" for item in plan.collaborations.values() if name in item.participants]
    if collaborations:
        text.append("\ncollaborations " + ", ".join(collaborations))
    reviewed_by = sorted({item.task.review.by for item in mine if item.task.review})
    reviews_for = [item.task.id for item in view.tasks if item.task.review and item.task.review.by == name]
    if reviewed_by:
        text.append("\nreviewed by  " + ", ".join(reviewed_by), "magenta")
    if reviews_for:
        text.append("\nreviews      " + ", ".join(reviews_for), "magenta")
    gates = [f"{item.task.id} → {', '.join(item.task.gate.may_rerun_from)}" for item in mine if item.task.gate]
    if gates:
        text.append("\nmay send back " + "; ".join(gates), "magenta")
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
    for level, message in view.findings:
        text.append("✗ " if level == "error" else "⚠ ", "red" if level == "error" else "yellow")
        text.append(message + "\n")
    if not view.findings:
        text.append("✓ no problems found\n", "green")
    text.append(f"\nAcceptance ({len(view.plan.acceptance)})\n", "bold")
    for number, check in enumerate(view.plan.acceptance, 1):
        text.append(f"{number:>2}. ", "dim")
        text.append(check + "\n")
    text.append("\nBrief\n", "bold")
    text.append(view.plan.brief)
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
            text.append(f"\nblocked on   {item.error}", "red")
        text.append("\n\nPrompt\n", "bold")
        text.append(item.task.prompt)
        return text
    role = effective_role(plan.roles[item.task.role], item.task)
    runtime = plan.role_runtime.get(item.task.role, {})
    text = Text()
    text.append(f"{item.task.id}  ", "bold")
    text.append(f"{symbol} {item.status}", color)
    elapsed = _task_time(view, item)
    if elapsed is not None:
        text.append(f" {_duration(elapsed)}", color)
    if len(item.starts) > 1:
        text.append(f"  attempt {len(item.starts)}", "magenta")
    model = runtime.get("model") or plan.default_model or "default model"
    text.append(f"\n{_worker(item)} · {runtime.get('cli') or plan.default_cli} · {model}", "dim")
    if item.task.review:
        text.append(f"\nreviewed by {item.task.review.by} until it passes", "magenta")
        for detail in item.reviews:
            text.append(f"\n  ⟲ {detail}", "magenta")
    if item.task.gate:
        approval = "a person approves" if item.task.gate.approve == "human" else "applied at once"
        text.append(f"\nmay send the work back to {', '.join(item.task.gate.may_rerun_from)} ({approval})", "magenta")
    if item.task.collaboration_id:
        collaboration = plan.collaborations.get(item.task.collaboration_id)
        if collaboration:
            text.append(
                f"\ncollaboration {collaboration.id} · owner {collaboration.owner} · participants {', '.join(collaboration.participants)}",
                "cyan",
            )
    if item.dynamic:
        text.append(" · added by the coordinator", "cyan")
    statuses = {other.task.id: other.status for other in view.tasks}
    text.append("\n\nneeds        ")
    for dependency in item.task.depends_on:
        dependency_symbol, dependency_color = TASK_STYLE[statuses.get(dependency, "queued")]
        text.append(f"{dependency_symbol} {dependency}  ", dependency_color)
    if not item.task.depends_on:
        text.append("nothing, can run first", "dim")
    writes = role.permissions.write
    reads = [path for path in role.permissions.read if path not in writes]
    text.append("\ncan write    " + (", ".join(writes) or "nothing (read-only)"))
    text.append("\ncan read     " + (", ".join(reads) or "only what it writes"))
    text.append("\ncan message  ")
    for recipient in role.permissions.contact:
        where = _reader(view, recipient, after=item.task.id)
        text.append(recipient, "" if where else "grey42 strike")
        text.append(f" (read at {where})  " if where else " (no later task sure to read it)  ", "dim" if where else "grey42")
    if not role.permissions.contact:
        text.append("nobody", "dim")
    inbox = [
        event
        for event in view.events
        if event.get("recipient") == item.task.role
        and (item.status in WAITING or not item.starts or event["time"] <= item.starts[-1])
    ]
    text.append(f"\ninbox        {len(inbox)} message{'s' * (len(inbox) != 1)}")
    for event in inbox:
        text.append(f"\n  {event.get('role')}: ", "blue")
        text.append(event.get("body", ""))
    if item.error:
        text.append(f"\n{'blocked on' if item.status == 'blocked' else 'last error':<13}{item.error}", "red")
    text.append("\n\nPrompt\n", "bold")
    text.append(item.task.prompt)
    return text


@dataclass
class ActivityEntry:
    key: int  # the event's place in the activity log, stable while the log grows
    line: Text
    role: str | None = None
    steps: list[tuple[int, Text]] = field(default_factory=list)  # the agents' steps in this run of the task, newest first
    live: bool = False  # the current run of a running task


def _stamped(moment: float, symbol: str, color: str, line: Text, clock: str = "%H:%M ") -> Text:
    text = Text(time.strftime(clock, time.localtime(moment)), "dim")
    text.append(f"{symbol} ", color)
    return text.append_text(line)


def activity_entries(view: RunView, role: str | None = None) -> list[ActivityEntry]:
    """The activity, newest first. A task's start holds the steps its agents took until its next start."""
    started: dict[str, float] = {}
    entries: list[ActivityEntry] = []
    groups: dict[str, ActivityEntry] = {}  # task id -> the entry its steps go under
    for index, event in enumerate(view.events):
        kind = event.get("event", "")
        task = event.get("task")
        if kind in STEPS:
            group = groups.get(task)
            if group is None:
                if role and event.get("role") != role:
                    continue
                # the coordinator's assignments and recovery run without a task_started
                # shortcut: all their runs for one task id share this entry; split them if that gets confusing
                line = Text(f"{event.get('role')} working on {task}", "")
                group = groups[task] = ActivityEntry(index, _stamped(event.get("time", 0), "▶", "yellow", line), event.get("role"))
                entries.append(group)
            symbol, color = STEPS[kind]
            step = Text(f"{event.get('role')}: " if event.get("role") != group.role else "", "dim")
            step.append(event.get("detail", ""), "red" if kind == "agent_error" else "")
            group.steps.insert(0, (index, _stamped(event.get("time", 0), symbol, color, step, "%H:%M:%S ")))
            continue
        if kind == "task_started":
            started[task] = event.get("time", 0)
            groups.pop(task, None)  # later steps belong to this run, shown or not
        if role and role not in (event.get("role"), event.get("recipient")):
            continue
        if kind == "message_sent":
            symbol, color = "✉", "blue"
            line = Text(f"{event.get('role')} → {event['recipient']}: ", "blue")
            line.append(event.get("body", ""))
            where = _reader(view, event["recipient"], sent_at=event.get("time", 0))
            line.append(f"  (read at {where})" if where else "  (never read)", "dim")
        else:
            symbol, color, template = EVENTS.get(kind, ("·", "", kind))
            fields = {key: event.get(key) or "" for key in ("role", "task", "detail")}
            line = Text(template.format(**fields), "red" if color == "red" else "")
            if kind == "task_completed" and event.get("task") in started:
                line.append(f"  {_duration(event['time'] - started[event['task']])}", "dim")
        entry = ActivityEntry(index, _stamped(event.get("time", 0), symbol, color, line), event.get("role"))
        if kind == "task_started":
            groups[task] = entry
        entries.append(entry)
    running = {item.task.id for item in view.tasks if item.status == "running"}
    for task, group in groups.items():
        group.live = task in running
    for entry in entries:
        if entry.steps:
            entry.line.append(f"  {len(entry.steps)} step{'s' * (len(entry.steps) != 1)}", "dim")
    return entries[::-1][:ACTIVITY_LINES]


class ActivityTree(Tree[int]):
    """The activity log; space or a click folds a task open to its agents' steps."""

    ICON_NODE, ICON_NODE_EXPANDED = "▸ ", "▾ "

    def render_label(self, node, base_style, style) -> Text:
        label = super().render_label(node, base_style, style)
        return label if node.allow_expand else Text("  ") + label  # keeps the times in one column


def initial_selection(view: RunView) -> str:
    for status in ("running", "blocked", "failed"):
        found = next((item.task.id for item in view.tasks if item.status == status), None)
        if found:
            return found
    return "project"


class BuildWheelApp(App[None]):
    TITLE = "build_wheel"
    CSS = """
    #status { height: 1; padding: 0 1; background: $panel; text-wrap: nowrap; text-overflow: ellipsis; }
    #main { height: 1fr; }
    #tasks { width: auto; max-width: 50%; height: 1fr; }
    #detail { width: 1fr; padding: 0 1; }
    #activity { height: auto; max-height: 12; padding: 0 1; }
    #activity:focus { max-height: 60%; }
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
        ("x", "stop", "Stop after the running tasks"),
        ("a", "approve", "Approve going back"),
        ("n", "reject", "Keep the results"),
        ("r", "show_roles", "Roles"),
        ("r", "show_tasks", "Run order"),
        ("e", "edit", "Edit plan"),
        ("f", "filter", "Filter to this role"),
        ("q", "leave", "Quit"),
        ("q", "leave_running", "Quit (run keeps going)"),
    ]

    def __init__(self, root: Path):
        super().__init__()
        self.root = root
        self.view = load_view(root)
        self.selected = initial_selection(self.view)
        running = _running(self.view)
        self.follow = running is not None and self.selected == running.task.id
        self.filtering = False
        self.roles_page = False
        self._armed: tuple[str, float] | None = None
        self._row_keys: list[str] = []
        self._activity: list[tuple] | None = None  # what the activity tree shows, to rebuild it only on change

    def compose(self) -> ComposeResult:
        yield Static(id="status")
        with Horizontal(id="main"):
            yield DataTable(id="tasks", cursor_type="row", show_header=False)
            yield VerticalScroll(Static(id="detail-body"), id="detail")
        yield ActivityTree("activity", id="activity")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(ActivityTree).show_root = False
        table = self.query_one(DataTable)
        table.border_title = "Run order"
        # role goes last: it's the column to lose when the list is clipped, and the detail pane repeats it
        self._columns = [table.add_column(name, key=name, width=9 if name == "time" else None) for name in ("mark", "task", "time", "role")]
        self.refresh_view()
        table.focus()
        self.set_interval(1.0, self.refresh_view)

    def refresh_view(self) -> None:
        self.view = load_view(self.root)
        running = _running(self.view)
        if self.follow and running:
            self.selected = running.task.id
        rows = role_rows(self.view) if self.roles_page else task_rows(self.view)
        keys = [key for key, _ in rows]
        table = self.query_one(DataTable)
        table.border_title = "Roles" if self.roles_page else "Run order"
        if keys != self._row_keys:
            table.clear()
            for key, cells in rows:
                table.add_row(*cells, key=key)
            self._row_keys = keys
        else:
            for key, cells in rows:
                for column, cell in zip(self._columns, cells, strict=True):
                    table.update_cell(key, column, cell)
        if self.selected not in keys:
            self.selected = "project"
        if table.cursor_row != keys.index(self.selected):
            table.move_cursor(row=keys.index(self.selected))
        self.query_one("#status", Static).update(render_header(self.view))
        self._render_selection()
        self.refresh_bindings()

    def _render_selection(self) -> None:
        is_task = any(item.task.id == self.selected for item in self.view.tasks)
        is_role = self.selected.startswith(ROLE_KEY) and self.view.plan is not None
        detail = self.query_one("#detail")
        detail.border_title = "Task" if is_task else "Role" if is_role else "Project"
        if is_task:
            body = render_task(self.view, self.selected)
        elif is_role:
            body = render_role(self.view, self.selected.removeprefix(ROLE_KEY))
        else:
            body = render_project(self.view)
        self.query_one("#detail-body", Static).update(body)
        selected_role = self.selected.removeprefix(ROLE_KEY) if is_role else next((item.task.role for item in self.view.tasks if item.task.id == self.selected), None)
        role = selected_role if self.filtering else None
        activity = self.query_one(ActivityTree)
        activity.border_title = (f"Activity · {role} only (f: show all)" if role else "Activity · newest first") + " · space folds"
        self._render_activity(activity, role)

    def _render_activity(self, tree: ActivityTree, role: str | None) -> None:
        """Rebuild the tree when its content changed, keeping what the person folded open and the cursor."""
        entries = activity_entries(self.view, role)
        shown = [(entry.key, entry.line, entry.steps) for entry in entries] or [(None, self.view.status, [])]
        if shown == self._activity:
            return
        had_steps = {key for key, _, steps in self._activity or () if steps}
        expanded = {node.data for node in tree.root.children if node.is_expanded}
        cursor = tree.cursor_node.data if tree.cursor_node else None
        tree.clear()
        nodes = {}
        for entry in entries:
            if not entry.steps:
                nodes[entry.key] = tree.root.add_leaf(entry.line, entry.key)
                continue
            # a running task opens by itself when its first step arrives; after that the person decides
            group = nodes[entry.key] = tree.root.add(entry.line, entry.key, expand=entry.key in expanded or (entry.live and entry.key not in had_steps))
            for key, step in entry.steps:
                nodes[key] = group.add_leaf(step, key)
        if not entries:
            tree.root.add_leaf(Text("Nothing yet. Press s to start the run." if self.view.status == "not started" else "No activity yet.", "dim"))
        if cursor in nodes:
            tree.call_after_refresh(tree.move_cursor, nodes[cursor])
        self._activity = shown

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self.selected = event.row_key.value
        running = _running(self.view)
        self.follow = running is not None and self.selected == running.task.id
        self._render_selection()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Textual 8: True shows the key, None greys it out, False hides it."""
        status = self.view.status
        running = status == "running"
        if action == "start":
            if status != "not started":
                return False
            return True if self.view.plan and not any(level == "error" for level, _ in self.view.findings) else None
        return {
            # a run blocked on a proposed rerun waits for a or n; continuing alone would only block again
            "resume": status in ("stopped", "failed", "runner exited") or (status == "blocked" and not self.view.proposal),
            "stop": running and not self.view.stop_requested,
            "approve": bool(self.view.proposal),
            "reject": bool(self.view.proposal),
            "show_roles": not self.roles_page and self.view.plan is not None,
            "show_tasks": self.roles_page,
            "edit": not running and plan_path(self.root).exists(),
            "filter": bool(self.view.events),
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
        except (PlanError, LaunchError) as exc:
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
        except (PlanError, LaunchError) as exc:
            self.notify(str(exc), severity="error")
        self.refresh_view()

    def action_approve(self) -> None:
        if self._confirmed("approve", "Press a again to go back and rerun"):
            self._decide("approve")

    def action_reject(self) -> None:
        if self._confirmed("reject", "Press n again to keep the results and go on"):
            self._decide("reject")

    def _switch_page(self, roles: bool) -> None:
        self.roles_page, self.follow = roles, False
        self.selected = "project"
        self.refresh_view()

    def action_show_roles(self) -> None:
        self._switch_page(True)

    def action_show_tasks(self) -> None:
        self._switch_page(False)

    def action_edit(self) -> None:
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
        with self.suspend():
            subprocess.run([*shlex.split(editor), str(plan_path(self.root))])
        self.refresh_view()

    def action_filter(self) -> None:
        self.filtering = not self.filtering
        self._render_selection()

    def action_leave(self) -> None:
        self.exit()

    def action_leave_running(self) -> None:
        self.exit()


def run_tui(root: Path) -> None:
    BuildWheelApp(root).run()
