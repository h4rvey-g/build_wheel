from __future__ import annotations

import json
from importlib.resources import files
from pathlib import Path
from typing import Any

from .models import Plan, PlanError, Role, ancestors, covers


PLAN_DIR = ".build_wheel"
PLAN_FILE = "plan.json"


def plan_path(project_root: Path) -> Path:
    return project_root / PLAN_DIR / PLAN_FILE


def load_plan(path: Path) -> Plan:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError as exc:
        raise PlanError(f"plan not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise PlanError(f"invalid plan JSON: {path}: {exc}") from exc
    return Plan.from_dict(data)


def save_plan(path: Path, plan: Plan) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(plan.to_dict(), indent=2) + "\n")


def load_preset(name: str) -> Role:
    resource = files("build_wheel.presets").joinpath(f"{name}.json")
    try:
        return Role.from_dict(json.loads(resource.read_text()))
    except FileNotFoundError as exc:
        raise PlanError(f"unknown preset role: {name}") from exc


def check_plan(plan: Plan, root: Path) -> list[tuple[str, str]]:
    """Problems schema validation can't see. "error" findings block `start`; warnings are advice."""
    findings: list[tuple[str, str]] = []
    template = template_plan()["project"]
    if plan.brief == template["brief"] or set(plan.acceptance) & set(template["acceptance"]):
        findings.append(("error", "the brief or acceptance checks are still the `init` template"))
    if "recovery" not in plan.roles:
        findings.append(("warning", "no recovery role, so any task failure ends the run"))
    unassigned = [task.id for task in plan.tasks if task.role is None]
    if unassigned:
        findings.append(
            ("warning", f"the coordinator picks the role at run time, so permissions and messages aren't checked here for: {', '.join(unassigned)}")
        )
    # A reviewer works inside the task it reviews, so it sends from there too.
    workers = {task.id: {task.role, task.review.by if task.review else None} - {None} for task in plan.tasks}
    idle = [name for name in plan.roles if not any(name in names for names in workers.values()) and name != "recovery"]
    if idle and not unassigned:
        findings.append(("warning", f"no tasks, so it never runs unless the coordinator adds one: {', '.join(idle)}"))
    for name, role in plan.roles.items():
        shared = [task.id for task in plan.tasks if task.role == name and not task.write]
        if role.instances > 1 and shared:
            findings.append(
                ("warning", f"{name} has {role.instances} instances, but these tasks write all of its paths, so they take turns: {', '.join(shared)}")
            )
    # A role reads its inbox only when one of its tasks starts, and tasks run in parallel, so a message is sure
    # to be read only by a task that depends on the sender's. Recovery runs on failures, at any point.
    before = ancestors(plan.tasks)
    edges = [(sender, recipient) for sender, role in plan.roles.items() for recipient in role.permissions.contact]
    dead: dict[str, list[str]] = {}
    for sender, recipient in edges:
        if "recovery" not in (sender, recipient) and not any(
            sender in workers[sent.id] and sent.id in before.get(reader.id, ())
            for sent in plan.tasks
            for reader in plan.tasks
            if reader.role == recipient
        ):
            dead.setdefault(sender, []).append(recipient)
    if dead:
        count = sum(map(len, dead.values()))
        detail = "; ".join(f"{sender} -> {', '.join(recipients)}" for sender, recipients in dead.items())
        findings.append(
            (
                "warning",
                f"{count} of {len(edges)} contact edges may never deliver, because no task of the recipient depends on a task of the sender: {detail}",
            )
        )
    # Collaboration members report to the owner and hand results to the tasks that depend on theirs;
    # the runtime drops a message whose recipient isn't in the sender's contact list.
    roles_of = {task.id: (task.role, task.collaboration_id) for task in plan.tasks}
    for collaboration in plan.collaborations.values():
        needed = {(member, collaboration.owner) for member in collaboration.participants}
        for task in plan.tasks:
            if task.collaboration_id == collaboration.id:
                needed.update(
                    (roles_of[upstream][0], task.role)
                    for upstream in task.depends_on
                    if roles_of[upstream][1] == collaboration.id
                )
        missing = sorted(
            (sender, recipient)
            for sender, recipient in needed
            if None not in (sender, recipient) and sender != recipient and recipient not in plan.roles[sender].permissions.contact
        )
        if missing:
            detail = "; ".join(f"{sender} -> {recipient}" for sender, recipient in missing)
            findings.append(
                (
                    "warning",
                    f"collaboration {collaboration.id}: these members can't message each other (report to the owner "
                    f"or hand off along a dependency), so those messages are dropped: {detail}",
                )
            )
    writes = [(name, path) for name, role in plan.roles.items() for path in role.permissions.write if not covers(PLAN_DIR, path)]
    for index, (first, first_path) in enumerate(writes):
        for second, second_path in writes[index + 1 :]:
            if first != second and (covers(first_path, second_path) or covers(second_path, first_path)):
                shared = second_path if covers(first_path, second_path) else first_path
                findings.append(("warning", f"two roles can write {shared}: {first} ({first_path}), {second} ({second_path})"))
    # shortcut: only top-level .env* files count as secrets; widen the pattern if plans keep keys elsewhere.
    for secret in sorted(root.glob(".env*")):
        readers = [name for name, role in plan.roles.items() if any(covers(path, secret.name) for path in role.permissions.read)]
        if readers:
            findings.append(("warning", f"{secret.name} is readable by {', '.join(readers)}"))
    return findings


def template_plan() -> dict[str, Any]:
    names = ("coordinator", "recovery", "git", "qa")
    roles = {name: load_preset(name).to_dict() for name in names}
    for role in roles.values():
        role["permissions"]["contact"] = list(names)
    return {
        "version": 1,
        "project": {
            "brief": "Replace this with the approved project brief.",
            "acceptance": ["Replace this with an observable acceptance check."],
        },
        "runtime": {"cli": "pi", "model": None, "parallel": 3, "overrides": {}},
        "collaborations": {},
        "roles": roles,
        "tasks": [],
    }
