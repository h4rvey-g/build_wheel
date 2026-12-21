"""One screen to review a plan, start the run, and watch it: run order or roles | details | activity."""

from __future__ import annotations

import functools
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from rich.style import Style
from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import DescendantBlur, DescendantFocus
from textual.screen import ModalScreen
from textual.widgets import DataTable, Footer, Input, Label, OptionList, Static, Tree

from .activity import RunStore
from .cli import LaunchError, decide, launch, reply
from .models import TIERS, Plan, PlanError, Task, ancestors, effective_role, manual_dir, out_dir, report_file, run_order
from .plan import check_plan, load_models, load_plan, plan_path, set_role_runtime, set_role_tier, set_tier_model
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
    "task_blocked": ("⊘", "red", "{role} is blocked on {task}, needs: {detail}"),
    "marker_rejected": ("⚠", "yellow", "{role} line dropped in {task}: {detail}"),
    "task_created": ("+", "cyan", "{task} added for {role} {detail}"),
    "task_assigned": ("→", "cyan", "{task} assigned to {role} {detail}"),
    "review_round": ("⟲", "magenta", "{role} reviewed {task}, {detail}"),
    "rerun": ("↺", "magenta", "{task} sent the work back, {detail}"),
    "rerun_rejected": ("■", "", "{task}: a person {detail}"),
    "task_superseded": ("⊖", "", "{task} result dropped: {detail}"),
    "decision_requested": ("→", "magenta", "coordinator assessing {task}"),
    "decision_challenged": ("?", "magenta", "second look at {task} before asking you: {detail}"),
    "decision_retry": ("↻", "magenta", "coordinator retries {task} {detail}"),
    "decision_stopped": ("■", "red", "coordinator stopped the run at {task}: {detail}"),
    "decision_failed": ("✗", "red", "coordinator failed to decide on {task}: {detail}"),
    "user_reply": ("↩", "cyan", "you replied on {task}: {detail}"),
    "user_attached": ("↩", "cyan", "you opened {task}'s session: {detail}"),
    "user_detached": ("⊘", "red", "you left {task}: {detail}"),
    "deadlock": ("⊘", "red", "blocked: {detail}"),
    "run_finished": ("■", "", "run finished: {detail}"),
    "agent_tool": ("›", "cyan", "{role} · tool: {detail}"),
    "agent_text": ("·", "", "{role} · note: {detail}"),
    "agent_error": ("!", "yellow", "{role} · error: {detail}"),
}
# A tool error isn't a task failure. Only lifecycle events change a task's status.
LIFECYCLE = {
    "task_created", "task_assigned", "task_started", "task_completed", "task_blocked", "task_failed",
    "decision_requested", "decision_challenged", "decision_retry", "decision_failed", "decision_stopped",
    "task_superseded", "rerun", "rerun_rejected", "user_reply", "user_attached", "user_detached",
}
WAITING_FOR_PERSON = ("task_blocked", "user_attached", "user_detached")
ATTENTION_EVENTS = {"task_blocked", "task_failed", "decision_failed", "decision_stopped"}
CONFIRM_SECONDS = 3
INDENT = "\n" + " " * 13  # continues a detail field under its value column
ACTIVITY_LINES = 200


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
    models: dict[str, dict[str, str]] = field(default_factory=dict)  # the user's model for each model type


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
    try:
        view.models = load_models()
    except PlanError:
        pass  # the plan check reports it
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
        view.tasks.append(
            TaskView(
                task,
                task_status,
                starts=starts,
                ended=mine[-1]["time"] if mine and task_status in ("done", "failed", "blocked") else None,
                error=next((event.get("detail", "") for event in reversed(mine) if event["time"] >= since and event["event"] in ATTENTION_EVENTS), ""),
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


def render_header(view: RunView) -> Text:
    """Stable facts on the left, then what needs a person; running tasks go last, so a narrow screen cuts them first."""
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
        model = view.plan.default_model or "default model"
        text.append(f"  {total} tasks · {len(view.plan.roles)} roles · {view.plan.default_cli} · {model}" + (f" · {view.plan.parallel} at once" if view.plan.parallel else ""))
    else:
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
                else "t to reply, or s to continue once done"
                if waiting_on_people
                else "no remaining task has its dependencies done",
                "red",
            ),
            "stopped": ("stopped on request · s to continue", "dark_orange"),
            "runner exited": ("the runner process is gone (see .build_wheel/runner.log) · s to continue", "bold red"),
        }.get(view.status, ("", ""))
        if reason[0]:
            text.append(f"   {reason[0]}", reason[1])
    errors = sum(level == "error" for level, _ in view.findings)
    warnings = sum(level == "warning" for level, _ in view.findings)
    if errors:
        text.append(f"   ✗ {errors} plan error{'s' * (errors != 1)}", "red")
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


