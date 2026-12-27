from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from typing import Any


class PlanError(ValueError):
    """Raised when a build_wheel plan is invalid."""


PLAN_DIR = ".build_wheel"  # the plan, run state, messages and every cell: whoever reads it sees the whole job
# The auditor runs before any project task and has its own required model.
TIERS = ("smart", "fast", "alternative", "dirty")


def parse_tiers(value: Any, where: str) -> dict[str, dict[str, str]]:
    """{model type: {"model": ..., "thinking": ...}}, without empty values."""
    if not isinstance(value, dict):
        raise PlanError(f"{where} must be an object")
    tiers: dict[str, dict[str, str]] = {}
    for tier, entry in value.items():
        if tier not in TIERS:
            raise PlanError(f"{where} has an unknown model type {tier!r}; use {', '.join(TIERS)}")
        if not isinstance(entry, dict) or any(key not in ("model", "thinking") or not isinstance(item, (str, type(None))) for key, item in entry.items()):
            raise PlanError(f"{where}.{tier} must be an object with a model and a thinking string")
        tiers[tier] = {key: item for key, item in entry.items() if item}
    return tiers


def cell(role_name: str) -> str:
    """A role's compartment: its own workspace, shared only by its instances."""
    return f"{PLAN_DIR}/cells/{role_name}"


def in_dir(role_name: str, task_id: str) -> str:
    return f"{cell(role_name)}/in/{task_id}"


def manual_dir(role_name: str, task_id: str) -> str:
    """Files supplied by a person, separate from staged upstream outputs."""
    return f"{cell(role_name)}/manual/{task_id}"


def out_dir(role_name: str, task_id: str) -> str:
    return f"{cell(role_name)}/out/{task_id}"


def report_file(task_id: str) -> str:
    """The latest report of a task's agent, for the person watching; under the run folder, so core only."""
    return f"{PLAN_DIR}/reports/{task_id}.md"


def path_name(value: Any, what: str) -> str:
    """Role names and task ids become folder names in the cells."""
    if not isinstance(value, str) or not value.strip() or "/" in value or value in (".", ".."):
        raise PlanError(f"{what} must be a non-empty string without '/': {value!r}")
    return value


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
    tier: str | None = None  # its model type, one of TIERS; None: the plan's default model

    @classmethod
    def from_dict(cls, value: Any) -> "Role":
        if not isinstance(value, dict) or not isinstance(value.get("prompt"), str):
            raise PlanError("role must contain a prompt string")
        if not value["prompt"].strip():
            raise PlanError("role prompt must not be empty")
        instances = value.get("instances", 1)
        if type(instances) is not int or instances < 1:
            raise PlanError("role instances must be a whole number of at least 1")
        tier = value.get("tier")
        if tier is not None and tier not in TIERS:
            raise PlanError(f"role tier must be one of {', '.join(TIERS)}, not {tier!r}")
        return cls(prompt=value["prompt"], permissions=Permissions.from_dict(value.get("permissions", {})), instances=instances, tier=tier)

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt": self.prompt,
            **({"tier": self.tier} if self.tier else {}),
            "permissions": self.permissions.to_dict(),
            **({"instances": self.instances} if self.instances != 1 else {}),
        }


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
    write: tuple[str, ...] = ()  # narrows the role's write paths for this task, so tasks of one role can run side by side
    review: Review | None = None
    gate: Gate | None = None
    outputs: dict[str, str] = field(default_factory=dict)  # file in the task's out folder -> its format, units and quality bar
    inputs: dict[str, tuple[str, ...]] = field(default_factory=dict)  # upstream task -> the outputs of it this task gets

    @classmethod
    def from_dict(cls, value: Any) -> "Task":
        if not isinstance(value, dict):
            raise PlanError("each task must be an object")
        task_id, role, prompt = value.get("id"), value.get("role"), value.get("prompt")
        if not all(isinstance(item, str) and item.strip() for item in (task_id, prompt)):
            raise PlanError("each task needs non-empty id and prompt strings")
        path_name(task_id, "task id")
        if role is not None and (not isinstance(role, str) or not role.strip()):
            raise PlanError(f"task {task_id!r}.role must be a non-empty string, or omitted for the coordinator to choose")
        depends_on = string_list(value.get("depends_on", []), f"task {task_id}.depends_on")
        write = tuple(rooted_path(item) for item in string_list(value.get("write", []), f"task {task_id}.write"))
        review = Review.from_dict(task_id, value["review"]) if value.get("review") is not None else None
        gate = Gate.from_dict(task_id, value["gate"]) if value.get("gate") is not None else None
        outputs, inputs = value.get("outputs", {}), value.get("inputs", {})
        if not isinstance(outputs, dict) or not all(isinstance(spec, str) and spec.strip() for spec in outputs.values()):
            raise PlanError(f"task {task_id!r}.outputs must map file names to what each must contain")
        if not isinstance(inputs, dict):
            raise PlanError(f"task {task_id!r}.inputs must map upstream tasks to lists of their outputs")
        outputs = {output_name(task_id, name): spec for name, spec in outputs.items()}
        inputs = {
            source: tuple(output_name(task_id, name) for name in string_list(names, f"task {task_id}.inputs.{source}"))
            for source, names in inputs.items()
        }
        return cls(task_id, role, prompt, depends_on, write, review, gate, outputs, inputs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            **({"role": self.role} if self.role else {}),
            "prompt": self.prompt,
            "depends_on": list(self.depends_on),
            **({"write": list(self.write)} if self.write else {}),
            **({"review": self.review.to_dict()} if self.review else {}),
            **({"gate": self.gate.to_dict()} if self.gate else {}),
            **({"outputs": self.outputs} if self.outputs else {}),
            **({"inputs": {source: list(names) for source, names in self.inputs.items()}} if self.inputs else {}),
        }


