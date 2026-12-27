from __future__ import annotations

import json
from importlib.resources import files
from pathlib import Path
from typing import Any

from .activity import atomic_json_write
from .models import PLAN_DIR, TIERS, Plan, PlanError, Role, ancestors, covers, is_core, parse_tiers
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


def set_role_tier(root: Path, role: str, tier: str) -> None:
    """Put a role on a model type in plan.json; a model of its own gives way. The rest of the file stays."""
    path = plan_path(root)
    data = json.loads(path.read_text())
    data["roles"][role]["tier"] = tier
    overrides = data.setdefault("runtime", {}).setdefault("overrides", {})
    override = {key: value for key, value in overrides.get(role, {}).items() if key not in ("model", "thinking") and value}
    if override:
        overrides[role] = override
    else:
        overrides.pop(role, None)
    Plan.from_dict(data)  # never write a plan that doesn't load
    atomic_json_write(path, data)


def models_path() -> Path:
    """Default model choices copied into new plans by init."""
    return Path.home() / ".build_wheel" / "models.json"


def load_models() -> dict[str, dict[str, str]]:
    path = models_path()
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as exc:
        raise PlanError(f"invalid JSON in {path}: {exc}") from exc
    return parse_tiers(data, str(path))


def set_tier_model(root: Path | None, tier: str, model: str | None, thinking: str | None) -> None:
    """Set or clear a tier in one plan or in the defaults for new plans (root=None)."""
    path = models_path() if root is None else plan_path(root)
    data = json.loads(path.read_text()) if root is not None or path.exists() else {}
    tiers = data if root is None else data.setdefault("runtime", {}).setdefault("tiers", {})
    entry = {key: value for key, value in {"model": model, "thinking": thinking}.items() if value}
    if entry:
        tiers[tier] = entry
    else:
        tiers.pop(tier, None)
    if root is None:
        parse_tiers(data, str(path))
    else:
        if not tiers:
            del data["runtime"]["tiers"]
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
    findings.extend(_model_findings(plan))
    if "coordinator" not in plan.roles:
        findings.append(("warning", "no coordinator, so any failed or escalated task ends the run"))
    working = {name for task in plan.tasks for name in (task.role, task.review.by if task.review else None) if name}
    told = {name for fact in plan.need_to_know for name in fact.roles}
    untold = [name for name in plan.roles if name in working - told and not is_core(plan.roles[name])]
    if untold:
        findings.append(
            ("warning", f"told nothing of what their work is for, so they can only follow its wording: {', '.join(untold)}; give each what it needs in project.need_to_know")
        )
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
    # The run completes once no task is pending and a gate completes only on BUILD_WHEEL_PASS, so a gate after all
    # other work is what stops a failing final verdict from completing the run. Tasks added at run time join its dependencies.
    everything = {task.id for task in plan.tasks}
    finals = [task for task in plan.tasks if task.gate and before[task.id] >= everything - {task.id}]
    outside = [task.id for task in finals if task.role and not is_core(plan.roles[task.role])]
    if outside:
        findings.append(("warning", f"{', '.join(outside)} has the final verdict but no core role, so it isn't given the user's requirements to check one by one"))
    if plan.tasks and not finals:
        findings.append(
            ("error", "no gate comes after all other tasks, so the run completes even when the final QA fails; give the final QA task a gate and make it depend on all other work")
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


def _model_findings(plan: Plan) -> list[tuple[str, str]]:
    """Every declared role can receive work, including by assignment during a run."""
    findings: list[tuple[str, str]] = []
    audit_tier = load_preset("plan-auditor").tier
    users = {tier: [] for tier in TIERS}
    users[audit_tier].append("plan-auditor")
    if plan.default_cli not in THINKING:
        findings.append(("error", "plan audit requires runtime.cli pi, codex or claude"))
    if not plan.tiers.get(audit_tier, {}).get("model", "").strip():
        findings.append(("error", f"plan-auditor requires runtime.tiers.{audit_tier}.model; choose it before check"))

    def check_level(source: str, cli: str, level: str | None) -> None:
        if level and level not in THINKING.get(cli, ()):
            choices = f"; use one of {', '.join(THINKING[cli])}" if cli in THINKING else ""
            findings.append(("error", f"{source}: {cli} takes no thinking level {level!r}{choices}"))

    for tier, entry in plan.tiers.items():
        check_level(f"runtime.tiers.{tier}", plan.default_cli if tier == audit_tier else "pi", entry.get("thinking"))

    direct = []
    unset: dict[str | None, list[str]] = {}  # model type -> its roles left without a model
    for name in plan.roles:
        runtime = plan.runtime_for(name)
        cli, model = runtime["cli"], runtime["model"]
        override = plan.role_runtime.get(name, {})
        tier = plan.tier_for(name)
        if override.get("thinking") or (tier == audit_tier and cli != plan.default_cli):
            check_level(name, cli, runtime["thinking"])
        if cli not in THINKING:
            findings.append(("error", f"{name}: cannot pass a model to unsupported CLI {cli!r}"))
        if not (model or "").strip():
            unset.setdefault(tier, []).append(name)
        if tier and plan.tiers.get(tier, {}).get("model"):
            users[tier].append(name)
        elif model:
            direct.append(f"{name} ({cli}): {model}")

    for tier, names in unset.items():
        key = f"runtime.tiers.{tier}.model, " if tier else ""
        findings.append(("error", f"no model selected for {', '.join(names)}; press m in the TUI, or set {key}runtime.overrides.<role>.model or runtime.model"))

    summary = "; ".join(
        f"{tier} {plan.tiers.get(tier, {}).get('model') or 'not chosen'}"
        + (f" · thinking {plan.tiers[tier]['thinking']}" if plan.tiers.get(tier, {}).get("thinking") else "")
        + f": {', '.join(users[tier])}"
        for tier in TIERS if users[tier]
    )
    findings.append(("note", f"model types in plan: {summary}"))
    if direct:
        findings.append(("note", f"models from runtime.model or overrides: {'; '.join(direct)}"))
    vendor = {tier: entry.get("model", "").partition("/")[0] for tier, entry in plan.tiers.items() if "/" in entry.get("model", "")}
    same = [tier for tier in ("smart", "fast") if users[tier] and vendor.get("alternative") and vendor.get(tier) == vendor["alternative"]]
    if users["alternative"] and same:
        findings.append(("warning", f"alternative runs on {vendor['alternative']}, like {' and '.join(same)}; pick another vendor so its reviews see the work differently"))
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
        "runtime": {"cli": "pi", "model": None, "overrides": {}},
        "roles": roles,
        "tasks": [],
    }
