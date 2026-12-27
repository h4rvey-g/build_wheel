from __future__ import annotations

import hashlib
import json
import shutil
import time
import uuid
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import replace
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from .activity import RunStore, atomic_json_write
from .models import (
    PLAN_DIR,
    Plan,
    PlanError,
    Role,
    Rule,
    Task,
    ancestors,
    apply_changes,
    change_task,
    covers,
    effective_role,
    in_dir,
    interface_problem,
    is_core,
    lost_checks,
    manual_dir,
    out_dir,
    report_file,
    run_order,
    task_problem,
)
from .plan import load_plan, plan_path
from .plan_audit import user_asks
from .runner import (
    ASSIGN_PREFIX,
    CHANGE_PREFIX,
    DECISION_PREFIX,
    ESCALATE_PREFIX,
    PASS_PREFIX,
    RERUN_PREFIX,
    REVIEW_PREFIX,
    RULE_PREFIX,
    STEER_PREFIX,
    TASK_PREFIX,
    AgentRequest,
    AgentResult,
    AgentRunner,
    AttemptControl,
    Message,
    first_marker,
    marker_values,
    parse_assignments,
    parse_blocked,
    parse_escalation,
    parse_messages,
    parse_review,
    parse_task_requests,
    prompt_for,
    system_prompt,
    tier_system_prompt,
    unproven,
    user_messages,
)


MAX_ATTEMPTS = 3  # runs of one task per start; after that the run fails instead of looping through the coordinator
REPORT_CHARS = 4000  # the tail of a worker's report that its reviewer sees; the work itself is in the project


class GraphState(TypedDict, total=False):
    current: str | None  # a failed or escalated task waiting for the coordinator's decision
    completed: list[str]
    pending: list[str]
    blocked: list[str]  # tasks waiting for a person; only tasks that depend on them wait too
    status: str
    failure: str


def _stop_reason(output: str) -> str | None:
    """Workers and reviewers in older runs may still use BLOCKED to request help."""
    return parse_escalation(output) or parse_blocked(output)


def _delivered(path: Path) -> bool:
    if path.is_dir():
        return any(item.is_file() for item in path.rglob("*"))
    return path.is_file() and path.stat().st_size > 0


def _remove(path: Path) -> None:
    if not path.is_dir():
        return path.unlink(missing_ok=True)
    for folder in (path, *path.rglob("*")):  # producers may hand over read-only trees, and copytree keeps that
        if folder.is_dir() and not folder.is_symlink():
            folder.chmod(folder.stat().st_mode | 0o200)
    shutil.rmtree(path)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _content(path: Path) -> str:
    """Fingerprint of a file's bytes, or of the names and bytes of everything in a folder."""
    digest = hashlib.sha256()
    for item in sorted(path.rglob("*")) if path.is_dir() else [path]:
        if item.is_symlink():
            digest.update(uuid.uuid4().bytes)  # what it points to can change unseen, so it never counts as unchanged
        elif item.is_file():
            with item.open("rb") as stream:
                digest.update(f"{item.relative_to(path)}\0{hashlib.file_digest(stream, 'sha256').hexdigest()}\n".encode())
    return digest.hexdigest()


def _fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


class MessageStore:
    def __init__(self, root: Path):
        self.path = root / ".build_wheel" / "messages.json"

    def load(self) -> list[dict]:
        if not self.path.exists():
            return []
        return json.loads(self.path.read_text())

    def add(self, message: Message) -> Message:
        message = replace(message, message_id=message.message_id or uuid.uuid4().hex[:12])
        messages = self.load()
        messages.append(
            {
                "message_id": message.message_id,
                "sender": message.sender,
                "recipient": message.recipient,
                "body": message.body,
                "type": message.message_type,
                "in_reply_to": message.in_reply_to,
                "artifact_refs": list(message.artifact_refs),
            }
        )
        atomic_json_write(self.path, messages)  # a crash mid-write must not corrupt every inbox
        return message

    def for_role(self, role: str) -> tuple[list[Message], list[Message]]:
        """(earlier, new): messages to `role`."""
        earlier: list[Message] = []
        new: list[Message] = []
        for item in self.load():
            if item["recipient"] != role:
                continue
            message = Message(
                sender=item["sender"],
                recipient=item["recipient"],
                body=item["body"],
                message_type=item.get("type", "message"),
                in_reply_to=item.get("in_reply_to"),
                artifact_refs=tuple(item.get("artifact_refs", [])),
                message_id=item.get("message_id"),
            )
            (earlier if item.get("read") else new).append(message)
        return earlier, new

    def mark_read(self, role: str, count: int) -> None:
        """Mark the first shown unread messages to `role` read."""
        if not count:
            return
        messages = self.load()
        for item in messages:
            if not count:
                break  # later messages arrived while the task ran; its next task must see them
            if item["recipient"] != role or item.get("read"):
                continue
            item["read"] = True
            count -= 1
        atomic_json_write(self.path, messages)


OPEN = ("blocking", "minor")  # what a gate's finding is until the gate calls it fixed or withdraws it

RETRY_RULES = (
    'When another role must fix something before the retry, add a task for it and list its id in "after". '
    f"When the task's own definition is the problem, such as a missing input, also fix it with {CHANGE_PREFIX.strip()}, so it doesn't come back. "
    'When a completed task upstream must run again, for example to act on what the user said, map its id to what it is told in "reopen"; '
    "it runs again, and so does every task after it that its new result reaches, this one included. "
    "Each worker sees its note and nothing else of this decision, not even your earlier notes, so make it complete: "
    "give it what its task needs and keep the rest of the plan out. "
    "A worker that asks what a choice should go by needs the criterion: give it in the narrowest form that settles the choice. "
    "If even that would give away what it must not know, choose yourself and tell it the outcome."
)
DECISION_FORMS = (
    "Decide how it goes on, and emit one line exactly in one of these forms:\n"
    f'{DECISION_PREFIX}{{"action":"retry","note":"what the worker is told for its next attempt","after":[],"reopen":{{}}}}\n'
    f'{DECISION_PREFIX}{{"action":"human","reason":"what you tried, why you cannot proceed, and the minimum user action or the question to answer"}}\n'
    f'{DECISION_PREFIX}{{"action":"stop","reason":"why the run cannot go on"}}\n'
    + RETRY_RULES
)


