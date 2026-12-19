from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any


class PlanError(ValueError):
    """Raised when a build_wheel plan is invalid."""


def rooted_path(value: str) -> str:
    """Normalize a project-relative path and reject paths that escape it."""
    if not isinstance(value, str) or not value:
        raise PlanError("permission paths must be non-empty strings")
    if "\\" in value or value.startswith("~") or value.startswith("/"):
        raise PlanError(f"permission path must be project-relative: {value!r}")
    if ".." in value.split("/"):
        raise PlanError(f"permission path escapes the project: {value!r}")
    normalized = str(PurePosixPath(value))
    return "." if normalized in ("", ".") else normalized.rstrip("/")


def covers(parent: str, child: str) -> bool:
    """Whether permission path `parent` includes project path `child`."""
    return parent in (".", child) or child.startswith(parent + "/")


def string_list(value: Any, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise PlanError(f"{field_name} must be a list of strings")
    return tuple(value)


@dataclass(frozen=True)
class Permissions:
    read: tuple[str, ...] = ()
    write: tuple[str, ...] = ()
    contact: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, value: Any) -> "Permissions":
        if not isinstance(value, dict):
            raise PlanError("permissions must be an object")
        read = tuple(rooted_path(item) for item in string_list(value.get("read", []), "read"))
        write = tuple(rooted_path(item) for item in string_list(value.get("write", []), "write"))
        contact = string_list(value.get("contact", []), "contact")
        # A writer must be able to inspect the files it edits.
        effective_read = tuple(dict.fromkeys((*read, *write)))
        return cls(read=effective_read, write=write, contact=contact)

    def to_dict(self) -> dict[str, list[str]]:
        return {"read": list(self.read), "write": list(self.write), "contact": list(self.contact)}


@dataclass(frozen=True)
class Role:
    prompt: str
    permissions: Permissions
    instances: int = 1  # agent sessions of this role that may work at once, each on its own task

    @classmethod
    def from_dict(cls, value: Any) -> "Role":
        if not isinstance(value, dict) or not isinstance(value.get("prompt"), str):
            raise PlanError("role must contain a prompt string")
        if not value["prompt"].strip():
            raise PlanError("role prompt must not be empty")
        instances = value.get("instances", 1)
        if type(instances) is not int or instances < 1:
            raise PlanError("role instances must be a whole number of at least 1")
        return cls(prompt=value["prompt"], permissions=Permissions.from_dict(value.get("permissions", {})), instances=instances)

    def to_dict(self) -> dict[str, Any]:
        return {"prompt": self.prompt, "permissions": self.permissions.to_dict(), **({"instances": self.instances} if self.instances != 1 else {})}


@dataclass(frozen=True)
class Collaboration:
    id: str
    owner: str
    participants: tuple[str, ...]
    max_messages: int = 50

    @classmethod
    def from_dict(cls, collaboration_id: str, value: Any) -> "Collaboration":
        if not isinstance(collaboration_id, str) or not collaboration_id.strip():
            raise PlanError("collaboration ids must be non-empty strings")
        if not isinstance(value, dict):
            raise PlanError(f"collaboration {collaboration_id!r} must be an object")
        owner = value.get("owner")
        if not isinstance(owner, str) or not owner.strip():
            raise PlanError(f"collaboration {collaboration_id!r} needs a non-empty owner")
        participants = string_list(value.get("participants", []), f"collaboration {collaboration_id}.participants")
        if not participants or owner not in participants:
            raise PlanError(f"collaboration {collaboration_id!r} owner must be one of its participants")
        if len(set(participants)) != len(participants):
            raise PlanError(f"collaboration {collaboration_id!r} participants must be unique")
        max_messages = value.get("max_messages", 50)
        if type(max_messages) is not int or max_messages < 1:
            raise PlanError(f"collaboration {collaboration_id!r}.max_messages must be a whole number of at least 1")
        return cls(collaboration_id, owner, tuple(participants), max_messages)

    def to_dict(self) -> dict[str, Any]:
        return {"owner": self.owner, "participants": list(self.participants), "max_messages": self.max_messages}