@dataclass(frozen=True)
class Rule:
    """An instruction of the user that holds for the whole run, in the user's own words, or a fact of the job to tell."""

    text: str
    roles: tuple[str, ...] = ()  # the roles it is for; empty: every role

    @classmethod
    def from_dict(cls, value: Any, roles: Iterable[str], what: str = "rule") -> "Rule":
        if not isinstance(value, dict) or not isinstance(value.get("text"), str) or not value["text"].strip():
            raise PlanError(f"each {what} needs its words in `text`")
        names = string_list(value.get("roles", []), f"{what} roles")
        if unknown := set(names) - set(roles):
            raise PlanError(f"{what} {value['text']!r} is for unknown roles: {sorted(unknown)}")
        return cls(value["text"].strip(), names)

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, **({"roles": list(self.roles)} if self.roles else {})}


CHANGEABLE = ("prompt", "depends_on", "inputs", "outputs", "may_rerun_from")


def change_task(task: Task, fields: dict[str, Any]) -> Task:
    """`task` with these fields replaced. Who does it, its paths and its checks stay as the user approved them."""
    if not fields or set(fields) - set(CHANGEABLE):
        raise PlanError(f"task {task.id!r}: a change replaces one or more of {', '.join(CHANGEABLE)}, not {sorted(fields)}")
    if task.gate and "prompt" in fields:
        raise PlanError(f"task {task.id!r} is a gate, so its prompt stays as approved")
    entry = {**task.to_dict(), **fields}
    if "may_rerun_from" in entry:
        if not task.gate:
            raise PlanError(f"task {task.id!r} has no gate")
        entry["gate"] = {**entry["gate"], "may_rerun_from": entry.pop("may_rerun_from")}
    return Task.from_dict(entry)


def apply_changes(tasks: dict[str, Task], records: dict[str, dict]) -> dict[str, dict]:
    """Put the coordinator's saved changes over the approved tasks, in place, and return the ones that still hold.

    A change is void once the user rewrote its task in the plan, or removed a task it waits for."""
    held = {
        task_id: record
        for task_id, record in records.items()
        if task_id in tasks and tasks[task_id].to_dict() == record["approved"] and set(record["task"]["depends_on"]) <= set(tasks)
    }
    tasks.update({task_id: Task.from_dict(record["task"]) for task_id, record in held.items()})
    return held