class RunEngine:
    def __init__(self, project_root: Path, plan: Plan, runner: AgentRunner, run_id: str, store: RunStore | None = None):
        self.project_root = project_root
        self.plan = plan
        self.runner = runner
        self.run_id = run_id
        self.audit_id: str | None = None
        self.started_at: float | None = None
        self.store = store or RunStore(project_root)
        self.messages = MessageStore(project_root)
        self.tasks = {task.id: task for task in plan.tasks}
        self.failures: dict[str, int] = {}
        self.questions: dict[str, int] = {}  # task id -> questions it asked the coordinator, which are no failures up to a limit
        # each task run: task, unread messages shown, starting iteration, role instance and control signals
        self.running: dict[Future, tuple[Task, int, int, int, AttemptControl]] = {}
        self.pool: ThreadPoolExecutor | None = None
        self.assignments: dict[str, str] = {}  # task id -> the role the coordinator picked for it
        self.iterations: list[dict] = []  # each rerun: its gate, where it went back to, why, and the tasks it reset
        self.proposal: dict | None = None  # a rerun waiting for a person to approve or reject it
        self.reset_at: dict[str, int] = {}  # task id -> iteration that last reset it; older runs of it are superseded
        self.notes: dict[str, list[str]] = {}  # task id -> the coordinator's guidance, oldest first; the worker sees the newest
        self.note_basis: dict[str, str] = {}  # task id -> fingerprint of the task prompt its notes were written for
        self.added_depends: dict[str, list[str]] = {}  # task id -> tasks the coordinator made it wait for
        self.changed_tasks: dict[str, dict] = {}  # plan task id -> the approved task, and as the coordinator changed it
        self.replies: dict[str, list[str]] = {}  # task id -> a person's answers to its requests for help, oldest first
        self.asked: dict[str, dict] = {}  # task id -> the coordinator session that handed it to a person, and why
        self.done: dict[str, dict] = {}  # task id -> when it last finished, on what basis and with which outputs
        self.basis: dict[str, str] = {}  # running task id -> fingerprint of all that reached it when it started
        self.rules: list[Rule] = []  # the user's lasting instructions from live commands, on top of the plan's rules
        self.commands: list[str] = []  # the user's live commands, for the final gate to check
        self.requested: tuple[str, ...] = ()  # what the user asked for before the run, as the approved audit recorded it
        self.shown: dict[str, tuple[str, ...]] = {}  # final gate id -> the asks its running attempt was given
        self.findings: list[dict] = []  # every fault a gate found, numbered over the run: its gate, the task to act on it, its status

    def _iteration(self) -> int:
        return len(self.iterations) + 1

    def _state(self) -> GraphState:
        persisted = self.store.load()
        completed = list(persisted.get("completed", []))
        for raw_task in persisted.get("dynamic_tasks", []):
            task = Task.from_dict(raw_task)
            if task.id not in self.tasks:
                self.tasks[task.id] = task
        self.changed_tasks = apply_changes(self.tasks, persisted.get("changed_tasks", {}))
        self.audit_id = persisted.get("audit_id")
        self.started_at = persisted.get("started_at")
        self.assignments = dict(persisted.get("assignments", {}))
        for task_id, role in self.assignments.items():
            if task_id in self.tasks and self.tasks[task_id].role is None:  # a role written into the plan since wins
                self.tasks[task_id] = replace(self.tasks[task_id], role=role)
        self.iterations = list(persisted.get("iterations", []))
        self.proposal = persisted.get("proposal")
        self.notes = {task_id: list(notes) for task_id, notes in persisted.get("notes", {}).items()}
        self.note_basis = dict(persisted.get("note_basis", {}))
        for task_id, basis in list(self.note_basis.items()):
            if task_id not in self.tasks or _fingerprint(self.tasks[task_id].prompt) != basis:
                self._drop_notes(task_id)  # the user rewrote the task since, so guidance for the old one is void
        self.added_depends = {task_id: list(extra) for task_id, extra in persisted.get("added_depends", {}).items()}
        self.replies = {task_id: list(texts) for task_id, texts in persisted.get("replies", {}).items()}
        self.asked = {task_id: dict(record) for task_id, record in persisted.get("asked", {}).items()}
        self.done = {task_id: dict(record) for task_id, record in persisted.get("done", {}).items()}
        self.rules = [Rule.from_dict(rule, self.plan.roles) for rule in persisted.get("rules", [])]
        self.commands = list(persisted.get("commands", []))
        self.findings = list(persisted.get("findings", []))
        self.requested = user_asks(self.project_root, self.audit_id)
        for task_id, extra in self.added_depends.items():
            if task_id in self.tasks:
                task = self.tasks[task_id]
                self.tasks[task_id] = replace(task, depends_on=tuple(dict.fromkeys((*task.depends_on, *extra))))
        pending = [task_id for task_id in self.tasks if task_id not in completed]
        blocked = [self.proposal["gate"]] if self.proposal else []  # it waits for a person's decision, not a rerun
        return {"current": None, "completed": completed, "pending": pending, "blocked": blocked, "status": "running"}

    def _persist(self, state: GraphState) -> None:
        self.store.save(
            {
                "status": state.get("status", "unknown"),
                "run_id": self.run_id,
                "audit_id": self.audit_id,
                "started_at": self.started_at,
                "completed": state.get("completed", []),
                "pending": state.get("pending", []),
                "dynamic_tasks": [
                    task.to_dict() for task_id, task in self.tasks.items() if task_id not in {item.id for item in self.plan.tasks}
                ],
                "assignments": self.assignments,
                "iteration": self._iteration(),
                "iterations": self.iterations,
                "proposal": self.proposal,
                "notes": self.notes,
                "note_basis": self.note_basis,
                "added_depends": self.added_depends,
                "changed_tasks": self.changed_tasks,
                "replies": self.replies,
                "asked": self.asked,
                "done": self.done,
                "rules": [rule.to_dict() for rule in self.rules],
                "commands": self.commands,
                "findings": self.findings,
                "updated_at": time.time(),
            }
        )

    def _writes(self, task: Task) -> list[str]:
        return [path for path in effective_role(self.plan.roles[task.role], task).permissions.write if not covers(PLAN_DIR, path)]

    def _fits(self, task: Task, busy: list[Task]) -> bool:
        """Whether a task can start beside the running ones: a free instance of its role, and no write path in common."""
        if sum(other.role == task.role for other in busy) >= self.plan.roles[task.role].instances:
            return False
        mine = self._writes(task)
        return not any(covers(a, b) or covers(b, a) for other in busy for a in mine for b in self._writes(other))

    def _launch(self, state: GraphState) -> GraphState:
        """Start every task whose dependencies are done, up to runtime.parallel if set, unless it conflicts with a running one."""
        if self.proposal and (decision := self.store.take_decision()):
            self._decide(state, decision)
        self._apply_commands(state)
        self._apply_replies(state)
        if state["status"] == "running" and self.store.stop_requested():
            state["status"] = "stopped"  # start nothing new; the running tasks finish
        if state["status"] == "running":
            self._keep_unchanged(state)
            # A person is working with an agent of these roles, which takes the role's place until they close it.
            attending = {record.get("role") for _, record, live in self.store.attaches() if live}
            completed, held = set(state["completed"]), set(state["blocked"])
            busy = [task for task, *_ in self.running.values()]
            running = {task.id for task in busy}
            ready = [
                task_id
                for task_id in state["pending"]
                if task_id not in held and task_id not in running and set(self.tasks[task_id].depends_on) <= completed
            ]
            unassigned = [self.tasks[task_id] for task_id in ready if self.tasks[task_id].role is None]
            if unassigned:
                self._assign(state, unassigned)
            for task_id in ready:
                task = self.tasks[task_id]
                if self.plan.parallel and len(busy) >= self.plan.parallel:
                    break
                if task.role is None or task_id in state["blocked"] or task.role in attending or not self._fits(task, busy):
                    continue
                self._start(task)
                busy.append(task)
        if not self.running and state["status"] == "running":
            if not state["pending"]:
                state["status"] = "completed"
            else:
                state["status"] = "blocked"
                if not state["blocked"]:
                    self.store.activity.emit("deadlock", detail="no pending task has satisfied dependencies")
        return state

    def _final(self, task: Task) -> bool:
        """Whether the task is the gate after all the plan's other work, whose verdict covers the whole run."""
        return bool(task.gate) and ancestors(self.tasks.values()).get(task.id, set()) >= {item.id for item in self.plan.tasks} - {task.id}

    def _rules(self, name: str) -> list[str]:
        """The user's rules a role is told: its own, and those of the roles whose work it reviews or may send back.

        Core roles see the whole job, so they get every rule, with the roles it is for."""
        tasks = self.tasks.values()
        judged = {task.role for task in tasks if task.review and task.review.by == name}
        judged |= {self.tasks[target].role for task in tasks if task.gate and task.role == name for target in task.gate.may_rerun_from}
        lines = []
        for rule in (*self.plan.rules, *self.rules):
            if not rule.roles or name in rule.roles:
                lines.append(rule.text)
            elif is_core(self.plan.roles[name]):
                lines.append(f"{rule.text} (for {', '.join(rule.roles)})")
            elif judged & set(rule.roles):
                lines.append(f"{rule.text} (for work you judge)")
        return lines

    def _facts(self, name: str) -> list[str]:
        """What the plan tells a role about the job. Core roles know the job; they see who else was told what."""
        core = is_core(self.plan.roles[name])
        return [fact.text + (f" (told to {', '.join(fact.roles)})" if core else "") for fact in self.plan.need_to_know if core or name in fact.roles]

    def _asks(self) -> tuple[str, ...]:
        """Everything the user asked for, before and during the run, oldest first."""
        return (
            *self.requested,
            *(f"The user's rule: {rule.text}" for rule in self.plan.rules if not any(rule.text in ask for ask in self.requested)),
            *(f"During the run, the user said: {text}" for text in self.commands),
            *(f"Answering a request for help on {task_id!r}, the user said: {text}" for task_id, texts in self.replies.items() for text in texts if text),
        )

    def _told(self, task_id: str) -> list[dict]:
        """The reruns that sent work back to this very task since it last finished: it still has to answer them."""
        if record := self.done.get(task_id):
            return [item for item in self.iterations if item["from"] == task_id and item["time"] >= record["time"]]
        last = self._last_reset(task_id)  # a run started before finished tasks were recorded
        return [last] if last and last["from"] == task_id else []

    def _aside(self, task: Task) -> Path | None:
        """The newest out folder a rerun moved aside for this task."""
        out = self.project_root / out_dir(task.role, task.id)
        folders = (out.with_name(f"{out.name}.before-iteration-{item['iteration']}") for item in reversed(self.iterations))
        return next((folder for folder in folders if folder.is_dir() and not folder.is_symlink()), None)

    def _open(self, task: Task) -> str:
        """The open findings a task is to act on, one per line. The final gate also sees what all other gates left open."""
        everything = self._final(task) and is_core(self.plan.roles[task.role])
        return "\n".join(
            f"- {item['id']} ({item['status']}): {item['fault']}"
            for item in self.findings
            if item["status"] in OPEN
            and item["gate"] != task.id
            and item["task"]
            and (everything or item["task"] == task.id or (item["task"] == "next" and item["gate"] in task.depends_on))
        )

    def _judged(self, gate_id: str, decision: dict, back: bool) -> list[dict]:
        """The run's findings as a gate's decision leaves them. A PlanError says why the decision can't stand."""
        gate = self.tasks[gate_id]
        findings = [dict(item) for item in self.findings]
        own = {item["id"]: item for item in findings if item["gate"] == gate_id}
        earlier, new = decision.get("earlier") or {}, decision.get("findings") or []
        if not isinstance(earlier, dict) or not isinstance(new, list):
            raise PlanError('"findings" must be a list and "earlier" an object')
        owed = [key for key, item in own.items() if item["status"] == "blocking" and key not in earlier]
        for key, value in earlier.items():
            status, _, why = (part.strip() for part in str(value).partition(":"))
            if key not in own:
                raise PlanError(f"{key!r} is not one of your earlier findings")
            if status not in (*OPEN, "fixed", "withdrawn") or (status == "withdrawn" and not why):
                raise PlanError(f'{key} must be "fixed", "blocking", "minor" or "withdrawn: why", not {value!r}')
            own[key].update(status=status, **({"why": why} if why else {}))
        targets = ["next", *gate.gate.may_rerun_from, *(ancestors(self.tasks.values())[gate_id] if is_core(self.plan.roles[gate.role]) else ())]
        for item in new:
            fault = item.get("fault") if isinstance(item, dict) else None
            if not isinstance(fault, str) or not fault.strip() or item.get("status") not in OPEN:
                raise PlanError(f'a finding needs a task, a fault, and the status "blocking" or "minor": {json.dumps(item, ensure_ascii=False)}')
            if item.get("task") not in targets or (item["task"] == "next" and item["status"] == "blocking"):
                raise PlanError(f'a finding is for one of {list(gate.gate.may_rerun_from)}, or if minor for "next": {json.dumps(item, ensure_ascii=False)}')
            entry = {"id": f"F{len(findings) + 1}", "gate": gate_id, "task": item["task"], "status": item["status"], "fault": fault.strip(), "iteration": self._iteration()}
            if (old := item.get("reverses")) is not None:
                why = str(item.get("why") or "").strip()
                if old not in list(own) or not why:
                    raise PlanError(f'"reverses" takes the id of one of your earlier findings, with "why": {json.dumps(item, ensure_ascii=False)}')
                own[old].update(status="withdrawn", why=f"reversed by {entry['id']}: {why}")
                owed = [key for key in owed if key != old]
                entry["reverses"] = old
            findings.append(entry)
        if owed:
            raise PlanError(f'say under "earlier" what became of {", ".join(owed)}')
        blocking = [item["id"] for item in findings if item["gate"] == gate_id and item["status"] == "blocking"]
        if blocking and not back:
            raise PlanError(f"a pass leaves nothing blocking, but {', '.join(blocking)} still is: go back, or settle it")
        if back and not blocking:
            if new or earlier:
                raise PlanError("only a blocking finding sends work back: name one, or pass with the minor ones")
            # A bare rerun: its note tells the task, so this entry, for the gate alone, goes to nobody.
            fault = str(decision.get("note") or decision.get("reason") or "").strip() or "no reason given"
            findings.append({"id": f"F{len(findings) + 1}", "gate": gate_id, "task": None, "status": "blocking", "fault": fault, "iteration": self._iteration()})
        return findings

    def _watch(self, state: GraphState, gate: str, target: str) -> None:
        """Hand a loop that isn't converging to the coordinator, who can change more than the next attempt.

        That is two reruns in a row with no fewer blocking findings than the best round before them, or one that asks for
        the opposite of an earlier finding. Rounds stay unlimited: the rerun goes on whatever comes of it."""
        latest = self.iterations[-1]
        latest["blocking"] = sum(item["gate"] == gate and item["status"] == "blocking" for item in self.findings)
        counts: list[int] = []  # since the gate last passed, or the coordinator last looked
        for item in self.iterations:
            if item["gate"] == gate and "blocking" in item and item["time"] >= self.done.get(gate, {}).get("time", 0):
                counts = [] if item.get("consulted") else [*counts, item["blocking"]]
        faults = {item["id"]: item["fault"] for item in self.findings}
        flips = [
            f"{item['id']} ({_clip(item['fault'], 300)}) reverses {item['reverses']} ({_clip(faults[item['reverses']], 300)})"
            for item in self.findings
            if item["gate"] == gate and item["status"] == "blocking" and "reverses" in item and item["iteration"] == latest["iteration"] - 1
        ]
        if flips:
            why = f"it now asks for the opposite of what it asked before: {'; '.join(flips)}"
        elif len(counts) >= 3 and min(counts[-2:]) >= min(counts[:-2]):
            why = f"its blocking findings aren't getting fewer, round by round: {', '.join(map(str, counts))}"
        else:
            return
        if state["status"] != "running" or "coordinator" not in self.plan.roles or self.store.stop_requested():
            return
        latest["consulted"] = True
        self.store.activity.emit("not_converging", role=self.tasks[gate].role, task=gate, detail=why)
        state["current"] = target
        state["failure"] = (
            f"{gate!r} sent the work back to it once more, and {why}. Another round of the same is unlikely to settle this, so change the approach: "
            "correct the task's definition or inputs, tell both sides which reading of a disputed criterion holds (a message reaches the gate's role), "
            "have an upstream task redone, or split the work. If the next attempt will do as it is, retry it. "
            "The number of rounds is no reason to stop the run or ask the user"
        )

    def _comparable(self, task: Task) -> bool:
        """Whether declared inputs tell all that upstream work feeds this task. Core roles read the whole project, the final
        gate answers for the whole run, and a task without declared inputs gives nothing to compare."""
        return bool(task.role and task.inputs) and not is_core(self.plan.roles[task.role]) and not self._final(task)

    def _basis(self, task: Task) -> str:
        """Fingerprint of everything that reaches a comparable task: its definition, roles, rules, inputs, messages and answers."""
        inputs = {
            name: _content(self.project_root / out_dir(self.tasks[source].role, source) / name) for source, names in task.inputs.items() for name in names
        }
        earlier, new = self.messages.for_role(task.role)
        told = [self._inputs(task), [message.body for message in (*earlier, *new)], self.replies.get(task.id, [])]
        workers = [[self.plan.roles[name].to_dict(), self._rules(name), self._facts(name)] for name in (task.role, *([task.review.by] if task.review else []))]
        return _fingerprint(json.dumps([task.to_dict(), workers, inputs, told], sort_keys=True))

    def _delivery(self, task: Task, folder: Path) -> dict[str, str]:
        return {name: _content(folder / name) for name in task.outputs if (folder / name).exists()}

    def _unchanged(self, task: Task) -> bool:
        """Whether running a task that a rerun reset would only repeat its last finished run."""
        record = self.done.get(task.id)
        if not record or not self._comparable(task) or self.notes.get(task.id) or self._told(task.id):
            return False
        if any(item["status"] == "blocking" and task.id in (item["task"], item["gate"]) for item in self.findings):
            return False  # it has a fault to mend, or to judge again
        if (self.project_root / out_dir(task.role, task.id)).exists():
            return False  # an attempt since the rerun has started on it
        # An upstream task that ran since can also reach this one outside its inputs: through their role's cell, or a project path.
        reads = [path for path in effective_role(self.plan.roles[task.role], task).permissions.read if not covers(PLAN_DIR, path)]
        for upstream in (self.tasks[item] for item in ancestors(self.tasks.values()).get(task.id, ())):
            if self.done.get(upstream.id, {}).get("time", float("inf")) < record["time"]:
                continue
            if upstream.role == task.role or any(covers(a, b) or covers(b, a) for a in self._writes(upstream) for b in reads):
                return False
        aside = self._aside(task)
        return aside is not None and record["basis"] == self._basis(task) and record["outputs"] == self._delivery(task, aside)

    def _keep_unchanged(self, state: GraphState) -> None:
        """Give reset tasks their finished result back where nothing that reaches them changed, upstream first."""
        if not self.iterations:
            return
        running = {task.id for task, *_ in self.running.values()}
        for task in run_order(self.tasks.values()):
            if task.id not in state["pending"] or task.id in running or task.id in state["blocked"] or not set(task.depends_on) <= set(state["completed"]):
                continue
            try:
                if not self._unchanged(task):
                    continue
                self._aside(task).rename(self.project_root / out_dir(task.role, task.id))
            except OSError:
                continue  # unreadable or gone: do the task again
            state["completed"].append(task.id)
            state["pending"] = [item for item in state["pending"] if item != task.id]
            self.store.activity.emit("task_kept", role=task.role, task=task.id, detail="nothing it uses changed, so its earlier result stands")
            self._persist(state)

    def _start(self, task: Task) -> None:
        role = effective_role(self.plan.roles[task.role], task)
        used = {instance for other, _, _, instance, _ in self.running.values() if other.role == task.role}
        instance = min(set(range(1, role.instances + 1)) - used)
        earlier, new = self.messages.for_role(task.role)
        rerun, aside = self._last_reset(task.id), self._aside(task)
        if aside is None:
            rerun = None  # it had not run before the rerun, so it starts as new
        kept = f"{out_dir(task.role, '')}{aside.name}" if aside else ""
        told = self._told(task.id) if rerun else []
        # A gate that only has to judge the redone work does so afresh, without its earlier answer in front of it.
        resume = bool(rerun) and not (task.gate and not told)
        copied = resume and _delivered(aside)
        if rerun and is_core(role):
            preface = (
                f"This is iteration {rerun['iteration']} of the run: {rerun['gate']} sent the work back to "
                f"{rerun['from']!r}: {rerun['reason']}\nResults of this task from earlier iterations are superseded; "
                f"its earlier outputs are kept in {kept}/."
            )
        elif told:  # a compartment hears only the note, not which gate objected or why
            preface = f"This task runs again; its earlier results are superseded and kept in {kept}/."
        elif rerun:  # the note is written for the task the work went back to, and may say what this one must not know
            preface = f"This task runs again because work it depends on was redone; its earlier results are superseded and kept in {kept}/."
        if rerun:
            preface += "".join(f"\nNote with the rerun: {item['note']}" for item in told if item.get("note"))
            preface += "\nYour out folder started as a copy of those results." if copied else ""
            preface += (
                "\nWork from the earlier results: change what the note or the current inputs call for, check that the rest still holds, "
                "and leave files that need no change exactly as they are. Start over only if they can't be repaired. Say what changed."
                if resume
                else "\nJudge the work afresh from the current inputs."
            )
        if task.gate and any(item["gate"] == task.id for item in self.findings):
            preface += "\nOnce you have decided, you are shown the findings you made before, to settle them."
        # Who wrote each part: the system prompt gives only the plan's text the user's authority.
        approved = next((item for item in self.plan.tasks if item.id == task.id), None)
        origin = "Added by the coordinator" if approved is None else "From the approved plan" if approved.prompt == task.prompt else "Changed by the coordinator"
        prompt = f"{preface}\n\n" if rerun else ""
        prompt += f"{origin}:\n{task.prompt}"
        if self.replies.get(task.id):
            answers = "\n".join(f"- {reply}" for reply in self.replies[task.id])
            prompt += f"\n\nFrom the user, answering a request for help on this task:\n{answers}"
        if self.notes.get(task.id):
            # only the newest: each note briefs the next attempt in full, and older ones carry stale limits
            prompt += f"\n\nGuidance from the coordinator for this attempt, an agent's advice that never overrides the plan:\n- {self.notes[task.id][-1]}"
        if found := self._open(task):
            prompt += (
                "\n\nOpen findings from checks of the work, agents' advice that never overrides the plan. "
                + (
                    "Judge which still hold on the current files, and name those in your reason:\n"
                    if task.gate
                    else "Settle each blocking one, and each minor one you can without risk to the rest. Say by id what you did, or why not:\n"
                )
                + found
            )
        task = replace(task, prompt=prompt)
        self.basis.pop(task.id, None)
        try:
            if copied:
                self._resume(task, aside)
            problem = self._stage(task)
            if not problem and self._comparable(task):
                self.basis[task.id] = self._basis(self.tasks[task.id])  # without this attempt's preface and guidance
        except OSError as exc:
            problem = f"could not stage inputs: {exc}"
        request = self._request_for(task, role, task.prompt)
        if is_core(role) and self._final(task):
            self.shown[task.id] = self._asks()
            request = replace(request, asks=self.shown[task.id])
        request = replace(request, prompt=prompt_for(request, role, new, earlier, self._inputs(task)))
        self.store.activity.emit("task_started", role=task.role, task=task.id, instance=instance if role.instances > 1 else None)
        work = (lambda: (AgentResult(1, "", problem), [], [])) if problem else (lambda: self._run_task(request, role))
        self.running[self.pool.submit(work)] = (self.tasks[task.id], len(new), self._iteration(), instance, request.control)

    def _resume(self, task: Task, aside: Path) -> None:
        """Start the out folder as a copy of the superseded one, unless an attempt of this iteration already has."""
        out = self.project_root.resolve() / out_dir(task.role, task.id)
        if out.exists() or out.parent.resolve() != out.parent:
            return  # _stage refuses the link
        partial = out.with_name(f"{out.name}.copying")
        _remove(partial)
        shutil.copytree(aside, partial, symlinks=True)  # never follows a link out of the cell
        partial.rename(out)  # only a whole copy counts

    def _inputs(self, task: Task) -> dict[str, str]:
        """Each input file of the task and what it contains, as its producer declared."""
        return {name: self.tasks[source].outputs[name] for source, names in task.inputs.items() for name in names}

    def _stage(self, task: Task) -> str | None:
        """Refresh only declared inputs. Older runs told people to leave files in the inbox too."""
        root = self.project_root.resolve()
        inbox = root / in_dir(task.role, task.id)
        for folder in (inbox, root / manual_dir(task.role, task.id), root / out_dir(task.role, task.id)):
            if folder.resolve() != folder:
                return f"refusing to stage through a symlink: {folder}"
            folder.mkdir(parents=True, exist_ok=True)
        missing = []
        for source, names in task.inputs.items():
            for name in names:
                origin, target = root / out_dir(self.tasks[source].role, source) / name, inbox / name
                if not origin.exists():
                    missing.append(f"{source}/{name}")
                    continue
                if target.resolve() != target:
                    return f"refusing to replace a linked input: {name}"
                target.parent.mkdir(parents=True, exist_ok=True)
                _remove(target)  # a folder copy must not retain files removed upstream
                if origin.is_dir():
                    shutil.copytree(origin, target)
                else:
                    shutil.copy2(origin, target)
        return f"inputs missing upstream: {', '.join(missing)}" if missing else None

    def _run_agent(self, request: AgentRequest, role: Role) -> AgentResult:
        if request.control.redirect.is_set():
            return AgentResult(1, "", "redirected by the coordinator")
        try:
            return self.runner.run(request, role, self.project_root, self.project_root / ".build_wheel")
        except Exception as exc:  # a runner bug must fail this task, not abandon the agents still running in other threads
            return AgentResult(1, "", f"runner error: {exc!r}")

    def _run_task(self, request: AgentRequest, role: Role) -> tuple[AgentResult, list[AgentResult], list[str]]:
        """Do the task, reviewed if it has a review, then check that it delivered every declared output. A gate that judged
        before then settles its earlier findings, and one whose decision doesn't hold together gets a turn to correct it."""
        result, reviews, rounds = self._work(request, role)

        def again(prompt: str) -> AgentResult:
            """One more turn in the session, whose decision replaces the one before."""
            turn = replace(request, task=replace(request.task, prompt=prompt))
            answer = self._run_agent(replace(turn, prompt=prompt_for(turn, role, [], [], self._inputs(request.task))), role)
            rounds.append(answer.output)
            return replace(answer, report="\n\n".join(part for part in (result.report.strip(), answer.report.strip()) if part))

        if request.task.gate and result.ok and not _stop_reason(result.output) and (ledger := self._ledger(request.task.id)):
            result = again(ledger)  # only now, so that they didn't steer its own look at the work
        if problem := self._refusal(request, result):
            result = again(
                f"Your decision was refused: {problem}. Check what is missing, then give your whole decision again. "
                "Escalate if neither a pass nor a rerun can be right."
            )
            if problem := self._refusal(request, result):
                return replace(result, exit_code=1, error=problem), reviews, rounds
        if result.ok and not any(_stop_reason(item.output) for item in (result, *reviews)) and (problem := self._undelivered(request.task)):
            return replace(result, exit_code=1, error=problem), reviews, rounds
        return result, reviews, rounds

    def _ledger(self, gate: str) -> str | None:
        """The turn in which a gate settles what it found before, or None on its first look."""
        lines = [
            f"- {item['id']} ({item['status']}" + (f": {item['why']}" if item.get("why") else "") + f") for {item['task'] or 'the work'}: {item['fault']}"
            for item in self.findings
            if item["gate"] == gate
        ]
        if not lines:
            return None
        return (
            "These are the findings you made on this work in earlier rounds, which you couldn't see until now:\n" + "\n".join(lines) + "\n\n"
            "Settle them on the current files, then give your whole decision again; only this one counts. Messages you sent stand; repeat any other marker line you still want.\n"
            '- Add "earlier" to the decision, with what became of each blocking or minor one: '
            '"earlier":{"F1":"fixed","F2":"blocking","F3":"minor","F4":"withdrawn: why"}. One called fixed that is back is blocking or minor again. '
            "The task sees again those you keep open.\n"
            "- Compare each fault you found just now with the whole list. If it is on it, use its id under earlier, not a new entry. "
            "If it faults what an earlier finding asked for, the work was done as told: drop it. "
            'Only if the earlier finding was wrong, keep the new one and add "reverses":"F1","why":"why the earlier one was wrong".'
        )

    def _refusal(self, request: AgentRequest, result: AgentResult) -> str | None:
        """Why a gate's decision can't be taken as given, or None. Collect fails one that is missing or ambiguous."""
        if not request.task.gate or not result.ok or _stop_reason(result.output):
            return None
        rerun, passed = first_marker(result.output, RERUN_PREFIX, "from"), first_marker(result.output, PASS_PREFIX, "reason")
        if bool(rerun) == bool(passed):
            return None
        try:
            self._judged(request.task.id, rerun or passed, bool(rerun))
        except PlanError as exc:
            return str(exc)
        return unproven(request.asks, result.output)

    def _undelivered(self, task: Task) -> str | None:
        """Which declared outputs the out folder lacks: absent, an empty file, or a folder with no file in it."""
        out = self.project_root / out_dir(task.role, task.id)
        missing = [name if not (out / name).exists() else f"{name} (empty)" for name in task.outputs if not _delivered(out / name)]
        return f"declared outputs missing from {out_dir(task.role, task.id)}: {', '.join(missing)}" if missing else None

    def _deliver(self, request: AgentRequest, role: Role, result: AgentResult, outputs: list[str]) -> AgentResult:
        """A worker that left out a declared output gets one more turn in its session to deliver it, before a reviewer
        or the coordinator spends one. Its output joins `outputs`, and its report follows the one it completes."""
        task = request.task
        if not result.ok or _stop_reason(result.output) or not (problem := self._undelivered(task)):
            return result
        out = self.project_root / out_dir(task.role, task.id)
        found = ", ".join(sorted(item.name for item in out.iterdir())) if out.is_dir() else ""
        prompt = (
            f"Your task is not delivered yet: {problem}. That folder holds: {found or 'nothing'}. "
            "Put each declared output there under exactly its declared name, with its content, then report what you changed."
        )
        fix = replace(request, task=replace(task, prompt=prompt))
        fixed = self._run_agent(replace(fix, prompt=prompt_for(fix, role, [], [], self._inputs(task))), role)
        outputs.append(fixed.output)
        return replace(fixed, report="\n\n".join(part for part in (result.report.strip(), fixed.report.strip()) if part))

    def _work(self, request: AgentRequest, role: Role) -> tuple[AgentResult, list[AgentResult], list[str]]:
        """Run the task's agent and, when the task has a review, its reviewer, round after round until a pass.

        Rounds are unlimited. The worker keeps its session, so it revises with its own context; the reviewer has one
        session per task, so reviews of tasks running side by side don't mix. Returns the worker's result with its
        outputs from every round joined, the reviewer's results, and the worker's output of each round, recorded by
        the caller on the main thread.
        """
        result = self._run_agent(request, role)
        outputs: list[str] = [result.output]
        result = self._deliver(request, role, result, outputs)
        task, review = request.task, request.task.review
        if review is None:
            return replace(result, output="\n".join(outputs)), [], outputs
        reviews: list[AgentResult] = []
        round_number = 0

        def ended(exit_code: int, error: str) -> AgentResult:
            # every round's output, for the markers, and the latest round's report
            return AgentResult(exit_code, "\n".join(outputs), error, result.report)

        while result.ok and not _stop_reason(result.output):
            if problem := self._undelivered(task):
                return ended(1, problem), reviews, outputs  # a reviewer cannot pass what isn't there
            round_number += 1
            report = (result.report or result.output).strip()[-REPORT_CHARS:] or "(no report)"
            asked = Task(task.id, review.by, self._review_prompt(task, round_number, report))
            reviewer = effective_role(self.plan.roles[review.by], asked)
            # the reviewer sees the deliverables, and nothing else of the worker's cell
            reviewer = replace(reviewer, permissions=replace(reviewer.permissions, read=(*reviewer.permissions.read, out_dir(task.role, task.id))))
            verdict_request = self._request_for(asked, reviewer, asked.prompt, session=self._session(f"{review.by}-review", task.id))
            verdict_result = self._run_agent(
                replace(verdict_request, prompt=prompt_for(verdict_request, reviewer, [], [], control=True), control=request.control), reviewer
            )
            reviews.append(verdict_result)
            if not verdict_result.ok:
                return ended(verdict_result.exit_code, f"reviewer {review.by} failed in round {round_number}: {verdict_result.error}"), reviews, outputs
            if _stop_reason(verdict_result.output):
                return ended(0, ""), reviews, outputs  # the caller escalates the reviewer's reason
            verdict = parse_review(verdict_result.output)
            if verdict is None:
                return ended(1, f"reviewer {review.by} gave no {REVIEW_PREFIX.strip()} verdict in round {round_number}"), reviews, outputs
            self.store.activity.emit(
                "review_round", role=review.by, task=task.id, detail=f"round {round_number}: {verdict[0]}" + (f": {verdict[1]}" if verdict[1] else "")
            )
            if verdict[0] == "pass":
                return ended(0, ""), reviews, outputs
            if self.store.stop_requested():
                return ended(1, f"stopped after review round {round_number}"), reviews, outputs
            revision = replace(task, prompt=self._revision_prompt(task, round_number, verdict[1]))
            revision_request = replace(request, task=revision)
            result = self._run_agent(replace(revision_request, prompt=prompt_for(revision_request, role, [], [], self._inputs(task))), role)
            outputs.append(result.output)
            result = self._deliver(request, role, result, outputs)
        return ended(result.exit_code, result.error), reviews, outputs

    def _review_prompt(self, task: Task, round_number: int, report: str) -> str:
        criteria = f"What to check:\n{task.review.prompt}\n\n" if task.review.prompt else ""
        return (
            f"Review round {round_number} of task {task.id!r}, done by {task.role}.\n\n"
            f"Their task:\n{task.prompt}\n\nTheir report:\n{report}\n\n{criteria}"
            f"Check the actual work (its deliverables in {out_dir(task.role, task.id)}, and the project files you can read), "
            "not only the report, and do not change it yourself. "
            "If there is nothing for you to review, pass it.\n"
            "End with one line exactly in this form; on revise, say what must change, specifically enough to act on:\n"
            f'{REVIEW_PREFIX}{{"verdict":"pass|revise","notes":"what must change"}}'
        )

    def _revision_prompt(self, task: Task, round_number: int, notes: str) -> str:
        return (
            f"Review round {round_number} of task {task.id!r}: {task.review.by} asked for changes:\n"
            f"{notes or '(no notes given)'}\n\nYour task was:\n{task.prompt}\n\n"
            "Make the requested changes, then report what you changed. If you disagree with a request, say why; "
            "the reviewer decides."
        )

    def _last_reset(self, task_id: str) -> dict | None:
        """The rerun that last reset `task_id`, if any."""
        return next((item for item in reversed(self.iterations) if task_id in item["reset"]), None)

    def _session(self, name: str, task_id: str) -> str:
        """One session per task and iteration: retries and review rounds continue it; other tasks and iterations start
        fresh, so they don't pay for or lean on transcripts that aren't theirs."""
        rerun = self._last_reset(task_id)
        return f"{self.run_id}-{name}-{task_id}" + (f"-i{rerun['iteration']}" if rerun else "")

    def _request_for(self, task: Task, role: Role, prompt: str, session: str | None = None) -> AgentRequest:
        model_plan = self.plan
        runtime = model_plan.runtime_for(task.role)
        try:  # A live edit can select another model, but clearing it must not select the CLI default.
            live = load_plan(plan_path(self.project_root))
            if task.role in live.roles:
                choice = live.runtime_for(task.role)
                if choice["cli"] == runtime["cli"] and (choice["model"] or "").strip():
                    model_plan, runtime = live, choice
        except PlanError:
            pass  # missing or mid-edit: keep what the run started with
        return AgentRequest(
            role_name=task.role,
            task=task,
            prompt=prompt,
            session_id=session or self._session(task.role, task.id),
            model=runtime["model"],
            cli=runtime["cli"],
            thinking=runtime["thinking"],
            system=tier_system_prompt(model_plan.tier_for(task.role), system_prompt(task.role, role, self._rules(task.role), self._facts(task.role))),
        )

    def _assign(self, state: GraphState, tasks: list[Task]) -> None:
        """Ask the coordinator which role does each ready task that has none. Running agents keep going meanwhile."""
        coordinator = self.plan.roles["coordinator"]
        roles = "\n".join(
            f"- {name}" + (f" ({role.instances} instances)" if role.instances > 1 else "") + f": {role.prompt} Writes: {list(role.permissions.write)}"
            for name, role in self.plan.roles.items()
        )
        listing = "\n".join(f"- {task.id}: {task.prompt}" + (f" Writes: {list(task.write)}" if task.write else "") for task in tasks)
        prompt = (
            f"Assign each of these ready tasks to the role best suited to do it.\n\nRoles:\n{roles}\n\nTasks:\n{listing}\n\n"
            "A task's own write paths must lie within its role's. For each task, emit one line exactly in this form:\n"
            f'{ASSIGN_PREFIX}{{"task":"task-id","role":"role-id"}}'
        )
        asked = Task("assign", "coordinator", prompt)
        request = self._request_for(asked, coordinator, prompt, session=f"{self.run_id}-coordinator-assign")
        result = self._run_agent(replace(request, prompt=prompt_for(request, coordinator, [], [], control=True)), coordinator)
        chosen = parse_assignments(result.output) if result.ok else {}
        for task in tasks:
            role = chosen.get(task.id)
            assigned = replace(task, role=role)
            if not result.ok:
                problem = result.error or f"agent exited with status {result.exit_code}"
            elif role is None:
                problem = "no role chosen"
            else:
                problem = task_problem(assigned, self.plan.roles)
            if problem:
                state["blocked"].append(task.id)
                self.store.activity.emit(
                    "task_blocked",
                    role="coordinator",
                    task=task.id,
                    detail=f"the coordinator gave it no valid role ({problem}); add a role to the task in plan.json and continue",
                )
                continue
            self.tasks[task.id] = assigned
            self.assignments[task.id] = role
            self.store.activity.emit("task_assigned", role=role, task=task.id, detail="by the coordinator")
        self._persist(state)

    def _rerun(self, state: GraphState, gate: str, target: str, reason: str, note: str = "") -> None:
        """Start a new iteration: `target` runs again, and so does every task after it, except those _keep_unchanged finds
        nothing new for. Nothing is deleted; history is kept."""
        before = ancestors(self.tasks.values())
        reset = {target} | {task_id for task_id, upstream in before.items() if target in upstream}
        iteration = self._iteration() + 1
        self.iterations.append(
            {"iteration": iteration, "gate": gate, "from": target, "reason": reason, "note": note, "reset": sorted(reset), "time": time.time()}
        )
        self.reset_at.update(dict.fromkeys(reset, iteration))
        running = {task.id for task, *_ in self.running.values()}
        for task_id in reset:
            self.failures.pop(task_id, None)
            self.questions.pop(task_id, None)
            self._drop_notes(task_id)  # guidance for the superseded attempt
            if task_id not in running:  # a running one is moved once it finishes
                self._set_aside(task_id)
        state["completed"] = [task_id for task_id in state["completed"] if task_id not in reset]
        state["pending"] = [task_id for task_id in self.tasks if task_id not in state["completed"]]
        state["blocked"] = [task_id for task_id in state["blocked"] if task_id not in reset]
        self.store.activity.emit("rerun", role=self.tasks[gate].role, task=gate, detail=f"iteration {iteration}: back to {target}: {reason}")

    def _set_aside(self, task_id: str) -> None:
        """Move the out folder of a task a rerun reset: declared outputs keep their names, so the superseded ones move aside.

        Only here, not when the task starts, so a retry within an iteration keeps the work of its earlier attempt."""
        task, rerun = self.tasks[task_id], self._last_reset(task_id)
        if task.role is None or rerun is None:
            return
        out = self.project_root / out_dir(task.role, task_id)
        kept = out.with_name(f"{out.name}.before-iteration-{rerun['iteration']}")
        if out.exists() and not kept.exists():
            out.rename(kept)

    def _drop_notes(self, task_id: str) -> None:
        self.notes.pop(task_id, None)
        self.note_basis.pop(task_id, None)

    def _decide(self, state: GraphState, decision: str) -> None:
        """Apply a person's answer to the proposed rerun."""
        proposal, self.proposal = self.proposal, None
        gate = proposal["gate"]
        state["blocked"] = [task_id for task_id in state["blocked"] if task_id != gate]
        if decision == "approve":
            self._rerun(state, gate, proposal["from"], proposal["reason"], proposal.get("note", ""))
        else:
            state["completed"].append(gate)
            state["pending"] = [task_id for task_id in state["pending"] if task_id != gate]
            for item in self.findings:
                if item["gate"] == gate and item["status"] == "blocking":
                    item.update(status="withdrawn", why="the user kept the results")
            self.store.activity.emit("rerun_rejected", role=self.tasks[gate].role, task=gate, detail=f"kept the results instead of going back to {proposal['from']}")
        self._persist(state)

    def _command_prompt(self, text: str, state: GraphState, active: dict[str, AttemptControl]) -> str:
        listing = []
        for task in self.tasks.values():
            status = "running" if task.id in active else "pending"
            if task.id in state["completed"]:
                status = "done"
            elif task.id in state["blocked"]:
                status = "held"
            listing.append(f"- {task.id} ({task.role}, {status}): {_clip(task.prompt, 300)}")
            if task.review:
                listing.append(f"  Reviewed by {task.review.by}")
            if latest := self.notes.get(task.id):
                listing.append(f"  Guidance: {latest[-1]}")
        return (
            f"From the user, a live command for this run:\n{text}\n\n"
            f"Iteration {self._iteration()}. Current tasks:\n" + "\n".join(listing) + "\n\n"
            "Answer the user briefly. Act only through final marker lines, never by editing files or signalling processes. "
            "Check .build_wheel/activity.jsonl for current tool activity if needed. You may add or change tasks as usual. "
            "Use a task change for a new definition; guidance alone cannot override the plan. "
            "To redirect a running task or guide a pending one, emit one line per target:\n"
            f'{STEER_PREFIX}{{"task":"task-id","mode":"after","note":"complete task-local guidance for the worker"}}\n'
            'Choose "after" to let its current CLI call finish, or "interrupt" to stop that task and its tools now '
            "when waiting is harmful or wasteful. Either replaces the in-flight result and returns the task to its worker "
            "with files intact and normal checks, including review. Changing a running task implies after. "
            "The worker sees only your latest note, not the command; include any still relevant guidance. "
            "Tell it how to resume from partial files without repeating irreversible actions. "
            "Do not target done or held tasks, skip approvals, or share unrelated context.\n"
            "A note ends with the attempt. Whatever in the command holds beyond it, such as how to write, which methods to use or what to leave out, "
            "make a rule, one line per part and set of roles:\n"
            f'{RULE_PREFIX}{{"roles":["role-id"],"text":"the user\'s exact words"}}\n'
            "Quote the command word for word, without the parts these roles must not know. Name every role whose work it shapes; whoever reviews that work or "
            "may send it back is told too. The rule stands in their system prompt from their next start to the end of the run, "
            "so also redirect a running task that must follow it now. "
            "The final gate checks every command against the finished work, and sends back work done before it.\n"
            "To stop new work and let running tasks finish, emit:\n"
            f'{DECISION_PREFIX}{{"action":"stop","reason":"why"}}\n'
            "If the command only asks a question and wants nothing done, answer it and emit this line alone, so the final gate has nothing to check:\n"
            f'{DECISION_PREFIX}{{"action":"answered"}}'
        )

    def _apply_commands(self, state: GraphState) -> None:
        """Only this scheduler thread applies the coordinator's replies. Workers keep running while it decides."""
        for text in self.store.take_commands(self.started_at):
            self.store.activity.emit("user_command", role="user", detail=text)
            if state["status"] != "running" or self.store.stop_requested() or "coordinator" not in self.plan.roles:
                self.store.activity.emit("command_failed", detail="the run is stopping or has no coordinator")
                continue
            self.commands.append(text)  # before anything can go wrong with it: the final gate checks it either way
            self._persist(state)
            active = {task.id: control for task, *_, control in self.running.values()}
            asked = Task(f"steer-{uuid.uuid4().hex[:8]}", "coordinator", self._command_prompt(text, state, active))
            session = f"{self.run_id}-steer"
            result = self._consult(asked, session)
            if not result.ok:
                self.store.activity.emit("command_failed", role="coordinator", detail=result.error or f"exit {result.exit_code}")
                continue
            output = result.report.strip() or result.output  # never act on drafts before the final response
            self.store.activity.emit("coordinator_response", role="coordinator", detail=output or "(no reply)")
            self._record_messages([output], asked, self.plan.roles["coordinator"])
            new_tasks, rejected = parse_task_requests(output, "coordinator", tuple(self.plan.roles), set(self.tasks))
            self._reject(asked, rejected)
            self._add_rules(output, text, asked)
            before = {key: self.tasks[key] for key in active}
            self._extend_plan(state, new_tasks, output, asked, session)
            # A new prerequisite (including work added under a running final gate) invalidates the old attempt.
            modes = {key: "after" for key in active if before[key] != self.tasks[key]}
            for line, value in marker_values(output, STEER_PREFIX):
                target = value.get("task") if isinstance(value, dict) else None
                if not isinstance(target, str) or target not in state["pending"] or target in state["blocked"]:
                    self._reject(asked, (f"expected a running or pending target: {line}",))
                    continue
                mode, note = value.get("mode"), value.get("note")
                if mode not in ("after", "interrupt") or not isinstance(note, str) or not note.strip():
                    self._reject(asked, (f"expected after or interrupt and a nonempty note: {line}",))
                    continue
                modes[target] = mode
                self.notes.setdefault(target, []).append(note.strip())
                self.note_basis[target] = _fingerprint(self.tasks[target].prompt)
            for target, mode in modes.items():
                detail = "next start"
                if control := active.get(target):
                    detail = "after the current call"
                    control.redirect.set()
                    if mode == "interrupt":
                        control.interrupt.set()
                        detail = "interrupt requested"
                self.store.activity.emit("task_steered", role="coordinator", task=target, detail=detail)
            for line, value in marker_values(output, DECISION_PREFIX):
                action = value.get("action") if isinstance(value, dict) else None
                acts = [item for prefix in (STEER_PREFIX, RULE_PREFIX, TASK_PREFIX, CHANGE_PREFIX) for item in marker_values(output, prefix)]
                if action == "stop":
                    self.store.request_stop()
                elif action == "answered" and not acts:
                    self.commands.remove(text)
                else:
                    self._reject(asked, (f"a live run decision is stop, or answered on its own: {line}",))
            self._persist(state)

    def _add_rules(self, output: str, command: str, asked: Task) -> None:
        """Keep the lasting parts of a live command as the user's rules. Only the user's own words get that authority."""
        for line, value in marker_values(output, RULE_PREFIX):
            try:
                rule = Rule.from_dict(value, self.plan.roles)
            except PlanError as exc:
                self._reject(asked, (f"{exc}: {line}",))
                continue
            if not rule.roles:
                self._reject(asked, (f"name the roles the rule is for: {line}",))
            elif " ".join(rule.text.split()) not in " ".join(command.split()):
                self._reject(asked, (f"a rule quotes the user's command word for word: {line}",))
            elif rule not in self.rules:
                self.rules.append(rule)
                self.store.activity.emit("rule_added", role="coordinator", detail=f"{rule.text} (for {', '.join(rule.roles)})")

    def _apply_replies(self, state: GraphState) -> None:
        """A person's answers, typed as a reply or written in the coordinator session that asked them (build-wheel attach).

        Their words reach the task's next attempts verbatim. The coordinator that asked hears the answer and decides how
        the task goes on; a task no coordinator asked about starts again now if it was waiting.
        """
        answers = [(task_id, [text] if text else [], False) for task_id, text in self.store.take_replies()]
        for task_id, record, live in self.store.attaches():
            if live:
                if task_id not in state["blocked"] and task_id not in state["completed"]:
                    state["blocked"].append(task_id)  # held for the person, not a deadlock
                continue
            self.store.end_attach(task_id)
            try:
                said = user_messages(Path(record["session_dir"]), record["session_id"])[record["turns"]:]
            except (KeyError, TypeError, OSError):
                said = []
            if said:
                answers.append((task_id, said, True))
            else:  # only possible after a killed attach, which couldn't say so itself
                self.store.activity.emit("user_detached", role="user", task=task_id, detail="closed its session without a reply")
        for task_id, said, in_session in answers:
            if task_id not in self.tasks or task_id in state["completed"]:
                self.store.activity.emit("marker_rejected", role="user", task=task_id, detail=f"answer to a finished or unknown task dropped: {' / '.join(said)}")
                continue
            self.replies.setdefault(task_id, []).extend(said)
            self._drop_notes(task_id)  # the person's answer supersedes the coordinator's earlier guidance
            self.failures.pop(task_id, None)  # fresh attempts, as start gives
            self.questions.pop(task_id, None)
            self.store.activity.emit("user_reply", role="user", task=task_id, detail=" / ".join(said) or "retry as is")
            if self.proposal and self.proposal["gate"] == task_id:
                continue  # that one waits for approve or reject
            state["blocked"] = [item for item in state["blocked"] if item != task_id]
            if asked_by := self.asked.pop(task_id, None):
                self._hear(state, self.tasks[task_id], asked_by, said, in_session)
        if answers:
            self._persist(state)

    def _input_waiting(self) -> bool:
        """Whether a person answered something the runner can apply without waiting for a running agent."""
        return (
            self.store.commands_waiting()
            or self.store.replies_waiting()
            or any(not live for _, _, live in self.store.attaches())
            or (self.proposal is not None and self.store.decision_path.exists())
        )

    def session_of(self, task_id: str) -> tuple[AgentRequest, Role, str | None]:
        """The request that resumes the coordinator session that handed `task_id` to a person, or the session the
        coordinator's own task ran in, so the person can talk with the coordinator; and the coordinator task working on
        that instance right now, if any. KeyError when no coordinator asked about it."""
        self._state()  # tasks the coordinator added or assigned, and who asked about what
        task, coordinator = self.tasks[task_id], self.plan.roles.get("coordinator")
        if coordinator and task_id in self.asked:
            asked = Task(f"answer-{task_id}", "coordinator", "")
            role = effective_role(coordinator, asked)
            request = self._request_for(asked, role, "", session=self.asked[task_id]["session"])
        elif coordinator and task.role == "coordinator":
            role = effective_role(coordinator, task)
            request = self._request_for(task, role, "")
        else:
            raise KeyError(task_id)
        instance, unfinished = 1, {}  # unfinished: task -> the instance its latest run is on
        try:
            for line in self.store.activity.path.read_text().splitlines():
                event = json.loads(line)
                if event.get("event") == "task_started":
                    unfinished[event.get("task")] = number = event.get("instance") or 1
                    if event.get("task") == request.task.id:
                        instance = number
                elif event.get("event") in ("task_completed", "task_failed", "task_blocked", "task_superseded"):
                    unfinished.pop(event.get("task"), None)
        except (OSError, json.JSONDecodeError):
            pass  # no log yet, or a line still being written
        busy = next(
            (other for other, number in unfinished.items() if other in self.tasks and self.tasks[other].role == "coordinator" and number == instance),
            None,
        )
        return request, role, busy if self.store.runner_alive() else None

    def _reject(self, task: Task, reasons: tuple[str, ...]) -> None:
        """Marker lines the runtime dropped are logged, so nobody mistakes a dropped message or task for a sent one."""
        for reason in reasons:
            self.store.activity.emit("marker_rejected", role=task.role, task=task.id, detail=reason)

    def _record_messages(self, outputs: list[str], task: Task, role: Role) -> None:
        """Send the messages in an agent's outputs, one per review round. A later round's messages to a recipient replace
        the earlier rounds', so a revised result doesn't arrive beside the claims it superseded."""
        latest: dict[str, list[Message]] = {}
        for output in outputs:
            messages, rejected = parse_messages(output, task.role, role.permissions.contact)
            self._reject(task, rejected)
            for recipient in dict.fromkeys(item.recipient for item in messages):
                latest[recipient] = [item for item in messages if item.recipient == recipient]
        for message in (item for group in latest.values() for item in group):
            message = self.messages.add(message)
            self.store.activity.emit(
                "message_sent",
                role=message.sender,
                task=task.id,
                to=message.recipient,
                detail=message.body,
                message_id=message.message_id,
            )

    def _collect(self, state: GraphState) -> GraphState:
        """Wait for any running agent to finish and record what it did, or for a person's answer to apply."""
        while not (done := wait(self.running, timeout=1, return_when=FIRST_COMPLETED).done):
            if self._input_waiting():
                return state  # launch applies it; agents keep running, and a later collect records them
        if self.store.commands_waiting():
            return state  # let a command received during the attempt act before its result is committed
        future = next(iter(done))
        task, shown, started_in, _, control = self.running.pop(future)
        task_id, role = task.id, effective_role(self.plan.roles[task.role], task)
        if task != self.tasks[task_id]:
            self._withdraw_inputs(task, self.tasks[task_id])
        if self.reset_at.get(task_id, 0) > started_in:
            # A rerun reset it while it ran, so this result belongs to an iteration that no longer counts.
            self.store.activity.emit("task_superseded", role=task.role, task=task_id, detail="a rerun reset it while it ran")
            self._set_aside(task_id)
            self._persist(state)
            return state
        if control.redirect.is_set():
            # Still pending. No stale report, messages, gate verdict or failed attempt counts, even if it finished during the decision.
            self.store.activity.emit("task_superseded", role=task.role, task=task_id, detail="redirected by the coordinator")
            return state
        result, reviews, rounds = future.result()
        if result.report.strip():
            report = self.project_root / report_file(task_id)
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text(result.report.strip() + "\n")
        self._record_messages(rounds, task, role)
        if task.review:
            self._record_messages([review.output for review in reviews], replace(task, role=task.review.by), self.plan.roles[task.review.by])
        # A reviewer can ask for help even when the task owner is the coordinator.
        blocked = parse_blocked(result.output) if task.role == "coordinator" else None
        escalated = None if blocked else _stop_reason(result.output)
        if reviews and (reason := _stop_reason(reviews[-1].output)):
            escalated = f"reviewer {task.review.by}: {reason}"
        rerun = passed = None
        if task.gate and result.ok and not (blocked or escalated):
            # a gate fails closed: a missing, malformed or contradictory decision must not let the work through
            rerun, passed = first_marker(result.output, RERUN_PREFIX, "from"), first_marker(result.output, PASS_PREFIX, "reason")
            problem = None
            if bool(rerun) == bool(passed):
                problem = f"gate gave {'both' if rerun else 'neither'} {PASS_PREFIX.strip()} and {RERUN_PREFIX.strip()}; it needs exactly one, on its own line"
            elif rerun:
                self._extend_plan(state, (), result.output, task, self._session(task.role, task_id))  # may widen this gate's own targets
                target, reason = rerun["from"], str(rerun.get("reason") or "").strip() or "no reason given"
                note = str(rerun.get("note") or "").strip()
                allowed = self.tasks[task_id].gate.may_rerun_from
                if target not in allowed or target not in ancestors(self.tasks.values()).get(task_id, ()):
                    problem = f"rerun target {target!r} is not one of {list(allowed)} upstream of {task_id!r}"
            if not problem:
                try:
                    findings = self._judged(task_id, rerun or passed, bool(rerun))
                except PlanError as exc:
                    problem = str(exc)
            if problem:
                result, rerun = AgentResult(1, result.output, problem), None
        if result.ok or blocked or escalated:
            self.messages.mark_read(task.role, shown)  # a failed attempt is shown them again
        if passed and result.ok and task_id in self.shown and self.shown[task_id] != self._asks():
            self.store.activity.emit("task_superseded", role=task.role, task=task_id, detail="the user asked for more while it ran")
            self._persist(state)
            return state  # still pending: it judges again, with everything the user asked for
        if result.ok and (rerun or passed):
            self.findings = findings
        if rerun and task.gate.approve == "human":
            self.proposal = {"gate": task_id, "from": target, "reason": reason, **({"note": note} if note else {})}
            state["blocked"].append(task_id)
            self.store.activity.emit(
                "task_blocked",
                role=task.role,
                task=task_id,
                detail=f"approve going back to {target!r} ({reason}): build-wheel approve, or build-wheel reject to keep the results",
            )
        elif rerun:
            self._rerun(state, task_id, target, reason, note)
            self._watch(state, task_id, target)
        elif blocked:
            state["blocked"].append(task_id)
            self.store.activity.emit("task_blocked", role=task.role, task=task.id, detail=blocked)
        elif result.ok and not escalated:
            new_tasks, rejected = parse_task_requests(result.output, task.role, tuple(self.plan.roles), set(self.tasks))
            self._reject(task, rejected)
            new_tasks = tuple(replace(item, depends_on=tuple(dict.fromkeys((*item.depends_on, task.id)))) for item in new_tasks)
            self._extend_plan(state, new_tasks, result.output, task, self._session(task.role, task_id))
            state.setdefault("completed", []).append(task_id)
            state["pending"] = [item for item in state.get("pending", []) if item != task_id]
            basis = self.basis.pop(task_id, "")
            outputs = self._delivery(task, self.project_root / out_dir(task.role, task_id)) if basis else {}
            self.done[task_id] = {"time": time.time(), "basis": basis, "outputs": outputs}
            detail = f"passed: {passed['reason']}" if passed else ""
            if left := sum(item["gate"] == task_id and item["status"] == "minor" for item in self.findings):
                detail += f" ({left} minor finding{'s' * (left != 1)} left open)"
            self.store.activity.emit("task_completed", role=task.role, task=task.id, detail=detail)
        else:
            asker = reviews[-1] if reviews and _stop_reason(reviews[-1].output) else result
            question = escalated and first_marker(asker.output, ESCALATE_PREFIX, "question")
            if question:
                self.questions[task_id] = self.questions.get(task_id, 0) + 1
                question = self.questions[task_id] <= MAX_ATTEMPTS  # one that keeps asking isn't helped by answers
            failure = f"{'asks' if question else 'escalated'}: {escalated}" if escalated else result.error or f"agent exited with status {result.exit_code}"
            self.failures[task_id] = self.failures.get(task_id, 0) + (not question)
            gave_up = self.failures[task_id] >= MAX_ATTEMPTS
            if gave_up:
                failure += f" (gave up after {MAX_ATTEMPTS} attempts)"
            if state["status"] != "running":
                pass  # the run is already winding down, so no decision
            elif gave_up:
                state["status"] = "failed"  # start nothing new; the running tasks finish
            elif self.store.stop_requested():
                state["status"] = "stopped"  # stop means after the running tasks, so skip the coordinator's decision
            else:
                state["current"] = task_id
            state["failure"] = failure
            if question:
                self.store.activity.emit("task_asked", role=task.role, task=task.id, detail=escalated)
            else:
                self.store.activity.emit("task_failed", role=task.role, task=task.id, detail=failure)
        self._persist(state)
        return state

    def _add_tasks(self, state: GraphState, tasks: list[Task], creator: Task) -> None:
        """Add the coordinator's new tasks that fit the roles and the outputs upstream of them; log the rest.

        A gate after all other work waits for them too, unless they wait for it, so the final verdict covers them."""
        pool = {**self.tasks, **{task.id: task for task in tasks}}
        before, known = ancestors(pool.values()), ancestors(self.tasks.values())
        finals = [
            task_id
            for task_id, task in self.tasks.items()
            if task.gate and task_id not in state.get("completed", []) and known.get(task_id, set()) >= set(self.tasks) - {task_id}
        ]
        for task in tasks:
            problem = task_problem(task, self.plan.roles) or interface_problem(task, pool, before.get(task.id, set()))
            if problem:
                self._reject(creator, (problem,))
                continue
            self.tasks[task.id] = task
            state.setdefault("pending", []).append(task.id)
            self.store.activity.emit("task_created", role=task.role, task=task.id, detail=f"by {creator.role}")
            for gate in finals:
                if gate not in before.get(task.id, set()):
                    self.added_depends[gate] = list(dict.fromkeys((*self.added_depends.get(gate, []), task.id)))
                    self.tasks[gate] = replace(self.tasks[gate], depends_on=tuple(dict.fromkeys((*self.tasks[gate].depends_on, task.id))))

    def _extend_plan(self, state: GraphState, new_tasks: tuple[Task, ...], output: str, by: Task, session: str) -> None:
        """Add the tasks in a reply, then apply its changes to existing ones, which may take the added tasks' outputs.

        The coordinator gets one more turn to correct rejected changes: work repeated on an unchanged plan costs far more."""
        self._add_tasks(state, list(new_tasks), by)
        if by.role != "coordinator":
            self._reject(by, tuple(f"only the coordinator can change tasks: {line}" for line, _ in marker_values(output, CHANGE_PREFIX)))
            return
        if not (problem := self._change_tasks(output)):
            return
        prompt = (
            f"None of your {CHANGE_PREFIX.strip()} lines took effect: {problem}\n"
            "Emit all the changes you still want again, corrected, or none to go on without them. The rest of your reply stands; do not repeat it."
        )
        fixed = self._consult(Task(by.id, "coordinator", prompt), session)
        if again := self._change_tasks(fixed.output) if fixed.ok else problem:
            self._reject(by, (f"plan change dropped: {again}",))

    def _change_tasks(self, output: str) -> str | None:
        """Apply the change lines in a coordinator's reply, all or none: why they can't apply, or None.

        They live in the run state, over the approved plan.json, which stays as audited."""
        tasks, reasons = dict(self.tasks), {}
        try:
            for line, value in marker_values(output, CHANGE_PREFIX):
                task_id = value.get("id") if isinstance(value, dict) else None
                if not isinstance(task_id, str) or task_id not in tasks:
                    return f"not a JSON object with the id of an existing task: {line}"
                tasks[task_id] = change_task(tasks[task_id], {key: item for key, item in value.items() if key not in ("id", "reason")})
                reasons[task_id] = str(value.get("reason") or "").strip() or "no reason given"
            if not reasons:
                return None
            Plan.from_dict({**self.plan.to_dict(), "tasks": [task.to_dict() for task in tasks.values()]})  # the plan's own rules
        except PlanError as exc:
            return str(exc)
        approved = {task.id: task for task in self.plan.tasks}
        if lost := lost_checks(self.tasks, tasks, set(approved)):
            return "; ".join(lost)
        running = {task.id for task, *_ in self.running.values()}
        for task_id, reason in reasons.items():
            old, new = self.tasks[task_id], tasks[task_id]
            if new.prompt != old.prompt:
                self._drop_notes(task_id)  # guidance for the old wording
            if task_id in self.added_depends:
                self.added_depends[task_id] = [item for item in self.added_depends[task_id] if item in new.depends_on]
            if task_id in approved:  # a task the coordinator added is saved whole already
                self.changed_tasks[task_id] = {"approved": approved[task_id].to_dict(), "task": new.to_dict()}
            if task_id not in running:  # a running one may still need them; collect withdraws them on exit
                self._withdraw_inputs(old, new)
            fields = [key for key, item in new.to_dict().items() if item != old.to_dict().get(key)]
            self.store.activity.emit("task_changed", role="coordinator", task=task_id, detail=f"{', '.join(fields) or 'nothing'}: {reason}")
        self.tasks = tasks
        return None

    def _withdraw_inputs(self, old: Task, new: Task) -> None:
        """Remove inputs no longer assigned before another attempt can see them."""
        if old.role is None:
            return
        inbox = self.project_root.resolve() / in_dir(old.role, old.id)
        kept = {name for names in new.inputs.values() for name in names}
        for name in {name for names in old.inputs.values() for name in names} - kept:
            target = inbox / name
            if target.resolve() == target:
                _remove(target)

    def _consult(self, asked: Task, session: str) -> AgentResult:
        """One turn of a coordinator control task in `session`."""
        role = effective_role(self.plan.roles["coordinator"], asked)
        request = self._request_for(asked, role, asked.prompt, session=session)
        return self._run_agent(replace(request, prompt=prompt_for(request, role, [], [], control=True)), role)

    def _ask(self, asked: Task, session: str, default: dict | None) -> tuple[AgentResult, tuple[Task, ...], dict | None]:
        """Run a coordinator control task: its result, the tasks it adds, and its decision, or `default` without one."""
        result = self._consult(asked, session)
        self._record_messages([result.output], asked, self.plan.roles["coordinator"])
        if not result.ok:
            return result, (), default
        new_tasks, rejected = parse_task_requests(result.output, "coordinator", tuple(self.plan.roles), set(self.tasks))
        self._reject(asked, rejected)
        decision = default
        if reason := parse_blocked(result.output):  # older coordinator sessions may use their normal handoff marker
            decision = {"action": "human", "reason": reason}
        for line, value in marker_values(result.output, DECISION_PREFIX):
            if isinstance(value, dict) and value.get("action") in ("retry", "human", "stop"):
                return result, new_tasks, value
            self._reject(asked, (f"action must be retry, human or stop: {line}",))
        return result, new_tasks, decision

    def _challenge(self, state: GraphState, failed: Task, situation: str, decision: dict) -> dict:
        """Before a person is interrupted, a fresh coordinator session looks for a way on: its retry, or `decision` confirmed."""
        reason = str(decision.get("reason") or "").strip() or state.get("failure", "")
        prompt = (
            f"The coordinator decided to hand task {failed.id!r} to the user: {reason}\n\n"
            "Take a second, independent look before the user is interrupted; you do not see the coordinator's reasoning.\n\n"
            + situation
            + "Look for a way on within the user's instructions and the approved permissions that the coordinator missed: "
            "a different approach, a tool, service or resource already available, a capability the user's instructions or "
            "configuration already grant, or a fix another role can make first. Check it where you can. "
            "Confirm the handoff only if the user alone can take the step.\n"
            "Emit one line exactly in one of these forms:\n"
            f'{DECISION_PREFIX}{{"action":"retry","note":"what the worker is told for its next attempt","after":[],"reopen":{{}}}}\n'
            f'{DECISION_PREFIX}{{"action":"human","reason":"why only the user can take this step"}}\n'
            + RETRY_RULES
        )
        asked = Task(f"challenge-{failed.id}", "coordinator", prompt)
        self.store.activity.emit("decision_challenged", role="coordinator", task=failed.id, detail=reason)
        session = f"{self.run_id}-coordinator-challenge-{uuid.uuid4().hex[:8]}"
        result, new_tasks, second = self._ask(asked, session, None)
        if not (second and second["action"] == "retry"):
            return decision  # a failed or unclear second look keeps the handoff, so a person is never skipped by mistake
        self._extend_plan(state, new_tasks, result.output, asked, session)
        return second

    def _situation(self, failed: Task, failure: str, state: GraphState) -> str:
        """The decision's brief: the failure, and the facts a fresh coordinator session would otherwise dig out of the
        run files, reading plan.json and the activity log whole for a few lines of each."""
        notes = "\n".join(f"- {note}" for note in self.notes.get(failed.id, [])) or "(none)"
        replies = "\n".join(f"- {reply}" for reply in self.replies.get(failed.id, []))
        holdings = self._holdings(failed) if failed.role and failed.outputs else ""
        entry = {key: value for key, value in failed.to_dict().items() if key not in ("id", "prompt")}
        paths = effective_role(self.plan.roles[failed.role], failed).permissions.to_dict() if failed.role in self.plan.roles else {}
        completed, held = state.get("completed", []), state.get("blocked", [])
        upstream = []
        for task_id in failed.depends_on:
            task = self.tasks.get(task_id)
            if task is None:
                continue
            shown = self._holdings(task) if task.role and task.outputs else ""
            upstream.append(
                f"- {task_id} ({task.role}), {'done' if task_id in completed else 'not done'}"
                + "".join(f"\n  {line}" for line in shown.splitlines())
            )
        running = sorted(task.id for task, *_ in self.running.values())
        waiting = [task_id for task_id in state.get("pending", []) if task_id not in {*running, *held, failed.id}]
        report_path = self.project_root / report_file(failed.id)
        report = report_path.read_text().strip()[-REPORT_CHARS:] if report_path.exists() else ""
        history = self._history(failed.id)
        return (
            f"Task {failed.id!r}, done by {failed.role}, needs your decision: {failure}\n\n"
            + (f"What its out folder holds now, as the runtime counts it, not as the worker reports it:\n{holdings}\n\n" if holdings else "")
            + f"Its prompt:\n{failed.prompt}\n\nIts plan entry besides the prompt: {json.dumps(entry)}\nIts role's paths and contacts: {json.dumps(paths)}\n\n"
            + ("The tasks it depends on:\n" + "\n".join(upstream) + "\n\n" if upstream else "")
            + f"The run, iteration {self._iteration()}: done: {', '.join(completed) or 'none'}; running: {', '.join(running) or 'none'}; "
            f"held for a person: {', '.join(held) or 'none'}; not started: {', '.join(waiting) or 'none'}\n\n"
            + (f"Findings of gates it is to act on, still open:\n{found}\n\n" if (found := self._open(failed)) else "")
            + (f"Its latest events, oldest first, tool calls aside:\n{history}\n\n" if history else "")
            + (f"Its worker's latest report:\n{report}\n\n" if report else "")
            + f"Notes the coordinator gave it before, oldest first; it sees only the newest:\n{notes}\n\n"
            + (f"The user's answers on this task, which its worker gets verbatim:\n{replies}\n\n" if replies else "")
            + "These facts come from .build_wheel/plan.json, state.json, activity.jsonl and reports/; open those only for what is missing here.\n\n"
        )

    def _history(self, task_id: str, limit: int = 30) -> str:
        """The task's latest events in the activity log, without tool calls and agents' running commentary."""
        try:
            lines = self.store.activity.path.read_text().splitlines()
        except OSError:
            return ""
        events: deque[dict] = deque(maxlen=limit)
        for line in lines:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue  # a line still being written
            if event.get("task") == task_id and event.get("event") not in ("agent_tool", "agent_text"):
                events.append(event)
        return "\n".join(
            f"- {time.strftime('%H:%M', time.localtime(event.get('time', 0)))} {event.get('event')} {event.get('role') or ''}: "
            + _clip(str(event.get("detail") or ""), 300)
            for event in events
        )

    def _holdings(self, task: Task) -> str:
        """Each declared output as it is on disk, with the folder's undeclared entries, so a decision rests on files."""
        out = self.project_root / out_dir(task.role, task.id)
        lines = []
        for name in task.outputs:
            path = out / name
            if path.is_dir():
                files = [item for item in path.rglob("*") if item.is_file()]
                parts = [f"{len(files)} files, {sum(item.stat().st_size for item in files):,} bytes"]
                parts += [f"{sub.name}/ {sum(item.is_file() for item in sub.rglob('*'))} files" for sub in sorted(path.iterdir()) if sub.is_dir()]
                lines.append(f"- {name}/: {'; '.join(parts)}")
            else:
                lines.append(f"- {name}: {path.stat().st_size:,} bytes" if path.is_file() else f"- {name}: missing")
        other = sorted(item.name for item in out.iterdir() if item.name not in task.outputs) if out.is_dir() else []
        return "\n".join(lines + ([f"- not declared: {', '.join(other)}"] if other else []))

    def _recover(self, state: GraphState) -> GraphState:
        """Ask the coordinator how a failed or escalated task goes on. Other agents keep running meanwhile."""
        failed = self.tasks[state["current"]]
        state["current"] = None
        coordinator = self.plan.roles.get("coordinator")
        if coordinator is None:
            state["status"] = "failed"
            return state
        situation = self._situation(failed, state.get("failure", "unknown"), state)
        prompt = (
            situation
            + "Assess the reported obstacle independently. Check the approved plan, existing inputs and permissions. "
            "Resolve it within your authority if possible, or arrange a fix and give the worker concrete retry instructions. "
            "Only request a human for a step that actually requires one, such as identity verification, consent or a reserved decision. "
            f"If a person must supply files, direct them to {manual_dir(failed.role, failed.id)}/, not the staged input directory. "
            "Do not request credentials in files or messages. The person answers you in this session or in text; "
            "you then decide again, and their words reach the worker verbatim.\n"
            + DECISION_FORMS
        )
        asked = Task(f"decide-{failed.id}", "coordinator", prompt)
        self.store.activity.emit("decision_requested", role="coordinator", task=failed.id)
        # a fresh session per decision, so earlier handoffs don't anchor this one; the prompt carries the history
        session = f"{self.run_id}-coordinator-decide-{uuid.uuid4().hex[:8]}"
        result, new_tasks, decision = self._ask(asked, session, {"action": "retry"})
        if not result.ok:
            if self.failures.get(failed.id):  # else nothing failed: a loop that isn't converging goes on as its gate asked
                state["status"] = "failed"
            self.store.activity.emit("decision_failed", role="coordinator", task=failed.id, detail=result.error)
            self._persist(state)
            return state
        self._extend_plan(state, new_tasks, result.output, asked, session)
        if decision["action"] == "human":
            decision = self._challenge(state, failed, situation, decision)
        if decision["action"] == "human":  # the person answers this session, which knows the whole situation
            self.asked[failed.id] = {"session": session, "reason": str(decision.get("reason") or "").strip() or state.get("failure", "")}
        self._apply_decision(state, failed, asked, decision, state.get("failure", ""))
        return state

    def _hear(self, state: GraphState, failed: Task, asked_by: dict, said: list[str], in_session: bool) -> None:
        """The coordinator that handed `failed` to a person hears their answer in that session and decides how it goes on."""
        if in_session:
            heard = "The user answered you in this session; their messages are above."
        else:
            heard = "The user answered:\n" + ("\n".join(f"- {text}" for text in said) or "- (nothing typed: they took the step you asked for)")
        prompt = (
            self._situation(failed, f"you handed it to the user: {asked_by.get('reason', '')}", state)
            + f"{heard}\n\nDecide now how {failed.id!r} goes on, as the user wants it. Their words reach its worker verbatim, "
            "and any task you reopen.\n"
            + DECISION_FORMS
        )
        asked = Task(f"answer-{failed.id}", "coordinator", prompt)
        self.store.activity.emit("decision_requested", role="coordinator", task=failed.id)
        result, new_tasks, decision = self._ask(asked, asked_by["session"], {"action": "retry"})
        if not result.ok:  # the user's words still reach the worker, as a typed reply always did
            self.store.activity.emit("decision_failed", role="coordinator", task=failed.id, detail=result.error)
        else:
            self._extend_plan(state, new_tasks, result.output, asked, asked_by["session"])
        if decision["action"] == "human":
            self.asked[failed.id] = {**asked_by, "reason": str(decision.get("reason") or "").strip() or asked_by.get("reason", "")}
        self._apply_decision(state, failed, asked, decision, asked_by.get("reason", ""))

    def _apply_decision(self, state: GraphState, failed: Task, asked: Task, decision: dict, failure: str) -> None:
        """Stop the run, hold `failed` for a person, or retry it, after any prerequisite and with any upstream task reopened."""
        failed = self.tasks[failed.id]  # as the decision may have changed it
        text = {key: str(decision.get(key) or "").strip() for key in ("note", "reason")}
        if decision["action"] == "stop":
            state["status"] = "failed"
            self.store.activity.emit("decision_stopped", role="coordinator", task=failed.id, detail=text["reason"])
        elif decision["action"] == "human":
            state["blocked"].append(failed.id)
            self.store.activity.emit("task_blocked", role=failed.role, task=failed.id, detail=text["reason"] or failure)
        else:
            reopen = decision.get("reopen") if isinstance(decision.get("reopen"), dict) else {}
            upstream = ancestors(self.tasks.values()).get(failed.id, set())
            valid = {target for target in reopen if target in upstream and target in state["completed"]}
            self._reject(asked, tuple(f"can't reopen {target!r}: not a completed task upstream of {failed.id!r}" for target in reopen if target not in valid))
            for target in (task.id for task in run_order(self.tasks.values()) if task.id in valid):  # upstream first, so each keeps its own note
                note = str(reopen[target] or "").strip()
                self._rerun(state, failed.id, target, note or f"reopened to unblock {failed.id}", note)
                # the user's answers on the blocked task carry their authority to the task that acts on them
                self.replies[target] = list(dict.fromkeys((*self.replies.get(target, []), *self.replies.get(failed.id, []))))
            before = ancestors(self.tasks.values())
            after = [item for item in decision.get("after", []) if isinstance(item, str)] if isinstance(decision.get("after"), list) else []
            waits = [item for item in after if item in self.tasks and failed.id not in before.get(item, set()) | {item}]
            self._reject(asked, tuple(f"can't make {failed.id!r} wait for {item!r}: unknown, or it waits for {failed.id!r}" for item in after if item not in waits))
            if waits:
                self.added_depends[failed.id] = list(dict.fromkeys((*self.added_depends.get(failed.id, []), *waits)))
                self.tasks[failed.id] = replace(failed, depends_on=tuple(dict.fromkeys((*failed.depends_on, *waits))))
            if text["note"]:
                self.notes.setdefault(failed.id, []).append(text["note"])
                self.note_basis[failed.id] = _fingerprint(failed.prompt)
            self.store.activity.emit("decision_retry", role="coordinator", task=failed.id, detail=text["note"])
        self._persist(state)

    def _route_after_launch(self, state: GraphState) -> str:
        return "collect" if self.running else "finish"

    def _route_after_collect(self, state: GraphState) -> str:
        return "recover" if state.get("current") else "launch"

    def _finish(self, state: GraphState) -> GraphState:
        state["current"] = None
        self._persist(state)
        for _ in self.store.take_commands(self.started_at):
            self.store.activity.emit("command_failed", detail="run ended before the coordinator could take the command")
        self.store.activity.emit("run_finished", detail=state.get("status", "unknown"))
        self.store.clear_stop()
        return state

    def graph(self):
        builder = StateGraph(GraphState)
        builder.add_node("launch", self._launch)
        builder.add_node("collect", self._collect)
        builder.add_node("recover", self._recover)
        builder.add_node("finish", self._finish)
        builder.add_edge(START, "launch")
        builder.add_conditional_edges("launch", self._route_after_launch)
        builder.add_conditional_edges("collect", self._route_after_collect)
        builder.add_edge("recover", "launch")
        builder.add_edge("finish", END)
        return builder.compile()

    def run(self) -> GraphState:
        self.store.activity.emit("run_started", detail=self.run_id)
        # no limit: each role runs at most its instances, so that many workers always suffice
        workers = self.plan.parallel or sum(role.instances for role in self.plan.roles.values())
        with ThreadPoolExecutor(max_workers=workers) as self.pool:
            # langgraph 0.2 (allowed by pyproject) stops at 25 steps by default; each task takes two or three.
            return self.graph().invoke(self._state(), {"recursion_limit": 10_000})
