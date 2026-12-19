from __future__ import annotations

import json
from importlib.resources import files
from pathlib import Path
from typing import Any

from .models import Plan, PlanError, Role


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