TASK_COLUMNS = ("mark", "number", "task", "after", "time", "role")  # role goes last: the column a narrow list loses


def task_rows(view: RunView, selected: str | None = None) -> list[tuple[str, tuple[Text, ...]]]:
    """Rows of (mark, number, task, the numbers it waits for, time, role), led by the project row.

    The numbers a task waits for take their status colour. Beside the selected task's number nothing changes; ↑ marks
    the tasks it waits for and ↓ the ones that wait for it.
    """
    numbers = {item.task.id: position for position, item in enumerate(view.tasks, 1)}
    colors = {item.task.id: TASK_STYLE[item.status][1] for item in view.tasks}
    chosen = next((item.task for item in view.tasks if item.task.id == selected), None)
    rows = [("project", (_project_mark(view), Text(""), Text("project", "bold cyan"), Text(""), Text(""), Text("plan check · brief", "dim")))]
    for item in view.tasks:
        symbol, color = TASK_STYLE[item.status]
        elapsed = Text(justify="right")
        if len(item.starts) > 1:
            elapsed.append(f"↻{len(item.starts) - 1} ", "magenta")
        if item.reviews:
            elapsed.append(f"⟲{len(item.reviews)} ", "magenta")
        elapsed.append(_duration(_task_time(view, item)), color if item.status == "running" else "")
        relation = ""
        if chosen and item.task.id in chosen.depends_on:
            relation = "↑"
        elif chosen and chosen.id in item.task.depends_on:
            relation = "↓"
        number = Text(justify="right").append(relation, "bold cyan").append(str(numbers[item.task.id]), "bold cyan" if relation else "dim")
        after = Text("←", "dim") if item.task.depends_on else Text()
        for dependency in sorted((name for name in item.task.depends_on if name in numbers), key=numbers.get):
            after.append(f"{numbers[dependency]} ", colors[dependency])
        after.rstrip()
        rows.append((item.task.id, (Text(symbol, color), number, Text(item.task.id), after, elapsed, Text(_worker(item), "dim"))))
    return rows


ROLE_KEY = "role:"  # row keys of the roles page, apart from task ids
ROLE_COLUMNS = ("mark", "role", "working", "tasks")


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
                (Text(symbol, color), Text(name), Text(f"{working}/{role.instances}", justify="right"), Text(f"{done}/{len(mine)} tasks", "dim")),
            )
        )
    return rows


def _runtime_line(view: RunView, role: str) -> str:
    plan = view.plan
    runtime = plan.runtime_for(role, view.models)
    kind = "own model" if plan.role_runtime.get(role, {}).get("model") else plan.roles[role].tier or "no model type"
    return f"{runtime['cli']} · {kind} · {_choice(runtime, 'default model')}"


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
    for level, message in view.findings:
        symbol, color = {"error": ("✗ ", "red"), "warning": ("⚠ ", "yellow")}.get(level, ("· ", "cyan"))
        text.append(symbol, color)
        text.append(message + "\n")
    if not any(level in ("error", "warning") for level, _ in view.findings):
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
    text.append_text(_result(view, item))
    text.append("\n\nPlan", "bold")
    statuses = {other.task.id: other.status for other in view.tasks}
    text.append("\nneeds        ")
    for dependency in item.task.depends_on:
        dependency_symbol, dependency_color = TASK_STYLE[statuses.get(dependency, "queued")]
        text.append(f"{dependency_symbol} {dependency}  ", dependency_color)
    if not item.task.depends_on:
        text.append("nothing, can run first", "dim")
    if item.task.inputs:
        text.append("\ntakes        " + INDENT.join(f"{name} from {source}" for source, names in item.task.inputs.items() for name in names))
    if item.status == "blocked" and not (view.proposal and view.proposal["gate"] == task_id):
        text.append(f"\nmanual files {manual_dir(item.task.role, task_id)}/")
    if item.task.outputs:
        text.append("\ndelivers     " + INDENT.join(f"{name}: {spec}" for name, spec in item.task.outputs.items()))
    if item.task.review:
        text.append(f"\nreviewed by  {item.task.review.by}, until it passes", "magenta")
    if item.task.gate:
        approval = "a person approves" if item.task.gate.approve == "human" else "applied at once"
        text.append(f"\nsends back   to {', '.join(item.task.gate.may_rerun_from)} ({approval})", "magenta")
    writes = role.permissions.write
    reads = [path for path in role.permissions.read if path not in writes]
    text.append("\ncan write    " + (", ".join(writes) or "nothing (read-only)"))
    text.append("\ncan read     " + (", ".join(reads) or "only what it writes"))
    text.append("\ncan message  ")
    for number, recipient in enumerate(role.permissions.contact):
        where = _reader(view, recipient, after=item.task.id)
        text.append(INDENT if number else "")
        text.append(recipient, "" if where else "grey42 strike")
        text.append(f" (read at {where})" if where else " (no later task sure to read it)", "dim" if where else "grey42")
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
    text.append("\n\nPrompt\n", "bold")
    text.append(item.task.prompt)
    return text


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


