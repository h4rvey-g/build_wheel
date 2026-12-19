from __future__ import annotations

import json
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import replace
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from .activity import RunStore, atomic_json_write
from .models import Plan, Role, Task
from .plan import PLAN_DIR, covers
from .runner import (
    RECOVERY_PREFIX,
    AgentRequest,
    AgentResult,
    AgentRunner,
    Message,
    marker_values,
    parse_blocked,
    parse_messages,
    parse_task_requests,
    prompt_for,
)


MAX_ATTEMPTS = 3  # runs of one task per start; after that the run fails instead of looping through recovery


class GraphState(TypedDict, total=False):
    current: str | None  # a failed task waiting for the recovery role
    completed: list[str]
    pending: list[str]
    blocked: list[str]  # tasks waiting for a person; only tasks that depend on them wait too
    status: str
    failure: str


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
                "collaboration_id": message.collaboration_id,
                "in_reply_to": message.in_reply_to,
                "artifact_refs": list(message.artifact_refs),
            }
        )
        atomic_json_write(self.path, messages)  # a crash mid-write must not corrupt every inbox
        return message

    def count(self, collaboration_id: str) -> int:
        return sum(item.get("collaboration_id") == collaboration_id for item in self.load())

    def for_role(self, role: str, collaboration_id: str | None = None) -> tuple[list[Message], list[Message]]:
        """(earlier, new): messages to `role` in the collaboration, plus unscoped messages."""
        earlier: list[Message] = []
        new: list[Message] = []
        for item in self.load():
            if item["recipient"] != role:
                continue
            if collaboration_id is not None and item.get("collaboration_id") not in (None, collaboration_id):
                continue
            message = Message(
                sender=item["sender"],
                recipient=item["recipient"],
                body=item["body"],
                message_type=item.get("type", "message"),
                collaboration_id=item.get("collaboration_id"),
                in_reply_to=item.get("in_reply_to"),
                artifact_refs=tuple(item.get("artifact_refs", [])),
                message_id=item.get("message_id"),
            )
            (earlier if item.get("read") else new).append(message)
        return earlier, new

    def mark_read(self, role: str, count: int, collaboration_id: str | None = None) -> None:
        """Mark the first shown unread messages to `role` read."""
        if not count:
            return
        messages = self.load()
        for item in messages:
            if not count:
                break  # later messages arrived while the task ran; its next task must see them
            if item["recipient"] != role or item.get("read"):
                continue
            if collaboration_id is not None and item.get("collaboration_id") not in (None, collaboration_id):
                continue
            item["read"] = True
            count -= 1
        atomic_json_write(self.path, messages)


