"""Independent preflight. Only `check` invokes an agent; launch and the TUI verify the saved verdict locally."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from .models import PLAN_DIR, Permissions, Plan, PlanError, Task, is_core
from .plan import load_plan, load_preset, plan_path
from .runner import AgentRequest, SubprocessRunner, marker_values, tier_system_prompt

REQUIREMENTS = "requirements.json"
AUDIT = "plan-audit.json"
RECEIVED = "received.md"  # what each compartment gets to read of the plan
WORTH = ("contribution", "resembles", "worthless_if")  # what the user must have said about an open job's result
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
    if not _rows(report.get("risks", []), "location", "problem", "tell_user"):  # audits before risks existed have none
        raise PlanError("invalid plan audit risks")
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


def _plain(text: str) -> str:
    return " ".join(text.casefold().split())


def _received(plan: Plan) -> dict[str, str]:
    """All the plan's text each working compartment gets: its prompts and specs, its rules and facts, and the specs of its inputs."""
    tasks = {task.id: task for task in plan.tasks}
    texts: dict[str, list[str]] = {}
    for task in plan.tasks:
        inputs = [f"Input {item}: {tasks[source].outputs[item]}" for source, items in task.inputs.items() for item in items]
        outputs = [f"Output {item}: {spec}" for item, spec in task.outputs.items()]
        if task.role:
            texts.setdefault(task.role, []).extend([f"Task {task.id}: {task.prompt}", *inputs, *outputs])
        if task.review:
            texts.setdefault(task.review.by, []).extend([f"Review of {task.id}: {task.review.prompt}", f"Its task: {task.prompt}", *outputs])
    return {
        name: "\n".join(
            [
                f"Role: {plan.roles[name].prompt}",
                *(f"Told: {fact.text}" for fact in plan.need_to_know if name in fact.roles),
                *(f"Rule: {rule.text}" for rule in plan.rules if not rule.roles or name in rule.roles),
                *lines,
            ]
        )
        for name, lines in texts.items()
        if not is_core(plan.roles[name])
    }


def _need(report: dict, received: dict[str, str]) -> dict:
    """The need audit's reply, checked: whether each compartment is told what its choices depend on, and whether the user
    said what makes the result worth having. What is missing comes back as findings and questions of the plan audit."""
    rows, worth, questions = report.get("informed"), report.get("worth"), report.get("questions", [])
    if not _rows(rows, "role", "decides") or not all(
        row.get("needs") and _rows(row["needs"], "fact") and all(need.get("quote") is None or _text(need["quote"]) for need in row["needs"]) for row in rows
    ):
        raise PlanError("informed needs rows with role, decides, and needs as a list of facts, each with a quote or null")
    if {row["role"] for row in rows} != set(received):
        raise PlanError(f"informed needs one row for each of {', '.join(received) or 'no role'}, and no other")
    wrong = [
        f"{row['role']}: {need['quote']!r}"
        for row in rows
        for need in row["needs"]
        if need.get("quote") and not all(_plain(part) in _plain(received[row["role"]]) for part in need["quote"].replace("…", "...").split("..."))
    ]
    if wrong:
        raise PlanError(f"these quotes aren't in the text that role receives, so copy them exactly or use null: {'; '.join(wrong)}")
    if not isinstance(worth, dict) or not isinstance(worth.get("open"), bool) or any(worth.get(key) is not None and not _text(worth[key]) for key in WORTH):
        raise PlanError(f"worth needs open as true or false, and {', '.join(WORTH)} each as the user's words or null")
    if not isinstance(questions, list) or not all(map(_text, questions)):
        raise PlanError("questions must be a list of texts")
    unsaid = [key for key in WORTH if worth["open"] and not worth.get(key)]
    if unsaid and not questions:
        raise PlanError(f"the user never said {', '.join(unsaid)}, so ask one question for each")
    findings = [
        {
            "requirement": f"{row['role']} must know: {need['fact']}",
            "location": f"what {row['role']} receives",
            "problem": f"it decides {row['decides']}, and nothing it receives tells it that",
            "required_action": "tell it in project.need_to_know, as narrowly as the secret allows, or move the decision to a core role",
        }
        for row in rows
        for need in row["needs"]
        if not need.get("quote")
    ]
    return {"informed": rows, "worth": worth, "findings": findings, "questions": questions if unsaid else []}


def _merge(report: dict, need: dict) -> dict:
    """One audit of both: what either found blocks the PASS."""
    findings, questions = [*need["findings"], *report["findings"]], [*need["questions"], *report["questions"]]
    verdict = "CLARIFY" if questions else "REVISE" if findings else report["verdict"]
    return {**report, "informed": need["informed"], "worth": need["worth"], "findings": findings, "questions": questions, "verdict": verdict}