def _result(view: RunView, item: TaskView) -> Text:
    """Show the latest attempt, even while waiting for a rerun, until its new attempt starts."""
    task = item.task
    text = Text().append("\n\nResult", "bold")
    if not item.starts:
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
    if task.outputs:
        out = out_dir(task.role, task.id)
        text.append("\ndelivered    ")
        for number, name in enumerate(task.outputs):
            text.append(INDENT if number else "")
            try:
                size = _size(view.root / out / name)
            except FileNotFoundError:
                text.append(f"✗ {name}  missing", "red" if item.status == "done" else "grey50")
            except OSError:
                text.append(f"? {name}  unreadable", "yellow")
            else:
                text.append("✓ ", "green").append(f"{name}  ").append(size, "dim")
        text.append(f"{INDENT}in {out}/", "dim")

    report = view.root / report_file(task.id)
    body = ""
    try:
        if report.is_file() and report.stat().st_mtime >= since:
            lines = report.read_text(errors="replace").splitlines()
            body = "\n".join(line for line in lines if not line.lstrip().startswith("BUILD_WHEEL_")).strip()
    except OSError:
        text.append("\nReport unavailable", "yellow")
    if body:
        text.append("\n\nReport\n", "bold").append(body)
    else:  # In progress, or a run from before reports were kept.
        notes = (event.get("detail", "") for event in reversed(events) if event.get("event") == "agent_text" and event.get("role") == task.role)
        note = next(notes, "")
        if note and not note.lstrip().startswith("BUILD_WHEEL_"):
            text.append("\n\nLast note · excerpt\n", "bold").append(note)
    sent = (event for event in reversed(events) if event.get("event") == "message_sent")
    for number, event in enumerate(sent):
        text.append("\n\nsent         " if not number else INDENT)
        text.append(f"{event.get('role')} → {event['recipient']}: ", "blue")
        text.append(event.get("body", ""))
    if item.reviews:
        text.append("\n\nReview rounds", "bold")
        for detail in item.reviews:
            text.append(f"\n⟲ {detail}", "green" if detail.split(": ")[1:2] == ["pass"] else "magenta")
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
            keep = task == selected if selected in tasks else task not in tasks
        if keep:
            found.append(index)
            if len(found) == ACTIVITY_LINES:
                break
    return found


class ActivityTree(Tree[int | None]):
    """The selection's events, newest first, one line each; the detail pane shows the full highlighted event."""

    def render_label(self, node, base_style, style) -> Text:
        # A cursor nobody is using would grey out the top row, which is the one that most needs its colour.
        label = super().render_label(node, base_style, style if self.has_focus else Style())
        label.truncate(max(1, self.size.width - 2), overflow="ellipsis")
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

    Returns (model, thinking, for this project only), None for either meaning the default; None when cancelled.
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
                yield Input(self.model or "", placeholder=f"model id; empty: {self.cli}'s default")
            yield Label("Thinking")
            yield OptionList("default", *THINKING[self.cli], id="thinking")
            if self.here is not None:
                yield Label("Save for")
                yield OptionList("all projects", "this project only", id="scope")
            yield Static("Type to filter · Enter next · Tab moves · Esc cancels\nApplies to the next agent a role starts.", classes="hint")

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
        rows = [(None, "default"), *found, *typed]
        self.shown = [model for model, _ in rows]
        options = self.query_one("#models", OptionList)
        options.clear_options()
        options.add_options([Text.assemble(model or "default", (f"  {about}" if model else "  no choice here", "dim")) for model, about in rows])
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
        here = self.here is not None and self.query_one("#scope", OptionList).highlighted == 1
        self.dismiss((model, None if level == "default" else level, here))