@dataclass(frozen=True)
class Review:
    """Another role reviews the task's work inside the task, round after round, until it passes."""

    by: str
    prompt: str = ""  # what to check for this task, on top of the reviewer's role prompt

    @classmethod
    def from_dict(cls, task_id: str, value: Any) -> "Review":
        if not isinstance(value, dict) or not isinstance(value.get("by"), str) or not value["by"].strip():
            raise PlanError(f"task {task_id!r}.review needs a reviewer role in `by`")
        prompt = value.get("prompt", "")
        if not isinstance(prompt, str):
            raise PlanError(f"task {task_id!r}.review.prompt must be a string")
        return cls(value["by"], prompt)

    def to_dict(self) -> dict[str, Any]:
        return {"by": self.by, **({"prompt": self.prompt} if self.prompt else {})}


APPROVALS = ("human", "auto")


@dataclass(frozen=True)
class Gate:
    """The task may send the work back: rerun one of these upstream tasks and everything after it."""

    may_rerun_from: tuple[str, ...]
    approve: str = "human"  # human: a person approves each rerun before it takes effect

    @classmethod
    def from_dict(cls, task_id: str, value: Any) -> "Gate":
        if not isinstance(value, dict):
            raise PlanError(f"task {task_id!r}.gate must be an object")
        targets = string_list(value.get("may_rerun_from", []), f"task {task_id}.gate.may_rerun_from")
        if not targets:
            raise PlanError(f"task {task_id!r}.gate.may_rerun_from must name at least one task")
        approve = value.get("approve", "human")
        if approve not in APPROVALS:
            raise PlanError(f"task {task_id!r}.gate.approve must be one of {list(APPROVALS)}")
        return cls(targets, approve)

    def to_dict(self) -> dict[str, Any]:
        return {"may_rerun_from": list(self.may_rerun_from), "approve": self.approve}


@dataclass(frozen=True)
class Task:
    id: str
    role: str | None  # None: the coordinator picks the role once the dependencies are done
    prompt: str
    depends_on: tuple[str, ...] = ()
    collaboration_id: str | None = None
    write: tuple[str, ...] = ()  # narrows the role's write paths for this task, so tasks of one role can run side by side
    review: Review | None = None
    gate: Gate | None = None

    @classmethod
    def from_dict(cls, value: Any) -> "Task":
        if not isinstance(value, dict):
            raise PlanError("each task must be an object")
        task_id, role, prompt = value.get("id"), value.get("role"), value.get("prompt")
        if not all(isinstance(item, str) and item.strip() for item in (task_id, prompt)):
            raise PlanError("each task needs non-empty id and prompt strings")
        if role is not None and (not isinstance(role, str) or not role.strip()):
            raise PlanError(f"task {task_id!r}.role must be a non-empty string, or omitted for the coordinator to choose")
        depends_on = string_list(value.get("depends_on", []), f"task {task_id}.depends_on")
        collaboration_id = value.get("collaboration_id")
        if collaboration_id is not None and (not isinstance(collaboration_id, str) or not collaboration_id.strip()):
            raise PlanError(f"task {task_id!r}.collaboration_id must be a string or null")
        write = tuple(rooted_path(item) for item in string_list(value.get("write", []), f"task {task_id}.write"))
        review = Review.from_dict(task_id, value["review"]) if value.get("review") is not None else None
        gate = Gate.from_dict(task_id, value["gate"]) if value.get("gate") is not None else None
        return cls(task_id, role, prompt, depends_on, collaboration_id, write, review, gate)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            **({"role": self.role} if self.role else {}),
            "prompt": self.prompt,
            "depends_on": list(self.depends_on),
            **({"collaboration_id": self.collaboration_id} if self.collaboration_id else {}),
            **({"write": list(self.write)} if self.write else {}),
            **({"review": self.review.to_dict()} if self.review else {}),
            **({"gate": self.gate.to_dict()} if self.gate else {}),
        }