class RunEngine:
    def __init__(self, project_root: Path, plan: Plan, runner: AgentRunner, run_id: str, store: RunStore | None = None):
        self.project_root = project_root
        self.plan = plan
        self.runner = runner
        self.run_id = run_id
        self.store = store or RunStore(project_root)
        self.messages = MessageStore(project_root)
        self.tasks = {task.id: task for task in plan.tasks}
        self.failures: dict[str, int] = {}
        self.running: dict[Future, tuple[Task, int]] = {}  # each agent run: its task and how many new messages it was shown
        self.pool: ThreadPoolExecutor | None = None

    def _state(self) -> GraphState:
        persisted = self.store.load()
        completed = list(persisted.get("completed", []))
        for raw_task in persisted.get("dynamic_tasks", []):
            task = Task.from_dict(raw_task)
            if task.id not in self.tasks:
                self.tasks[task.id] = task
        pending = [task_id for task_id in self.tasks if task_id not in completed]
        return {"current": None, "completed": completed, "pending": pending, "blocked": [], "status": "running"}

    def _persist(self, state: GraphState) -> None:
        self.store.save(
            {
                "status": state.get("status", "unknown"),
                "run_id": self.run_id,
                "completed": state.get("completed", []),
                "pending": state.get("pending", []),
                "dynamic_tasks": [
                    task.to_dict() for task_id, task in self.tasks.items() if task_id not in {item.id for item in self.plan.tasks}
                ],
                "updated_at": time.time(),
            }
        )

    def _conflicts(self, task: Task, other: Task) -> bool:
        """Whether two tasks must not run at once: a role has one agent session, and two writers of a path would clash."""
        if task.role == other.role:
            return True
        first, second = (
            [path for path in self.plan.roles[item.role].permissions.write if not covers(PLAN_DIR, path)] for item in (task, other)
        )
        return any(covers(a, b) or covers(b, a) for a in first for b in second)

    def _launch(self, state: GraphState) -> GraphState:
        """Start every task whose dependencies are done, up to runtime.parallel, unless it conflicts with a running one."""
        if state["status"] == "running" and self.store.stop_requested():
            state["status"] = "stopped"  # start nothing new; the running tasks finish
        if state["status"] == "running":
            completed, held = set(state["completed"]), set(state["blocked"])
            busy = [task for task, _ in self.running.values()]
            for task_id in state["pending"]:
                task = self.tasks[task_id]
                if len(busy) >= self.plan.parallel:
                    break
                if task_id in held or not set(task.depends_on) <= completed or any(self._conflicts(task, other) for other in busy):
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

    def _start(self, task: Task) -> None:
        role = self.plan.roles[task.role]
        earlier, new = self.messages.for_role(task.role, task.collaboration_id)
        request = self._request_for(task, role, task.prompt)
        request = replace(request, prompt=prompt_for(request, role, new, earlier))
        self.store.activity.emit("task_started", role=task.role, task=task.id)
        self.running[self.pool.submit(self._run_agent, request, role)] = (task, len(new))

    def _run_agent(self, request: AgentRequest, role: Role) -> AgentResult:
        try:
            return self.runner.run(request, role, self.project_root, self.project_root / ".build_wheel")
        except Exception as exc:  # a runner bug must fail this task, not abandon the agents still running in other threads
            return AgentResult(1, "", f"runner error: {exc!r}")

    def _request_for(self, task: Task, role: Role, prompt: str, model: str | None = None) -> AgentRequest:
        runtime = self.plan.role_runtime.get(task.role, {})
        cli = runtime.get("cli") or self.plan.default_cli
        selected_model = model if model is not None else (runtime.get("model") or self.plan.default_model)
        return AgentRequest(
            role_name=task.role,
            task=task,
            prompt=prompt,
            session_id=f"{self.run_id}-{task.role}",
            model=selected_model,
            cli=cli,
        )

    def _reject(self, task: Task, reasons: tuple[str, ...]) -> None:
        """Marker lines the runtime dropped are logged, so nobody mistakes a dropped message or task for a sent one."""
        for reason in reasons:
            self.store.activity.emit("marker_rejected", role=task.role, task=task.id, detail=reason)

    def _record_messages(self, result: AgentResult, task: Task, role: Role) -> None:
        messages, rejected = parse_messages(
            result.output,
            task.role,
            role.permissions.contact,
            task.collaboration_id,
        )
        for message in messages:
            collaboration_id = message.collaboration_id or task.collaboration_id
            if collaboration_id is not None:
                collaboration = self.plan.collaborations.get(collaboration_id)
                if collaboration is None:
                    rejected = (*rejected, f"unknown collaboration {collaboration_id!r}")
                    continue
                if message.recipient not in collaboration.participants:
                    rejected = (*rejected, f"{message.recipient!r} is not a participant in collaboration {collaboration_id!r}")
                    continue
                if self.messages.count(collaboration_id) >= collaboration.max_messages:
                    self.store.activity.emit(
                        "collaboration_limit",
                        role=task.role,
                        task=task.id,
                        detail=f"message limit reached for {collaboration_id}",
                    )
                    continue
                message = replace(message, collaboration_id=collaboration_id)
            message = self.messages.add(message)
            self.store.activity.emit(
                "message_sent",
                role=message.sender,
                task=task.id,
                to=message.recipient,
                detail=message.body,
                collaboration_id=message.collaboration_id,
                message_id=message.message_id,
            )
        self._reject(task, rejected)

    def _collect(self, state: GraphState) -> GraphState:
        """Wait for any running agent to finish and record what it did."""
        future = next(iter(wait(self.running, return_when=FIRST_COMPLETED).done))
        task, shown = self.running.pop(future)
        task_id, role, result = task.id, self.plan.roles[task.role], future.result()
        self._record_messages(result, task, role)
        blocked = parse_blocked(result.output)
        if result.ok or blocked:
            self.messages.mark_read(task.role, shown, task.collaboration_id)  # a failed attempt is shown them again
        if blocked:
            # Only a person can unblock it, so recovery and retries would only spend agent time; `start` reruns the task.
            state["blocked"].append(task_id)
            self.store.activity.emit("task_blocked", role=task.role, task=task.id, detail=blocked)
        elif result.ok:
            new_tasks, rejected = parse_task_requests(
                result.output,
                task.role,
                tuple(self.plan.roles),
                set(self.tasks),
                tuple(self.plan.collaborations),
            )
            self._reject(task, rejected)
            for new_task in new_tasks:
                collaboration_id = new_task.collaboration_id or task.collaboration_id
                if collaboration_id is not None and new_task.role not in self.plan.collaborations[collaboration_id].participants:
                    self._reject(
                        task,
                        (f"role {new_task.role!r} is not a participant in collaboration {collaboration_id!r}",),
                    )
                    continue
                dependencies = new_task.depends_on if task.id in new_task.depends_on else (*new_task.depends_on, task.id)
                new_task = Task(
                    new_task.id,
                    new_task.role,
                    new_task.prompt,
                    dependencies,
                    collaboration_id,
                )
                self.tasks[new_task.id] = new_task
                state.setdefault("pending", []).append(new_task.id)
                self.store.activity.emit("task_created", role=new_task.role, task=new_task.id, detail=f"by {task.role}")
            state.setdefault("completed", []).append(task_id)
            state["pending"] = [item for item in state.get("pending", []) if item != task_id]
            self.store.activity.emit("task_completed", role=task.role, task=task.id)
        else:
            failure = result.error or f"agent exited with status {result.exit_code}"
            self.failures[task_id] = self.failures.get(task_id, 0) + 1
            gave_up = self.failures[task_id] >= MAX_ATTEMPTS
            if gave_up:
                failure += f" (gave up after {MAX_ATTEMPTS} attempts)"
            if state["status"] != "running":
                pass  # the run is already winding down, so no recovery
            elif gave_up:
                state["status"] = "failed"  # start nothing new; the running tasks finish
            elif self.store.stop_requested():
                state["status"] = "stopped"  # stop means after the running tasks, so skip the recovery agent
            else:
                state["current"] = task_id
            state["failure"] = failure
            self.store.activity.emit("task_failed", role=task.role, task=task.id, detail=failure)
        self._persist(state)
        return state

    def _recover(self, state: GraphState) -> GraphState:
        """Ask the recovery role whether to retry the failed task. Other agents keep running meanwhile."""
        failed_task = self.tasks[state["current"]]
        state["current"] = None
        recovery_role = self.plan.roles.get("recovery")
        if recovery_role is None:
            state["status"] = "failed"
            return state
        recovery_task = Task(
            id=f"recovery-{failed_task.id}",
            role="recovery",
            prompt=(
                f"Worker role {failed_task.role!r} failed task {failed_task.id!r}.\n"
                f"Failure: {state.get('failure', 'unknown')}\n"
                "Return one line: BUILD_WHEEL_RECOVERY {\"action\":\"continue\"} "
                "or BUILD_WHEEL_RECOVERY {\"action\":\"stop\"}."
            ),
        )
        earlier, new = self.messages.for_role("recovery")
        request = self._request_for(recovery_task, recovery_role, recovery_task.prompt)
        request = replace(request, prompt=prompt_for(request, recovery_role, new, earlier))
        result = self._run_agent(request, recovery_role)
        self._record_messages(result, recovery_task, recovery_role)
        if not result.ok:
            state["status"] = "failed"
            self.store.activity.emit("recovery_failed", role="recovery", task=failed_task.id, detail=result.error)
            self._persist(state)
            return state
        self.messages.mark_read("recovery", len(new))
        action = "continue"
        for line, value in marker_values(result.output, RECOVERY_PREFIX):
            if isinstance(value, dict) and value.get("action") in ("continue", "stop"):
                action = value["action"]
                break
            self._reject(recovery_task, (f"action must be continue or stop: {line}",))
        if action == "stop":
            state["status"] = "failed"
            self.store.activity.emit("recovery_stopped", role="recovery", task=failed_task.id)
        else:
            self.store.activity.emit("recovery_retry", role="recovery", task=failed_task.id)
        self._persist(state)
        return state

    def _route_after_launch(self, state: GraphState) -> str:
        return "collect" if self.running else "finish"

    def _route_after_collect(self, state: GraphState) -> str:
        return "recover" if state.get("current") else "launch"

    def _finish(self, state: GraphState) -> GraphState:
        state["current"] = None
        self._persist(state)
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
        with ThreadPoolExecutor(max_workers=self.plan.parallel) as self.pool:
            # langgraph 0.2 (allowed by pyproject) stops at 25 steps by default; each task takes two or three.
            return self.graph().invoke(self._state(), {"recursion_limit": 10_000})
