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
from .models import Plan, Role, Task, ancestors, covers, effective_role, task_problem
from .plan import PLAN_DIR
from .runner import (
    ASSIGN_PREFIX,
    RECOVERY_PREFIX,
    RERUN_PREFIX,
    REVIEW_PREFIX,
    AgentRequest,
    AgentResult,
    AgentRunner,
    Message,
    first_marker,
    marker_values,
    parse_assignments,
    parse_blocked,
    parse_messages,
    parse_review,
    parse_task_requests,
    prompt_for,
)


MAX_ATTEMPTS = 3  # runs of one task per start; after that the run fails instead of looping through recovery
REPORT_CHARS = 4000  # the tail of a worker's report that its reviewer sees; the work itself is in the project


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
        # each task run: its task, how many new messages it was shown, the iteration it started in, its role instance
        self.running: dict[Future, tuple[Task, int, int, int]] = {}
        self.pool: ThreadPoolExecutor | None = None
        self.assignments: dict[str, str] = {}  # task id -> the role the coordinator picked for it
        self.iterations: list[dict] = []  # each rerun: its gate, where it went back to, why, and the tasks it reset
        self.proposal: dict | None = None  # a rerun waiting for a person to approve or reject it
        self.reset_at: dict[str, int] = {}  # task id -> iteration that last reset it; older runs of it are superseded

    def _iteration(self) -> int:
        return len(self.iterations) + 1

    def _state(self) -> GraphState:
        persisted = self.store.load()
        completed = list(persisted.get("completed", []))
        for raw_task in persisted.get("dynamic_tasks", []):
            task = Task.from_dict(raw_task)
            if task.id not in self.tasks:
                self.tasks[task.id] = task
        self.assignments = dict(persisted.get("assignments", {}))
        for task_id, role in self.assignments.items():
            if task_id in self.tasks and self.tasks[task_id].role is None:  # a role written into the plan since wins
                self.tasks[task_id] = replace(self.tasks[task_id], role=role)
        self.iterations = list(persisted.get("iterations", []))
        self.proposal = persisted.get("proposal")
        pending = [task_id for task_id in self.tasks if task_id not in completed]
        blocked = [self.proposal["gate"]] if self.proposal else []  # it waits for a person's decision, not a rerun
        return {"current": None, "completed": completed, "pending": pending, "blocked": blocked, "status": "running"}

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
                "assignments": self.assignments,
                "iteration": self._iteration(),
                "iterations": self.iterations,
                "proposal": self.proposal,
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
        """Start every task whose dependencies are done, up to runtime.parallel, unless it conflicts with a running one."""
        if state["status"] == "running" and self.store.stop_requested():
            state["status"] = "stopped"  # start nothing new; the running tasks finish
        if self.proposal and (decision := self.store.take_decision()):
            self._decide(state, decision)
        if state["status"] == "running":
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
                if len(busy) >= self.plan.parallel:
                    break
                if task.role is None or task_id in state["blocked"] or not self._fits(task, busy):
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
        role = effective_role(self.plan.roles[task.role], task)
        used = {instance for other, _, _, instance in self.running.values() if other.role == task.role}
        instance = min(set(range(1, role.instances + 1)) - used)
        earlier, new = self.messages.for_role(task.role, task.collaboration_id)
        rerun = next((item for item in reversed(self.iterations) if task.id in item["reset"]), None)
        if rerun:
            task = replace(
                task,
                prompt=f"This is iteration {rerun['iteration']} of the run: {rerun['gate']} sent the work back to "
                f"{rerun['from']!r}: {rerun['reason']}\nResults of this task from earlier iterations are superseded. "
                "Keep them for the record, put the new results alongside, and say what changed.\n\n" + task.prompt,
            )
        request = self._request_for(task, role, task.prompt, instance=instance)
        request = replace(request, prompt=prompt_for(request, role, new, earlier))
        self.store.activity.emit("task_started", role=task.role, task=task.id, instance=instance if role.instances > 1 else None)
        self.running[self.pool.submit(self._run_task, request, role)] = (self.tasks[task.id], len(new), self._iteration(), instance)

    def _run_agent(self, request: AgentRequest, role: Role) -> AgentResult:
        try:
            return self.runner.run(request, role, self.project_root, self.project_root / ".build_wheel")
        except Exception as exc:  # a runner bug must fail this task, not abandon the agents still running in other threads
            return AgentResult(1, "", f"runner error: {exc!r}")

    def _run_task(self, request: AgentRequest, role: Role) -> tuple[AgentResult, list[AgentResult]]:
        """Run the task's agent and, when the task has a review, its reviewer, round after round until a pass.

        Rounds are unlimited. The worker keeps its session, so it revises with its own context; the reviewer has one
        session per task, so reviews of tasks running side by side don't mix. Returns the worker's result, its
        outputs from every round joined, and the reviewer's results, recorded by the caller on the main thread.
        """
        result = self._run_agent(request, role)
        task, review = request.task, request.task.review
        if review is None:
            return result, []
        reviewer = self.plan.roles[review.by]
        outputs: list[str] = [result.output]
        reviews: list[AgentResult] = []
        round_number = 0
        while result.ok and not parse_blocked(result.output):
            round_number += 1
            report = result.output.strip()[-REPORT_CHARS:] or "(no report)"
            asked = Task(task.id, review.by, self._review_prompt(task, round_number, report), collaboration_id=task.collaboration_id)
            verdict_request = self._request_for(asked, reviewer, asked.prompt, session=f"{self.run_id}-{review.by}-review-{task.id}")
            verdict_result = self._run_agent(replace(verdict_request, prompt=prompt_for(verdict_request, reviewer, [], [])), reviewer)
            reviews.append(verdict_result)
            joined = "\n".join(outputs)
            if not verdict_result.ok:
                return AgentResult(verdict_result.exit_code, joined, f"reviewer {review.by} failed in round {round_number}: {verdict_result.error}"), reviews
            if parse_blocked(verdict_result.output):
                return AgentResult(0, joined, ""), reviews  # the caller blocks the task on the reviewer's reason
            verdict = parse_review(verdict_result.output)
            if verdict is None:
                return AgentResult(1, joined, f"reviewer {review.by} gave no {REVIEW_PREFIX.strip()} verdict in round {round_number}"), reviews
            self.store.activity.emit(
                "review_round", role=review.by, task=task.id, detail=f"round {round_number}: {verdict[0]}" + (f": {verdict[1]}" if verdict[1] else "")
            )
            if verdict[0] == "pass":
                return AgentResult(0, joined, ""), reviews
            if self.store.stop_requested():
                return AgentResult(1, joined, f"stopped after review round {round_number}"), reviews
            revision = replace(task, prompt=self._revision_prompt(task, round_number, verdict[1]))
            revision_request = replace(request, task=revision)
            result = self._run_agent(replace(revision_request, prompt=prompt_for(revision_request, role, [], [])), role)
            outputs.append(result.output)
        return AgentResult(result.exit_code, "\n".join(outputs), result.error), reviews

    def _review_prompt(self, task: Task, round_number: int, report: str) -> str:
        criteria = f"What to check:\n{task.review.prompt}\n\n" if task.review.prompt else ""
        return (
            f"Review round {round_number} of task {task.id!r}, done by {task.role}.\n\n"
            f"Their task:\n{task.prompt}\n\nTheir report:\n{report}\n\n{criteria}"
            "Check the actual work in the project, not only the report, and do not change it yourself. "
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

    def _request_for(
        self, task: Task, role: Role, prompt: str, model: str | None = None, instance: int = 1, session: str | None = None
    ) -> AgentRequest:
        runtime = self.plan.role_runtime.get(task.role, {})
        cli = runtime.get("cli") or self.plan.default_cli
        selected_model = model if model is not None else (runtime.get("model") or self.plan.default_model)
        return AgentRequest(
            role_name=task.role,
            task=task,
            prompt=prompt,
            # instance 1 keeps the plain name, so runs started before instances existed resume their sessions
            session_id=session or (f"{self.run_id}-{task.role}" if instance == 1 else f"{self.run_id}-{task.role}-{instance}"),
            model=selected_model,
            cli=cli,
        )

    def _assign(self, state: GraphState, tasks: list[Task]) -> None:
        """Ask the coordinator which role does each ready task that has none. Running agents keep going meanwhile."""
        coordinator = self.plan.roles["coordinator"]
        roles = "\n".join(
            f"- {name}" + (f" ({role.instances} instances)" if role.instances > 1 else "") + f": {role.prompt} Writes: {list(role.permissions.write)}"
            for name, role in self.plan.roles.items()
            if name != "recovery"
        )
        listing = "\n".join(f"- {task.id}: {task.prompt}" + (f" Writes: {list(task.write)}" if task.write else "") for task in tasks)
        prompt = (
            f"Assign each of these ready tasks to the role best suited to do it.\n\nRoles:\n{roles}\n\nTasks:\n{listing}\n\n"
            "A task's own write paths must lie within its role's. For each task, emit one line exactly in this form:\n"
            f'{ASSIGN_PREFIX}{{"task":"task-id","role":"role-id"}}'
        )
        asked = Task("assign", "coordinator", prompt)
        request = self._request_for(asked, coordinator, prompt, session=f"{self.run_id}-coordinator-assign")
        result = self._run_agent(replace(request, prompt=prompt_for(request, coordinator, [], [])), coordinator)
        chosen = parse_assignments(result.output) if result.ok else {}
        for task in tasks:
            role = chosen.get(task.id)
            assigned = replace(task, role=role)
            if not result.ok:
                problem = result.error or f"agent exited with status {result.exit_code}"
            elif role is None:
                problem = "no role chosen"
            elif role == "recovery":
                problem = "recovery only decides on failures"
            else:
                problem = task_problem(assigned, self.plan.roles, self.plan.collaborations)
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

    def _rerun(self, state: GraphState, gate: str, target: str, reason: str) -> None:
        """Start a new iteration: `target` and every task after it run again. Nothing is deleted; history is kept."""
        before = ancestors(self.tasks.values())
        reset = {target} | {task_id for task_id, upstream in before.items() if target in upstream}
        iteration = self._iteration() + 1
        self.iterations.append({"iteration": iteration, "gate": gate, "from": target, "reason": reason, "reset": sorted(reset), "time": time.time()})
        self.reset_at.update(dict.fromkeys(reset, iteration))
        for task_id in reset:
            self.failures.pop(task_id, None)
        state["completed"] = [task_id for task_id in state["completed"] if task_id not in reset]
        state["pending"] = [task_id for task_id in self.tasks if task_id not in state["completed"]]
        state["blocked"] = [task_id for task_id in state["blocked"] if task_id not in reset]
        self.store.activity.emit("rerun", role=self.tasks[gate].role, task=gate, detail=f"iteration {iteration}: back to {target}: {reason}")

    def _decide(self, state: GraphState, decision: str) -> None:
        """Apply a person's answer to the proposed rerun."""
        proposal, self.proposal = self.proposal, None
        gate = proposal["gate"]
        state["blocked"] = [task_id for task_id in state["blocked"] if task_id != gate]
        if decision == "approve":
            self._rerun(state, gate, proposal["from"], proposal["reason"])
        else:
            state["completed"].append(gate)
            state["pending"] = [task_id for task_id in state["pending"] if task_id != gate]
            self.store.activity.emit("rerun_rejected", role=self.tasks[gate].role, task=gate, detail=f"kept the results instead of going back to {proposal['from']}")
        self._persist(state)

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
        task, shown, started_in, _ = self.running.pop(future)
        task_id, role = task.id, effective_role(self.plan.roles[task.role], task)
        result, reviews = future.result()
        if self.reset_at.get(task_id, 0) > started_in:
            # A rerun reset it while it ran, so this result belongs to an iteration that no longer counts.
            self.store.activity.emit("task_superseded", role=task.role, task=task_id, detail="a rerun reset it while it ran")
            self._persist(state)
            return state
        self._record_messages(result, task, role)
        if task.review:
            for review in reviews:
                self._record_messages(review, replace(task, role=task.review.by), self.plan.roles[task.review.by])
        blocked = parse_blocked(result.output) or next(filter(None, (parse_blocked(review.output) for review in reviews)), None)
        rerun = first_marker(result.output, RERUN_PREFIX, "from") if task.gate and result.ok and not blocked else None
        if rerun:
            target, reason = rerun["from"], str(rerun.get("reason") or "").strip() or "no reason given"
            if target not in task.gate.may_rerun_from or target not in ancestors(self.tasks.values()).get(task_id, ()):
                self._reject(task, (f"rerun target {target!r} is not one of {list(task.gate.may_rerun_from)} upstream of {task_id!r}",))
                rerun = None
        if result.ok or blocked:
            self.messages.mark_read(task.role, shown, task.collaboration_id)  # a failed attempt is shown them again
        if rerun and task.gate.approve == "human":
            self.proposal = {"gate": task_id, "from": target, "reason": reason}
            state["blocked"].append(task_id)
            self.store.activity.emit(
                "task_blocked",
                role=task.role,
                task=task_id,
                detail=f"approve going back to {target!r} ({reason}): build-wheel approve, or build-wheel reject to keep the results",
            )
        elif rerun:
            self._rerun(state, task_id, target, reason)
        elif blocked:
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
                dependencies = new_task.depends_on if task.id in new_task.depends_on else (*new_task.depends_on, task.id)
                new_task = replace(new_task, depends_on=dependencies, collaboration_id=new_task.collaboration_id or task.collaboration_id)
                problem = task_problem(new_task, self.plan.roles, self.plan.collaborations)
                if problem:
                    self._reject(task, (problem,))
                    continue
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
