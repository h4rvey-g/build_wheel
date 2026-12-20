from __future__ import annotations

import json
from importlib.resources import files
from pathlib import Path
from typing import Any

from .activity import atomic_json_write
from .models import PLAN_DIR, Plan, PlanError, Role, ancestors, covers, is_core
from .runner import THINKING


PLAN_FILE = "plan.json"
PRESETS = ("coordinator", "integrator", "qa")  # the template's roles, all core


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


def set_role_runtime(root: Path, role: str, model: str | None, thinking: str | None) -> None:
    """Set a role's model and thinking level in plan.json; None goes back to the default. The rest of the file stays."""
    path = plan_path(root)
    data = json.loads(path.read_text())
    overrides = data.setdefault("runtime", {}).setdefault("overrides", {})
    override = {key: value for key, value in {**overrides.get(role, {}), "model": model, "thinking": thinking}.items() if value}
    if override:
        overrides[role] = override
    else:
        overrides.pop(role, None)
    Plan.from_dict(data)  # never write a plan that doesn't load
    atomic_json_write(path, data)


def load_preset(name: str) -> Role:
    resource = files("build_wheel.presets").joinpath(f"{name}.json")
    try:
        return Role.from_dict(json.loads(resource.read_text()))
    except FileNotFoundError as exc:
        raise PlanError(f"unknown preset role: {name}") from exc


def check_plan(plan: Plan, root: Path) -> list[tuple[str, str]]:
    """Problems schema validation can't see. "error" findings block `start`; warnings are advice; notes ask a person to confirm."""
    findings: list[tuple[str, str]] = []
    template = template_plan()["project"]
    if plan.brief == template["brief"] or set(plan.acceptance) & set(template["acceptance"]):
        findings.append(("error", "the brief or acceptance checks are still the `init` template"))
    core = [name for name, role in plan.roles.items() if is_core(role)]
    findings.append(("note", f"core roles, which see the brief, the whole plan and every cell: {', '.join(core) or 'none'}"))
    # Older templates ended before the paragraph on contacting the user.
    preset = load_preset("coordinator").prompt
    if "coordinator" in plan.roles and plan.roles["coordinator"].prompt.strip() in (preset, preset.partition("\n\n")[0]):
        findings.append(("error", "the coordinator prompt is still the preset; write this job's confidentiality task and handling principles into it"))
    extra = [name for name in core if name not in PRESETS]
    if extra:
        findings.append(("warning", f"project roles in the core, which see the whole job: {', '.join(extra)}; move them into compartments"))
    for name, role in plan.roles.items():
        inside = [path for path in role.permissions.read if covers(PLAN_DIR, path)]
        if not is_core(role) and inside:
            findings.append(
                ("error", f"{name} isn't core but can reach run metadata ({', '.join(inside)}); give it all of {PLAN_DIR} or none of it")
            )
    lateral = [f"{name} -> {other}" for name, role in plan.roles.items() if not is_core(role) for other in role.permissions.contact if not is_core(plan.roles[other])]
    if lateral:
        findings.append(("warning", f"these messages pass between compartments without the core seeing them: {'; '.join(lateral)}"))
    for name, role in plan.roles.items():
        reviewed = sorted({task.role or "a role the coordinator picks" for task in plan.tasks if task.review and task.review.by == name})
        if not is_core(role) and len(reviewed) > 1:
            findings.append(("warning", f"{name} reviews work of {', '.join(reviewed)}, so it sees more than one compartment"))
    taken = {(source, name) for task in plan.tasks for source, names in task.inputs.items() for name in names}
    untaken = [f"{task.id}/{name}" for task in plan.tasks for name in task.outputs if (task.id, name) not in taken]
    if untaken:
        findings.append(("warning", f"no task takes these outputs as input, so they reach only core roles: {', '.join(untaken)}"))
    for name, override in plan.role_runtime.items():
        cli, level = override.get("cli") or plan.default_cli, override.get("thinking")
        if level and level not in THINKING.get(cli, ()):
            choices = f"; use one of {', '.join(THINKING[cli])}" if cli in THINKING else ""
            findings.append(("error", f"{name}: {cli} takes no thinking level {level!r}{choices}"))
    if "coordinator" not in plan.roles:
        findings.append(("warning", "no coordinator, so any failed or escalated task ends the run"))
    unassigned = [task.id for task in plan.tasks if task.role is None]
    if unassigned:
        findings.append(
            ("warning", f"the coordinator picks the role at run time, so permissions and messages aren't checked here for: {', '.join(unassigned)}")
        )
    # A reviewer works inside the task it reviews, so it sends from there too.
    workers = {task.id: {task.role, task.review.by if task.review else None} - {None} for task in plan.tasks}
    idle = [name for name in plan.roles if not any(name in names for names in workers.values()) and name != "coordinator"]
    if idle and not unassigned:
        findings.append(("warning", f"no tasks, so it never runs unless the coordinator adds one: {', '.join(idle)}"))
    for name, role in plan.roles.items():
        shared = [task.id for task in plan.tasks if task.role == name and not task.write]
        if role.instances > 1 and shared:
            findings.append(
                ("warning", f"{name} has {role.instances} instances, but these tasks write all of its paths, so they take turns: {', '.join(shared)}")
            )
    # A role reads its inbox only when one of its tasks starts, and tasks run in parallel, so a message is sure
    # to be read only by a task that depends on the sender's.
    before = ancestors(plan.tasks)
    edges = [(sender, recipient) for sender, role in plan.roles.items() for recipient in role.permissions.contact]
    dead: dict[str, list[str]] = {}
    for sender, recipient in edges:
        if not any(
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
            findings.append(("note", f"{secret.name} is readable by {', '.join(readers)}"))
    return findings


def template_plan() -> dict[str, Any]:
    roles = {name: load_preset(name).to_dict() for name in PRESETS}
    for role in roles.values():
        role["permissions"]["contact"] = list(PRESETS)
    return {
        "version": 1,
        "project": {
            "brief": "Replace this with the approved project brief.",
            "acceptance": ["Replace this with an observable acceptance check."],
        },
        "runtime": {"cli": "pi", "model": None, "parallel": 3, "overrides": {}},
        "roles": roles,
        "tasks": [],
    }
