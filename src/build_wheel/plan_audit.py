"""Independent preflight. Only `check` invokes an agent; launch and the TUI verify the saved verdict locally."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from .models import PLAN_DIR, Permissions, Plan, PlanError, Task
from .plan import load_plan, load_preset, plan_path
from .runner import AgentRequest, SubprocessRunner, marker_values, tier_system_prompt

REQUIREMENTS = "requirements.json"
AUDIT = "plan-audit.json"
MARKER = "BUILD_WHEEL_AUDIT "


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _rows(value: object, *fields: str) -> bool:
    return isinstance(value, list) and all(isinstance(row, dict) and all(_text(row.get(k)) for k in fields) for row in value)


def _requirements(root: Path) -> dict:
    path = root / PLAN_DIR / REQUIREMENTS
    if not path.is_file() or path.is_symlink():
        raise PlanError(f"provide the original user request in {path}; do not substitute the plan brief")
    try:
        data = json.loads(path.read_text())
    except ValueError as exc:
        raise PlanError(f"invalid {REQUIREMENTS}: {exc}") from exc
    if not isinstance(data, dict) or not _text(data.get("original_prompt")):
        raise PlanError(f"fill in {REQUIREMENTS} original_prompt with the user's request, without credentials")
    changes = data.get("approved_changes", [])
    if not _rows(data.get("clarifications", []), "question", "answer") or not isinstance(changes, list) or not all(map(_text, changes)):
        raise PlanError(f"{REQUIREMENTS}: expected clarifications as question/answer pairs and approved_changes as user statements")
    return data


def _validate(report: dict, plan: Plan) -> None:
    if not isinstance(report, dict) or not _text(report.get("summary")) or not report.get("coverage"):
        raise PlanError("plan audit needs a summary and requirement coverage")
    rows, issues, questions = report["coverage"], report.get("findings"), report.get("questions")
    if not _rows(rows, "requirement", "status", "evidence") or not _rows(issues, "requirement", "location", "problem", "required_action"):
        raise PlanError("invalid plan audit coverage or findings")
    task_ids = {task.id for task in plan.tasks}
    for row in rows:
        tasks = row.get("tasks")
        if (
            row["status"] not in ("covered", "missing", "conflict", "unclear")
            or not isinstance(tasks, list)
            or not all(_text(t) and t in task_ids for t in tasks)
        ):
            raise PlanError("invalid coverage status or unknown task in plan audit")
    if not isinstance(questions, list) or not all(map(_text, questions)) or "counterexample" not in report:
        raise PlanError("plan audit needs questions and a counterexample check")
    example = report["counterexample"]
    if example is not None and not _text(example):
        raise PlanError("invalid plan audit counterexample")
    verdict = report.get("verdict")
    if verdict == "PASS":
        if issues or questions or example or any(row["status"] != "covered" for row in rows):
            raise PlanError("plan audit PASS contradicts unresolved requirements")
        if not any(row["tasks"] for row in rows):
            raise PlanError("plan audit PASS must cite the tasks that implement the requirements")
    elif not (verdict == "REVISE" and issues and not questions or verdict == "CLARIFY" and questions):
        raise PlanError("plan audit needs PASS, REVISE with findings, or CLARIFY with questions")


def _snapshot(data: dict) -> bytes:
    return (json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()


def _fingerprints(plan: Plan, requirements: dict) -> dict:
    return {
        "plan_sha256": hashlib.sha256(_snapshot(plan.to_dict())).hexdigest(),
        "requirements_sha256": hashlib.sha256(_snapshot(requirements)).hexdigest(),
    }


def run_audit(root: Path, plan: Plan) -> None:
    folder = root / PLAN_DIR
    if folder.is_symlink() or (folder / "plan-history").is_symlink():
        raise PlanError("refusing to write plan history through a symlink")
    latest = folder / AUDIT
    latest.unlink(missing_ok=True)  # a failed or interrupted recheck must not leave an earlier PASS live
    requirements = _requirements(root)
    if not plan.tasks:
        raise PlanError("cannot audit an empty task list; plan the work and its final gate")
    # An unapproved plan cannot select an arbitrary executable or supply the auditor's role prompt.
    cli = plan.default_cli
    if cli not in ("pi", "codex", "claude"):
        raise PlanError("plan audit requires runtime.cli pi, codex or claude")
    preset = load_preset("plan-auditor")
    model = plan.tiers.get(preset.tier, {})
    if not _text(model.get("model")):
        raise PlanError(f"plan-auditor requires runtime.tiers.{preset.tier}.model")
    audit_id = uuid.uuid4().hex
    history = folder / "plan-history" / audit_id
    history.mkdir(mode=0o700, parents=True)
    (history / REQUIREMENTS).write_bytes(_snapshot(requirements))
    (history / "plan.json").write_bytes(_snapshot(plan.to_dict()))
    paths = tuple(str(history.relative_to(root) / name) for name in (REQUIREMENTS, "plan.json"))
    role = replace(preset, permissions=Permissions(read=paths))
    prompt = f"Compare the original requirements in {paths[0]} against the proposed plan in {paths[1]}."
    task = Task("plan-audit", "plan-auditor", prompt)
    request = AgentRequest(
        "plan-auditor",
        task,
        prompt,
        audit_id,
        cli=cli,
        model=model["model"],
        thinking=model.get("thinking"),
        system=tier_system_prompt(role.tier, role.prompt),
    )
    runner = SubprocessRunner(cli, audit_id)
    try:
        result = runner.run(request, role, root, history)
    finally:
        runner.clean_scratch()
    if not result.ok:
        raise PlanError(f"plan auditor failed (exit {result.exit_code}): {result.error}")
    reply = (result.report or result.output).strip()
    markers = list(marker_values(reply, MARKER))
    if len(markers) != 1 or len(reply.splitlines()) != 1:
        raise PlanError(f"expected exactly one {MARKER.strip()} decision in the final reply")
    report = markers[0][1]
    _validate(report, plan)
    record = _snapshot(
        {
            **report,
            **_fingerprints(plan, requirements),
            "audit_id": audit_id,
            "audited_at": datetime.now(UTC).isoformat(),
            "cli": cli,
            "tier": role.tier,
            "model": request.model,
            "thinking": request.thinking,
        }
    )
    (history / AUDIT).write_bytes(record)
    if load_plan(plan_path(root)) != plan or _requirements(root) != requirements:
        raise PlanError("plan or requirements changed during audit; run build-wheel check again")
    temporary = history / "latest.tmp"
    temporary.write_bytes(record)
    temporary.chmod(0o600)
    temporary.replace(latest)


def load_audit(root: Path, plan: Plan) -> dict:
    requirements = _requirements(root)
    path = root / PLAN_DIR / AUDIT
    if not path.is_file() or path.is_symlink():
        raise PlanError("no current plan audit; run build-wheel check")
    try:
        raw = path.read_bytes()
        record = json.loads(raw)
        audit_id = record.get("audit_id") if isinstance(record, dict) else None
        if not _text(audit_id) or uuid.UUID(audit_id).hex != audit_id:
            raise ValueError("invalid audit id")
        if (path.parent / "plan-history" / audit_id / AUDIT).read_bytes() != raw:
            raise ValueError("verdict doesn't match the archived audit")
    except (OSError, ValueError) as exc:
        raise PlanError(f"invalid {AUDIT}; run build-wheel check") from exc
    if any(record.get(key) != value for key, value in _fingerprints(plan, requirements).items()):
        raise PlanError("plan or requirements changed; run build-wheel check again")
    _validate(record, plan)
    return record


def audit_findings(root: Path, plan: Plan) -> list[tuple[str, str]]:
    try:
        audit = load_audit(root, plan)
    except (OSError, PlanError) as exc:
        return [("error", f"Plan audit: {exc}")]
    verdict = audit["verdict"]
    lines = [("note" if verdict == "PASS" else "error", f"Plan audit {verdict}: {audit['summary']}")]
    for row in audit["coverage"]:
        tasks = ", ".join(row["tasks"]) or "—"
        lines.append(("note", f"[{row['status']}] {row['requirement']} → {tasks}: {row['evidence']}"))
    for issue in audit["findings"]:
        lines.append(("note", f"{issue['location']} ({issue['requirement']}): {issue['problem']} → {issue['required_action']}"))
    if audit["counterexample"]:
        lines.append(("note", f"Counterexample: {audit['counterexample']}"))
    lines.extend(("note", f"Ask the user: {q}") for q in audit["questions"])
    return lines
