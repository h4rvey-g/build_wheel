from __future__ import annotations

import json
from importlib.resources import files
from pathlib import Path
from typing import Any

from .models import Plan, PlanError, Role, run_order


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


def covers(parent: str, child: str) -> bool:
    """Whether permission path `parent` includes project path `child`."""
    return parent in (".", child) or child.startswith(parent + "/")


def check_plan(plan: Plan, root: Path) -> list[tuple[str, str]]:
    """Problems schema validation can't see. "error" findings block `start`; warnings are advice."""
    findings: list[tuple[str, str]] = []
    template = template_plan()["project"]
    if plan.brief == template["brief"] or set(plan.acceptance) & set(template["acceptance"]):
        findings.append(("error", "the brief or acceptance checks are still the `init` template"))
    if "recovery" not in plan.roles:
        findings.append(("warning", "no recovery role, so any task failure ends the run"))
    positions: dict[str, list[int]] = {}
    for index, task in enumerate(run_order(plan.tasks)):
        positions.setdefault(task.role, []).append(index)
    idle = [name for name in plan.roles if name not in positions and name != "recovery"]
    if idle:
        findings.append(("warning", f"no tasks, so it never runs unless the coordinator adds one: {', '.join(idle)}"))
    # A role reads its inbox only when one of its tasks starts; recovery runs on failures, at any point.
    edges = [(sender, recipient) for sender, role in plan.roles.items() for recipient in role.permissions.contact]
    dead: dict[str, list[str]] = {}
    for sender, recipient in edges:
        if "recovery" not in (sender, recipient) and not any(
            later > index for index in positions.get(sender, []) for later in positions.get(recipient, [])
        ):
            dead.setdefault(sender, []).append(recipient)
    if dead:
        count = sum(map(len, dead.values()))
        detail = "; ".join(f"{sender} -> {', '.join(recipients)}" for sender, recipients in dead.items())
        findings.append(
            ("warning", f"{count} of {len(edges)} contact edges can never deliver, because the recipient has no task after the sender's: {detail}")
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
        "runtime": {"cli": "pi", "model": None, "overrides": {}},
        "roles": roles,
        "tasks": [],
    }