def output_name(task_id: str, name: Any) -> str:
    """An output's path inside its task's out folder."""
    if not isinstance(name, str) or rooted_path(name) == ".":
        raise PlanError(f"task {task_id!r} names an output by an empty path: {name!r}")
    return rooted_path(name)


def task_problem(task: Task, roles: dict[str, Role]) -> str | None:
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
    return None


def interface_problem(task: Task, tasks: dict[str, Task], upstream: set[str]) -> str | None:
    """Why `task`'s inputs don't fit the outputs upstream of it, or None. `upstream`: the tasks it depends on, directly or not."""
    names: dict[str, str] = {}
    for source, wanted in task.inputs.items():
        if source not in upstream:
            return f"task {task.id!r} takes inputs from {source!r}, which it doesn't depend on"
        undeclared = [name for name in wanted if name not in tasks[source].outputs]
        if undeclared:
            return f"task {task.id!r} takes {undeclared} from {source!r}, which doesn't declare them as outputs"
        for name in wanted:
            if name in names:  # inputs land side by side in one folder, without their source's name
                return f"task {task.id!r} takes two inputs named {name!r}, from {names[name]!r} and {source!r}"
            names[name] = source
    return None


def is_core(role: Role) -> bool:
    """Core roles read the run folder, so they see the brief, the whole plan and every cell."""
    return any(covers(path, PLAN_DIR) for path in role.permissions.read)


def effective_role(role: Role, task: Task) -> Role:
    """The role as this task runs it: its own cell, plus the task's write paths in place of the role's, all readable."""
    own = cell(task.role)
    write = tuple(dict.fromkeys((*(task.write or role.permissions.write), own)))
    permissions = Permissions(tuple(dict.fromkeys((*role.permissions.read, *write))), write, role.permissions.contact)
    return replace(role, permissions=permissions)