def task_problem(task: Task, roles: dict[str, Role], collaborations: dict[str, Collaboration]) -> str | None:
    """Why `task` can't run with these roles, or None. Shared by plan loading, coordinator-added tasks and assignment."""
    if task.role is not None and task.role not in roles:
        return f"task {task.id!r} uses unknown role {task.role!r}"
    if task.role is not None:
        outside = [path for path in task.write if not any(covers(own, path) for own in roles[task.role].permissions.write)]
        if outside:
            return f"task {task.id!r} writes outside its role {task.role!r}: {outside}"
    if task.review is not None:
        if task.review.by not in roles:
            return f"task {task.id!r} is reviewed by unknown role {task.review.by!r}"
        if task.review.by == task.role:
            return f"task {task.id!r} can't be reviewed by its own role {task.role!r}"
    if task.collaboration_id is not None:
        collaboration = collaborations.get(task.collaboration_id)
        if collaboration is None:
            return f"task {task.id!r} uses unknown collaboration {task.collaboration_id!r}"
        if task.role is not None and task.role not in collaboration.participants:
            return f"task {task.id!r} role {task.role!r} is not a participant in collaboration {task.collaboration_id!r}"
    return None


def effective_role(role: Role, task: Task) -> Role:
    """The role as this task runs it: a task's own write paths replace the role's, and stay readable."""
    if not task.write:
        return role
    permissions = Permissions(tuple(dict.fromkeys((*role.permissions.read, *task.write))), task.write, role.permissions.contact)
    return Role(role.prompt, permissions, role.instances)


def run_order(tasks: Iterable[Task]) -> list[Task]:
    """Tasks in the order RunEngine starts them with runtime.parallel 1: always the first one whose dependencies are done.

    Tasks that can never run (dependency cycle or unknown dependency) are left out.
    """
    pending, done, order = list(tasks), set(), []
    while task := next((item for item in pending if set(item.depends_on) <= done), None):
        order.append(task)
        done.add(task.id)
        pending.remove(task)
    return order


def ancestors(tasks: Iterable[Task]) -> dict[str, set[str]]:
    """Each task's direct and indirect dependencies: the tasks sure to have finished before it starts."""
    result: dict[str, set[str]] = {}
    for task in run_order(tasks):  # dependencies come first
        result[task.id] = set(task.depends_on).union(*(result.get(item, set()) for item in task.depends_on))
    return result