class RoleModelScreen(ModalScreen[str | None]):
    """A pi role's model: one of the model types, or a model of its own. Returns the type, "own", or None when cancelled."""

    DEFAULT_CSS = "RoleModelScreen { align: center middle; }" + MODAL_CSS
    BINDINGS = (("escape", "dismiss", "Cancel"),)

    def __init__(self, view: RunView, role: str):
        super().__init__()
        plan, self.role = view.plan, role
        own = plan.role_runtime.get(role, {})
        self.rows = [(tier.title(), _choice(plan.tiers.get(tier, view.models.get(tier, {})), "default model")) for tier in TIERS]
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
    """What each model type runs on, for every project or for this one. Enter picks a type's model; Esc closes."""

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
                "Alternative: another vendor and style, for reviews",
                classes="hint",
            )

    def on_mount(self) -> None:
        self.query_one("#runtime").border_title = "Model types"
        self._fill()

    def _choices(self) -> tuple[Plan, dict[str, dict[str, str]]]:
        try:
            models = load_models()
        except PlanError:
            models = {}  # the plan check shows why; saving here writes a fresh file
        return load_plan(plan_path(self.root)), models

    def _fill(self) -> None:
        plan, models = self._choices()
        options = self.query_one(OptionList)
        highlighted = options.highlighted or 0
        options.clear_options()
        for tier in TIERS:
            where = "this project" if tier in plan.tiers else "all projects" if tier in models else ""
            options.add_option(Text.assemble(f"{tier.title():<12}", _choice(plan.tiers.get(tier, models.get(tier, {})), "not chosen: the default model"), (f"  {where}", "dim")))
        options.highlighted = highlighted

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        tier = TIERS[event.option_index]
        plan, models = self._choices()
        entry = plan.tiers.get(tier, models.get(tier, {}))
        screen = ModelScreen(f"{tier.title()} · pi", "pi", entry.get("model"), entry.get("thinking"), here=tier in plan.tiers)
        self.app.push_screen(screen, lambda result: self._save(tier, result))

    def _save(self, tier: str, result: tuple[str | None, str | None, bool] | None) -> None:
        if result is None:
            return
        model, thinking, here = result
        try:
            set_tier_model(self.root if here else None, tier, model, thinking)
            if not here and tier in load_plan(plan_path(self.root)).tiers:
                set_tier_model(self.root, tier, None, None)  # for all projects includes this one
        except (OSError, ValueError) as exc:  # PlanError and bad JSON are ValueErrors
            self.app.notify(str(exc), severity="error")
            return
        self._fill()


class ReplyScreen(ModalScreen[str | None]):
    """A person's answer to a blocked task. Enter sends it, and an empty one just retries; Esc cancels."""

    DEFAULT_CSS = """
    ReplyScreen { align: center middle; }
    #reply { width: 80; height: auto; padding: 0 1; border: round $accent; border-title-style: bold; background: $surface; }
    #reply .question { color: $error; margin: 1 0; }
    #reply .hint { color: $text-muted; margin-top: 1; }
    """
    BINDINGS = (("escape", "dismiss", "Cancel"),)

    def __init__(self, task: str, question: str, talk: str = ""):
        super().__init__()
        self.task_id, self.question, self.talk = task, question, talk

    def compose(self) -> ComposeResult:
        with Vertical(id="reply"):
            yield Static(f"Needs: {self.question}", classes="question")
            yield Input(placeholder="your answer, or empty once you have done what it needs")
            yield Static(
                "Enter sends and retries the task · Esc cancels\n"
                "Its next attempt reads your reply but not the question above, so say it in full."
                + (f"\nTo talk with the agent in its own session instead, run in another terminal:\n{self.talk}" if self.talk else ""),
                classes="hint",
            )

    def on_mount(self) -> None:
        self.query_one("#reply").border_title = f"Reply to {self.task_id}"

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())