def lost_checks(old: dict[str, Task], new: dict[str, Task], planned: set[str]) -> list[str]:
    """What tasks waited for in `old` and no longer do in `new`, where that skips a check: a gate or reviewed work, and
    anything at all for a gate after every `planned` task, whose verdict covers the whole run."""
    before, after = ancestors(old.values()), ancestors(new.values())
    checks = {task.id for task in old.values() if task.gate or task.review}
    lost = []
    for task_id, task in old.items():
        upstream = before.get(task_id, set())
        final = task.gate and upstream >= planned - {task_id}
        lost += [f"{task_id!r} no longer waits for {item!r}" for item in sorted((upstream if final else upstream & checks) - after.get(task_id, set()))]
    return lost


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
    parallel: int | None = None  # most tasks at once; None: as many as the roles' instances and write paths allow
    version: int = 1
    tiers: dict[str, dict[str, str]] = field(default_factory=dict)
    rules: tuple[Rule, ...] = ()
    need_to_know: tuple[Rule, ...] = ()  # facts of the job, each with the roles that are told it

    def tier_for(self, role: str) -> str | None:
        """A worker's explicit model or non-pi CLI supersedes its tier."""
        override = self.role_runtime.get(role, {})
        if override.get("model") or (override.get("cli") or self.default_cli) != "pi":
            return None
        return self.roles[role].tier if role in self.roles else None

    def runtime_for(self, role: str) -> dict[str, str | None]:
        """Resolve the worker from the plan alone, so a change to user defaults can't change an audited choice."""
        override = self.role_runtime.get(role, {})
        cli = override.get("cli") or self.default_cli
        tier = self.tier_for(role)
        entry = self.tiers.get(tier, {}) if tier else {}
        return {"cli": cli, "model": override.get("model") or entry.get("model") or self.default_model, "thinking": override.get("thinking") or entry.get("thinking")}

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
        parallel = runtime.get("parallel")
        if parallel is not None and (type(parallel) is not int or parallel < 1):  # type(), because bool is an int
            raise PlanError("runtime.parallel must be a whole number of at least 1, or left out for no limit")
        raw_overrides = runtime.get("overrides", {})
        if not isinstance(raw_overrides, dict):
            raise PlanError("runtime.overrides must be an object")
        role_runtime: dict[str, dict[str, str | None]] = {}
        for role_name, override in raw_overrides.items():
            if not isinstance(role_name, str) or not isinstance(override, dict):
                raise PlanError("runtime.overrides must map role names to objects")
            if any(key not in {"cli", "model", "thinking"} for key in override):
                raise PlanError(f"unsupported runtime override for role {role_name!r}")
            if any(value is not None and not isinstance(value, str) for value in override.values()):
                raise PlanError(f"runtime override for role {role_name!r} must contain strings or null")
            role_runtime[role_name] = {key: value for key, value in override.items()}
        tiers = parse_tiers(runtime.get("tiers", {}), "runtime.tiers")
        raw_roles = value.get("roles")
        if not isinstance(raw_roles, dict) or not raw_roles:
            raise PlanError("roles must be a non-empty object")
        roles = {path_name(name, "role name"): Role.from_dict(role) for name, role in raw_roles.items()}
        raw_rules = project.get("rules", [])
        if not isinstance(raw_rules, list):
            raise PlanError("project.rules must be a list")
        rules = tuple(Rule.from_dict(rule, roles) for rule in raw_rules)
        raw_facts = project.get("need_to_know", [])
        if not isinstance(raw_facts, list) or not all(isinstance(fact, dict) and fact.get("roles") for fact in raw_facts):
            raise PlanError("project.need_to_know must be a list of facts, each with the `roles` that are told it")
        need_to_know = tuple(Rule.from_dict(fact, roles, "need_to_know entry") for fact in raw_facts)
        unknown_overrides = set(role_runtime) - set(roles)
        if unknown_overrides:
            raise PlanError(f"runtime overrides use unknown roles: {sorted(unknown_overrides)}")
        for name, role in roles.items():
            unknown = set(role.permissions.contact) - set(roles)
            if unknown:
                raise PlanError(f"role {name!r} contacts unknown roles: {sorted(unknown)}")
        if value.get("collaborations"):
            raise PlanError(
                "collaborations are gone: give work that needs back-and-forth to one role (its instances share a cell), "
                "or route it through the coordinator"
            )
        raw_tasks = value.get("tasks", [])
        if not isinstance(raw_tasks, list):
            raise PlanError("tasks must be a list")
        tasks = tuple(Task.from_dict(task) for task in raw_tasks)
        task_ids = [task.id for task in tasks]
        if len(set(task_ids)) != len(task_ids):
            raise PlanError("task ids must be unique")
        task_set = set(task_ids)
        for task in tasks:
            problem = task_problem(task, roles)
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
            problem = interface_problem(task, {item.id: item for item in tasks}, before[task.id])
            if problem:
                raise PlanError(problem)
        return cls(
            brief=brief,
            acceptance=acceptance,
            default_cli=default_cli,
            default_model=default_model,
            role_runtime=role_runtime,
            roles=roles,
            tasks=tasks,
            parallel=parallel,
            tiers=tiers,
            rules=rules,
            need_to_know=need_to_know,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "project": {
                "brief": self.brief,
                "acceptance": list(self.acceptance),
                **({"rules": [rule.to_dict() for rule in self.rules]} if self.rules else {}),
                **({"need_to_know": [fact.to_dict() for fact in self.need_to_know]} if self.need_to_know else {}),
            },
            "runtime": {
                "cli": self.default_cli,
                "model": self.default_model,
                **({"parallel": self.parallel} if self.parallel else {}),
                **({"tiers": self.tiers} if self.tiers else {}),
                "overrides": self.role_runtime,
            },
            "roles": {name: role.to_dict() for name, role in self.roles.items()},
            "tasks": [task.to_dict() for task in self.tasks],
        }
