from __future__ import annotations

import json
import time
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from .activity import RunStore, atomic_json_write
from .models import Plan, Role, Task
from .runner import AgentRequest, AgentResult, AgentRunner, Message, parse_task_requests, prompt_for


MAX_ATTEMPTS = 3  # runs of one task per start; after that the run fails instead of looping through recovery


class GraphState(TypedDict, total=False):
    current: str | None
    completed: list[str]
    pending: list[str]
    status: str
    failure: str


class MessageStore:
    def __init__(self, root: Path):
        self.path = root / ".build_wheel" / "messages.json"

    def load(self) -> list[dict[str, str]]:
        if not self.path.exists():
            return []
        return json.loads(self.path.read_text())

    def add(self, message: Message) -> None:
        messages = self.load()
        messages.append({"sender": message.sender, "recipient": message.recipient, "body": message.body})
        atomic_json_write(self.path, messages)  # a crash mid-write must not corrupt every inbox

    def for_role(self, role: str) -> list[Message]:
        return [
            Message(item["sender"], item["recipient"], item["body"])
            for item in self.load()
            if item["recipient"] == role
        ]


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

    def _state(self) -> GraphState:
        persisted = self.store.load()
        completed = list(persisted.get("completed", []))
        for raw_task in persisted.get("dynamic_tasks", []):
            task = Task.from_dict(raw_task)
            if task.id not in self.tasks:
                self.tasks[task.id] = task
        pending = [task_id for task_id in self.tasks if task_id not in completed]
        return {"current": None, "completed": completed, "pending": pending, "status": "running"}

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

    def _select(self, state: GraphState) -> GraphState:
        if self.store.stop_requested():
            state["status"] = "stopped"
            state["current"] = None
            return state
        completed = set(state.get("completed", []))
        for task_id in state.get("pending", []):
            task = self.tasks[task_id]
            if set(task.depends_on).issubset(completed):
                state["current"] = task_id
                self.store.activity.emit("task_started", role=task.role, task=task.id)
                return state
        if state.get("pending"):
            state["status"] = "blocked"
            self.store.activity.emit("deadlock", detail="no pending task has satisfied dependencies")
        else:
            state["status"] = "completed"
        state["current"] = None
        return state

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

    def _record_messages(self, result: AgentResult, task_id: str) -> None:
        for message in result.messages:
            self.messages.add(message)
            self.store.activity.emit("message_sent", role=message.sender, task=task_id, to=message.recipient, detail=message.body)

    def _execute(self, state: GraphState) -> GraphState:
        task_id = state["current"]
        if not task_id:
            return state
        task = self.tasks[task_id]
        role = self.plan.roles[task.role]
        inbox = self.messages.for_role(task.role)
        request = self._request_for(task, role, task.prompt)
        request = AgentRequest(
            role_name=request.role_name,
            task=request.task,
            prompt=prompt_for(request, role, inbox),
            session_id=request.session_id,
            model=request.model,
            cli=request.cli,
        )
        result = self.runner.run(request, role, self.project_root, self.project_root / ".build_wheel")
        self._record_messages(result, task.id)
        if result.ok:
            for new_task in parse_task_requests(result.output, task.role, tuple(self.plan.roles), set(self.tasks)):
                if task.id not in new_task.depends_on:
                    new_task = Task(new_task.id, new_task.role, new_task.prompt, (*new_task.depends_on, task.id))
                self.tasks[new_task.id] = new_task
                state.setdefault("pending", []).append(new_task.id)
                self.store.activity.emit("task_created", role=new_task.role, task=new_task.id, detail=f"by {task.role}")
            state.setdefault("completed", []).append(task_id)
            state["pending"] = [item for item in state.get("pending", []) if item != task_id]
            self.store.activity.emit("task_completed", role=task.role, task=task.id)
            state["status"] = "running"
            state["current"] = None
        else:
            # `current` stays set: _recover must know which task failed.
            failure = result.error or f"agent exited with status {result.exit_code}"
            self.failures[task_id] = self.failures.get(task_id, 0) + 1
            if self.failures[task_id] >= MAX_ATTEMPTS:
                failure += f" (gave up after {MAX_ATTEMPTS} attempts)"
                state["status"] = "failed"
            elif self.store.stop_requested():
                state["status"] = "stopped"  # stop means after this task, so skip the recovery agent
            else:
                state["status"] = "recovering"
            state["failure"] = failure
            self.store.activity.emit("task_failed", role=task.role, task=task.id, detail=failure)
        self._persist(state)
        return state

    def _recover(self, state: GraphState) -> GraphState:
        task_id = state.get("current")
        if not task_id:
            state["status"] = "failed"
            return state
        failed_task = self.tasks[task_id]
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
        request = self._request_for(recovery_task, recovery_role, recovery_task.prompt)
        request = AgentRequest(
            role_name="recovery",
            task=recovery_task,
            prompt=prompt_for(request, recovery_role, self.messages.for_role("recovery")),
            session_id=f"{self.run_id}-recovery",
            model=request.model,
            cli=request.cli,
        )
        result = self.runner.run(request, recovery_role, self.project_root, self.project_root / ".build_wheel")
        self._record_messages(result, recovery_task.id)
        if not result.ok:
            state["status"] = "failed"
            self.store.activity.emit("recovery_failed", role="recovery", task=failed_task.id, detail=result.error)
            self._persist(state)
            return state
        action = "continue"
        lines = (line.strip() for line in result.output.splitlines())
        marker = next((line for line in lines if line.startswith("BUILD_WHEEL_RECOVERY ")), "")
        if marker:
            try:
                action = json.loads(marker.removeprefix("BUILD_WHEEL_RECOVERY ")).get("action", "continue")
            except json.JSONDecodeError:
                action = "continue"
        if action == "stop":
            state["status"] = "failed"
            self.store.activity.emit("recovery_stopped", role="recovery", task=failed_task.id)
        else:
            state["status"] = "running"
            self.store.activity.emit("recovery_retry", role="recovery", task=failed_task.id)
        self._persist(state)
        return state

    def _route_after_select(self, state: GraphState) -> str:
        if state.get("current"):
            return "execute"
        return "finish"

    def _route_after_execute(self, state: GraphState) -> str:
        if state.get("status") == "recovering":
            return "recover"
        if state.get("status") == "running":
            return "select"
        return "finish"

    def _route_after_recovery(self, state: GraphState) -> str:
        if state.get("status") == "running":
            return "select"
        return "finish"

    def _finish(self, state: GraphState) -> GraphState:
        state["current"] = None
        self._persist(state)
        self.store.activity.emit("run_finished", detail=state.get("status", "unknown"))
        self.store.clear_stop()
        return state

    def graph(self):
        builder = StateGraph(GraphState)
        builder.add_node("select", self._select)
        builder.add_node("execute", self._execute)
        builder.add_node("recover", self._recover)
        builder.add_node("finish", self._finish)
        builder.add_edge(START, "select")
        builder.add_conditional_edges("select", self._route_after_select)
        builder.add_conditional_edges("execute", self._route_after_execute)
        builder.add_conditional_edges("recover", self._route_after_recovery)
        builder.add_edge("finish", END)
        return builder.compile()

    def run(self) -> GraphState:
        self.store.activity.emit("run_started", detail=self.run_id)
        # langgraph 0.2 (allowed by pyproject) stops at 25 steps by default; each task takes two or three.
        return self.graph().invoke(self._state(), {"recursion_limit": 10_000})