class BuildWheelApp(App[None]):
    TITLE = "build_wheel"
    CSS = """
    #status { height: 1; padding: 0 1; background: $panel; text-wrap: nowrap; text-overflow: ellipsis; }
    #main { height: 1fr; }
    #tasks { width: auto; max-width: 50%; height: 1fr; }
    #detail { width: 1fr; padding: 0 1; }
    #activity { height: auto; max-height: 10; padding: 0 1; }
    #activity:focus { max-height: 50%; border: round $accent; }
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
        ("t", "reply", "Reply"),
        ("r", "show_roles", "Roles"),
        ("r", "show_tasks", "Run order"),
        ("e", "edit", "Edit plan"),
        ("m", "runtime", "Model"),
        ("l", "activity", "Activity"),
        ("escape", "back", "Back to tasks"),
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
        self.roles_page = False
        self._armed: tuple[str, float] | None = None
        self._row_keys: list[str] = []
        self._columns: list = []
        self._activity: tuple[str, list[int]] | None = None  # what the activity pane shows: the selection and its events
        self._blocked = self._blocked_ids()  # already blocked when the screen opened: shown, not announced

    def compose(self) -> ComposeResult:
        yield Static(id="status")
        with Horizontal(id="main"):
            yield DataTable(id="tasks", cursor_type="row", show_header=False)
            yield VerticalScroll(Static(id="detail-body"), id="detail")
        yield ActivityTree("activity", id="activity")
        yield Footer(show_command_palette=False)

    def on_mount(self) -> None:
        activity = self.query_one(ActivityTree)
        activity.show_root = False
        table = self.query_one(DataTable)
        table.border_title = "Run order"
        self.refresh_view()
        table.focus()
        self.set_interval(1.0, self.refresh_view)

    def refresh_view(self) -> None:
        if isinstance(self.screen, ModalScreen):
            return  # queries reach only the dialog; the screen catches up once it closes
        self.view = load_view(self.root)
        running = _running(self.view)
        if self.follow and running:
            self.selected = running.task.id
        self._fill_table()
        self.query_one("#status", Static).update(render_header(self.view))
        self._render_selection()
        self.refresh_bindings()
        blocked = self._blocked_ids()
        for task in sorted(blocked - self._blocked):
            self.notify(f"{task} needs you · t to reply", severity="warning", timeout=10)
            self.bell()
        self._blocked = blocked

    def _fill_table(self) -> None:
        """The run order or the roles; the run order marks what the selected task waits for and what waits for it."""
        rows = role_rows(self.view) if self.roles_page else task_rows(self.view, self.selected)
        keys = [key for key, _ in rows]
        table = self.query_one(DataTable)
        table.border_title = "Roles" if self.roles_page else "Run order"
        if not self.roles_page and self.selected != "project":
            table.border_title = "Run order · ↑ needs · ↓ needed by"
        names = ROLE_COLUMNS if self.roles_page else TASK_COLUMNS
        if keys != self._row_keys or len(names) != len(self._columns):
            table.clear(columns=True)
            widths = {"mark": 1, "number": len(str(len(self.view.tasks))) + 1, "time": 11}
            self._columns = [table.add_column(name, key=name, width=widths.get(name)) for name in names]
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

    def _blocked_ids(self) -> set[str]:
        """Tasks waiting for a person's reply; a proposed rerun waits for approve or reject instead."""
        gate = self.view.proposal["gate"] if self.view.proposal else None
        return {item.task.id for item in self.view.tasks if item.status == "blocked" and item.task.id != gate}

    def _reply_target(self) -> str | None:
        """The selected task if it's blocked, else the first blocked one in run order."""
        blocked = self._blocked_ids()
        return self.selected if self.selected in blocked else next((item.task.id for item in self.view.tasks if item.task.id in blocked), None)

    def _render_selection(self) -> None:
        if self._activity and self._activity[0] != self.selected:
            self.query_one("#detail").scroll_home(animate=False)
        self._render_activity()
        self._render_detail()

    def _highlighted_event(self) -> dict | None:
        tree = self.query_one(ActivityTree)
        index = tree.cursor_node.data if tree.has_focus and tree.cursor_node else None
        return self.view.events[index] if isinstance(index, int) and index < len(self.view.events) else None

    def _selected_role(self) -> str | None:
        if isinstance(self.focused, ActivityTree):
            event = self._highlighted_event()
            return event.get("role") if event else None
        if self.selected.startswith(ROLE_KEY):
            return self.selected.removeprefix(ROLE_KEY)
        return next((item.task.role for item in self.view.tasks if item.task.id == self.selected), None)

    def _render_detail(self) -> None:
        detail = self.query_one("#detail")
        event = self._highlighted_event()
        if event is not None:
            detail.border_title = "Event"
            body = _event_line(self.view, event)
        elif self.selected.startswith(ROLE_KEY) and self.view.plan:
            detail.border_title = "Role"
            body = render_role(self.view, self.selected.removeprefix(ROLE_KEY))
        elif any(item.task.id == self.selected for item in self.view.tasks):
            detail.border_title = "Task"
            body = render_task(self.view, self.selected)
        else:
            detail.border_title = "Project"
            body = render_project(self.view)
        self.query_one("#detail-body", Static).update(body)

    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted) -> None:
        if event.control.has_focus:
            self.query_one("#detail").scroll_home(animate=False)
            self._render_detail()
            self.refresh_bindings()

    def on_descendant_focus(self, event: DescendantFocus) -> None:
        if isinstance(event.widget, ActivityTree):
            self.query_one("#detail").scroll_home(animate=False)
            self._render_detail()
            self.refresh_bindings()

    def on_descendant_blur(self, event: DescendantBlur) -> None:
        if isinstance(event.widget, ActivityTree) and self.is_mounted:
            self._render_detail()
            self.refresh_bindings()

    def _render_activity(self) -> None:
        """The events of what's selected on the left. Keep the user's place while reading; otherwise show the newest."""
        tree = self.query_one(ActivityTree)
        indices = activity_events(self.view, self.selected)
        name = self.selected.removeprefix(ROLE_KEY) if self.selected != "project" else "run"
        count = len(indices)
        summary = f"latest {count}" if count == ACTIVITY_LINES else f"{count} event{'s' * (count != 1)}"
        tree.border_title = f"Activity · {name} · {summary}"
        if (self.selected, indices) == self._activity:
            return
        self._activity = (self.selected, indices)
        cursor = tree.cursor_node.data if tree.has_focus and tree.cursor_node else None
        tree.move_cursor(None)
        tree.clear()
        nodes = {index: tree.root.add_leaf(_event_line(self.view, self.view.events[index]), index) for index in indices}
        if not nodes:
            hint = "Nothing yet. Press s to start the run." if self.view.status == "not started" else "Nothing here yet."
            nodes[None] = tree.root.add_leaf(Text(hint, "dim"), None)
        tree.call_after_refresh(tree.move_cursor, nodes.get(cursor, tree.root.children[0]))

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
        self.refresh_bindings()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Textual 8: True shows the key, None greys it out, False hides it."""
        if isinstance(self.screen, ModalScreen) and any(action == binding[1] for binding in self.BINDINGS):
            return False  # a key typed in a dialog must not start, stop or quit the run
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
            "reply": self._reply_target() is not None,
            "show_roles": not self.roles_page and self.view.plan is not None,
            "show_tasks": self.roles_page,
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

    def action_reply(self) -> None:
        """Open the agent's own pi session in a Rex float pane; elsewhere, or for other CLIs, ask for a typed reply."""
        task = self._reply_target()
        if task is None:
            return
        item = next(item for item in self.view.tasks if item.task.id == task)
        runtime = self.view.plan.role_runtime.get(item.task.role, {})
        talk = (runtime.get("cli") or self.view.plan.default_cli) == "pi"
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
        self.notify(f"{task}: talk with its agent in the pane; close it when done")
        return True

    def _send_reply(self, task: str, answer: str | None) -> None:
        if answer is None:
            return
        try:
            self.notify(reply(self.root, task, answer))
        except (PlanError, LaunchError, OSError) as exc:
            self.notify(str(exc), severity="error")
        self.refresh_view()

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

    def _runtime_role(self) -> str | None:
        """What `m` sets up: "project" for the model types on the project row, else the role selected or highlighted,
        when build_wheel knows how to pass its CLI a model."""
        plan, role = self.view.plan, self._selected_role()
        if plan is not None and self.selected == "project" and not isinstance(self.focused, ActivityTree):
            return "project"
        if plan is None or role not in plan.roles:
            return None
        return role if plan.runtime_for(role, {})["cli"] in THINKING else None

    def action_runtime(self) -> None:
        role = self._runtime_role()
        if role == "project":
            self.push_screen(TiersScreen(self.root), lambda _: self.refresh_view())
        elif role is not None and self.view.plan.runtime_for(role, {})["cli"] == "pi":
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
        cli, own = self.view.plan.runtime_for(role, {})["cli"], self.view.plan.role_runtime.get(role, {})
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