def _decision(reply: str) -> dict:
    """An auditor's report from its final reply. A remark beside it is harmless; a second decision isn't."""
    markers = list(marker_values(reply, MARKER))
    if len(markers) != 1:
        raise PlanError(f"expected exactly one {MARKER.strip()} decision in the final reply")
    report = markers[0][1]
    if not isinstance(report, dict):
        raise PlanError("the plan audit decision isn't valid JSON, maybe cut off at the model's output limit")
    return report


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
    received = _received(plan)
    (history / REQUIREMENTS).write_bytes(_snapshot(requirements))
    (history / "plan.json").write_bytes(_snapshot(plan.to_dict()))
    (history / RECEIVED).write_text("\n\n".join(f"# {name}\n\n{text}" for name, text in received.items()) or "No compartments.")

    def ask(name: str, files: tuple[str, str], prompt: str, read: Callable[[dict], dict]) -> dict:
        """One auditor's checked report. It sees only `files`; a reply that can't be used gets one more turn, in the same session on pi."""
        paths = tuple(str(history.relative_to(root) / file) for file in files)
        auditor = load_preset(name)
        role = replace(auditor, permissions=Permissions(read=paths))
        prompt = prompt.format(*paths)
        session = audit_id if name == "plan-auditor" else f"{audit_id}-{name}"
        request = AgentRequest(
            name,
            Task("plan-audit", name, prompt),
            prompt,
            session,
            cli=cli,
            model=model["model"],
            thinking=model.get("thinking"),
            system=tier_system_prompt(role.tier, role.prompt),
        )
        runner = SubprocessRunner(cli, audit_id)
        try:
            for last in (False, True):
                result = runner.run(request, role, root, history)
                if not result.ok:
                    raise PlanError(f"{name} failed (exit {result.exit_code}): {result.error}")
                try:
                    return read(_decision(result.report or result.output))
                except PlanError as exc:
                    if last:
                        raise
                    request = replace(
                        request,
                        # no reply at all: thinking used up the model's output limit, and would again
                        thinking=request.thinking if (result.report or result.output).strip() else "low",
                        prompt=f"{prompt}\n\nYour reply could not be used: {exc}. Keep your assessment, and reply again in exactly the required form, "
                        "more briefly if it was cut off.",
                    )
        finally:
            runner.clean_scratch()

    def whole(report: dict) -> dict:
        _validate(report, plan)
        return report

    # Two auditors: one asked for both used its whole output limit on thinking and never answered.
    need = ask("need-auditor", (REQUIREMENTS, RECEIVED), "The user's request is in {0}. What each role receives is in {1}.", lambda report: _need(report, received))
    prompt = "Compare the original requirements in {0} against the proposed plan in {1}."
    report = _merge(ask("plan-auditor", (REQUIREMENTS, "plan.json"), prompt, whole), need)
    _validate(report, plan)
    record = _snapshot(
        {
            **report,
            **_fingerprints(plan, requirements),
            "audit_id": audit_id,
            "audited_at": datetime.now(UTC).isoformat(),
            "cli": cli,
            "tier": preset.tier,
            "model": model["model"],
            "thinking": model.get("thinking"),
        }
    )
    (history / AUDIT).write_bytes(record)
    if load_plan(plan_path(root)) != plan or _requirements(root) != requirements:
        raise PlanError("plan or requirements changed during audit; run build-wheel check again")
    temporary = history / "latest.tmp"
    temporary.write_bytes(record)
    temporary.chmod(0o600)
    temporary.replace(latest)


def user_asks(root: Path, audit_id: str | None) -> tuple[str, ...]:
    """What the user asked for before the run, one item each, from the snapshots of the approved audit, which later edits don't change."""
    if not audit_id:
        return ()
    folder = root / PLAN_DIR / "plan-history" / audit_id
    requirements, audit = (json.loads((folder / name).read_text()) for name in (REQUIREMENTS, AUDIT))
    return (
        f"The original request, in full: {requirements['original_prompt']}",
        *(f"Part of that request, as the plan audit split it: {row['requirement']}" for row in audit["coverage"]),
        *(f"Asked {item['question']!r}, the user answered: {item['answer']}" for item in requirements.get("clarifications", [])),
        *(f"The user then changed the request: {text}" for text in requirements.get("approved_changes", [])),
    )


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
        history = path.parent / "plan-history" / audit_id
        if (history / AUDIT).read_bytes() != raw:
            raise ValueError("verdict doesn't match the archived audit")
        if hashlib.sha256((history / REQUIREMENTS).read_bytes()).hexdigest() != record.get("requirements_sha256"):
            raise ValueError("requirements don't match the archived ones")  # the final gate reads those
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
        lines.append(("note" if row["status"] == "covered" else "warning", f"[{row['status']}] {row['requirement']} → {tasks}: {row['evidence']}"))
    for row in audit.get("informed", []):
        told, untold = ([need["fact"] for need in row["needs"] if bool(need.get("quote")) is known] for known in (True, False))
        parts = [f"is told {'; '.join(told)}"] * bool(told) + [f"isn't told {'; '.join(untold)}"] * bool(untold)
        lines.append(("warning" if untold else "note", f"{row['role']} decides {row['decides']} → {', but '.join(parts)}"))
    for issue in audit["findings"]:
        lines.append(("warning", f"{issue['location']} ({issue['requirement']}): {issue['problem']} → {issue['required_action']}"))
    for risk in audit.get("risks", []):
        lines.append(("warning", f"Audit risk, {risk['location']}: {risk['problem']} → {risk['tell_user']}"))
    if audit["counterexample"]:
        lines.append(("warning", f"Counterexample: {audit['counterexample']}"))
    lines.extend(("warning", f"Ask the user: {q}") for q in audit["questions"])
    return lines