@dataclass(frozen=True)
class Plan:
    brief: str
    acceptance: tuple[str, ...]
    default_cli: str
    default_model: str | None
    role_runtime: dict[str, dict[str, str | None]]
    roles: dict[str, Role]
    tasks: tuple[Task, ...]
    parallel: int = 3
    version: int = 1
    collaborations: dict[str, Collaboration] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, value: Any) -> "Plan":
        if not isinstance(value, dict):
            raise PlanError("plan must be an object")
        if value.get("version", 1) != 1:
            raise PlanError("unsupported plan version")
        project, runtime = value.get("project", {}), value.get("runtime", {})
        if not isinstance(project, dict) or not isinstance(runtime, dict):
            raise PlanError("project and runtime must be objects")
        brief = project.get("brief", "")
        if not isinstance(brief, str) or not brief.strip():
            raise PlanError("project.brief must be a non-empty string")
        acceptance = string_list(project.get("acceptance", []), "project.acceptance")
        if not acceptance:
            raise PlanError("project.acceptance must contain at least one check")
        default_cli = runtime.get("cli", "pi")
        if not isinstance(default_cli, str) or not default_cli.strip():
            raise PlanError("runtime.cli must be a non-empty string")
        default_model = runtime.get("model")
        if default_model is not None and not isinstance(default_model, str):
            raise PlanError("runtime.model must be a string or null")
        parallel = runtime.get("parallel", 3)
        if type(parallel) is not int or parallel < 1:  # type(), because bool is an int
            raise PlanError("runtime.parallel must be a whole number of at least 1")
        raw_overrides = runtime.get("overrides", {})
        if not isinstance(raw_overrides, dict):
            raise PlanError("runtime.overrides must be an object")
        role_runtime: dict[str, dict[str, str | None]] = {}
        for role_name, override in raw_overrides.items():
            if not isinstance(role_name, str) or not isinstance(override, dict):
                raise PlanError("runtime.overrides must map role names to objects")
            if any(key not in {"cli", "model"} for key in override):
                raise PlanError(f"unsupported runtime override for role {role_name!r}")
            if any(value is not None and not isinstance(value, str) for value in override.values()):
                raise PlanError(f"runtime override for role {role_name!r} must contain strings or null")
            role_runtime[role_name] = {key: value for key, value in override.items()}
        raw_roles = value.get("roles")
        if not isinstance(raw_roles, dict) or not raw_roles:
            raise PlanError("roles must be a non-empty object")
        roles = {name: Role.from_dict(role) for name, role in raw_roles.items()}
        if any(not isinstance(name, str) or not name.strip() for name in roles):
            raise PlanError("role names must be non-empty strings")
        unknown_overrides = set(role_runtime) - set(roles)
        if unknown_overrides:
            raise PlanError(f"runtime overrides use unknown roles: {sorted(unknown_overrides)}")
        for name, role in roles.items():
            unknown = set(role.permissions.contact) - set(roles)
            if unknown:
                raise PlanError(f"role {name!r} contacts unknown roles: {sorted(unknown)}")
        raw_collaborations = value.get("collaborations", {})
        if not isinstance(raw_collaborations, dict):
            raise PlanError("collaborations must be an object")
        collaborations = {
            collaboration_id: Collaboration.from_dict(collaboration_id, collaboration)
            for collaboration_id, collaboration in raw_collaborations.items()
        }
        for collaboration_id, collaboration in collaborations.items():
            unknown = set(collaboration.participants) - set(roles)
            if unknown:
                raise PlanError(f"collaboration {collaboration_id!r} uses unknown roles: {sorted(unknown)}")

        raw_tasks = value.get("tasks", [])
        if not isinstance(raw_tasks, list):
            raise PlanError("tasks must be a list")
        tasks = tuple(Task.from_dict(task) for task in raw_tasks)
        task_ids = [task.id for task in tasks]
        if len(set(task_ids)) != len(task_ids):
            raise PlanError("task ids must be unique")
        task_set = set(task_ids)
        for task in tasks:
            problem = task_problem(task, roles, collaborations)
            if problem:
                raise PlanError(problem)
            unknown = set(task.depends_on) - task_set
            if unknown:
                raise PlanError(f"task {task.id!r} depends on unknown tasks: {sorted(unknown)}")
        if any(task.role is None for task in tasks) and "coordinator" not in roles:
            raise PlanError("tasks without a role need a coordinator role to assign them")
        runnable = {task.id for task in run_order(tasks)}
        if len(runnable) != len(tasks):
            raise PlanError(f"task dependencies form a cycle; these can never run: {sorted(task_set - runnable)}")
        before = ancestors(tasks)
        for task in tasks:
            outside = [target for target in (task.gate.may_rerun_from if task.gate else ()) if target not in before[task.id]]
            if outside:
                raise PlanError(f"task {task.id!r} may only rerun tasks it depends on, directly or not: {outside}")
        return cls(
            brief=brief,
            acceptance=acceptance,
            default_cli=default_cli,
            default_model=default_model,
            role_runtime=role_runtime,
            roles=roles,
            tasks=tasks,
            parallel=parallel,
            collaborations=collaborations,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "project": {"brief": self.brief, "acceptance": list(self.acceptance)},
            "runtime": {
                "cli": self.default_cli,
                "model": self.default_model,
                "parallel": self.parallel,
                "overrides": self.role_runtime,
            },
            "collaborations": {name: collaboration.to_dict() for name, collaboration in self.collaborations.items()},
            "roles": {name: role.to_dict() for name, role in self.roles.items()},
            "tasks": [task.to_dict() for task in self.tasks],
        }
