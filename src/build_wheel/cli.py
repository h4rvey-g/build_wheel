from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

from .activity import RunStore
from .graph import RunEngine
from .models import Plan, PlanError
from .plan import check_plan, load_models, load_plan, plan_path, template_plan
from .plan_audit import REQUIREMENTS, audit_findings, load_audit, run_audit
from .runner import SubprocessRunner, user_messages
from .skills import default_skill_dir, install_skills


def project_path(value: str) -> Path:
    return Path(value).expanduser().resolve()


def cmd_init(root: Path) -> int:
    target = plan_path(root)
    if target.exists():
        print(f"plan already exists: {target}", file=sys.stderr)
        return 2
    data = template_plan()
    try:
        defaults = load_models()
    except (OSError, PlanError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if defaults:
        data["runtime"]["tiers"] = defaults
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    requirements = target.parent / REQUIREMENTS
    if not requirements.exists():
        with requirements.open("x") as stream:
            json.dump({"original_prompt": "", "clarifications": [], "approved_changes": []}, stream, indent=2)
            stream.write("\n")
    target.write_text(json.dumps(data, indent=2) + "\n")
    print(requirements)
    print(target)
    return 0


class LaunchError(RuntimeError):
    """The run can't be started from its current state."""


def cmd_check(root: Path) -> int:
    def show(findings: list[tuple[str, str]]) -> bool:
        for level, message in findings:
            print(f"{level}: {message}")
        return not any(level == "error" for level, _ in findings)

    try:
        plan = load_plan(plan_path(root))
        if not show(check_plan(plan, root)):
            return 2
        print("Checking the plan against the original requirements with an independent auditor…", flush=True)
        run_audit(root, plan)
        if not show(audit_findings(root, plan)):
            return 2
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"ok: {len(plan.tasks)} tasks, {len(plan.roles)} roles")
    return 0


def checked_plan(root: Path) -> tuple[Plan, str]:
    try:
        plan = load_plan(plan_path(root))
        errors = [message for level, message in check_plan(plan, root) if level == "error"]
        if errors:
            raise LaunchError("; ".join(errors))
        audit = load_audit(root, plan)
    except (OSError, ValueError) as exc:
        raise LaunchError(str(exc)) from exc
    if audit["verdict"] != "PASS":
        raise LaunchError(f"plan audit {audit['verdict']}: {audit['summary']}; resolve it and run build-wheel check")
    return plan, audit["audit_id"]


def launch(root: Path) -> tuple[str, subprocess.Popen]:
    """Start a detached run, or continue a stopped, failed, blocked, or crashed one."""
    _, audit_id = checked_plan(root)
    store = RunStore(root)
    state = store.load()
    if state.get("status") == "running" and store.runner_alive():
        raise LaunchError("run already active")
    if state.get("status") == "completed":
        raise LaunchError("run already completed")
    run_id = state.get("run_id") or uuid.uuid4().hex[:12]
    state.update({"status": "running", "run_id": run_id, "started_at": time.time(), "audit_id": audit_id})
    store.save(state)
    store.clear_stop()
    command = [sys.executable, "-m", "build_wheel.cli", "_run", str(root)]
    # Output goes to a log so a crash is diagnosable and a TUI that launched the run isn't overwritten.
    with (root / ".build_wheel" / "runner.log").open("ab") as log:
        process = subprocess.Popen(
            command, cwd=root, start_new_session=True, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT
        )
    store.pid_path.write_text(f"{process.pid}\n")
    return run_id, process


def cmd_start(root: Path) -> int:
    try:
        run_id, process = launch(root)
    except (PlanError, LaunchError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"started {run_id} (pid {process.pid})")
    return 0


def cmd_run(root: Path) -> int:
    try:
        plan, audit_id = checked_plan(root)
        state = RunStore(root).load()
        if state.get("audit_id") != audit_id:
            raise LaunchError("the audit changed after launch; review the plan and start again")
    except (PlanError, LaunchError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    run_id = state.get("run_id") or uuid.uuid4().hex[:12]
    runner = SubprocessRunner(plan.default_cli, run_id)
    if sys.platform == "darwin":
        # a sleeping Mac freezes agents mid-request; hold off idle sleep until this runner exits
        subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    result = RunEngine(root, plan, runner, run_id).run()
    if result.get("status") != "completed":
        return 1  # scratch stays: a continued task may still need what it left there
    runner.clean_scratch()
    return 0


def cmd_status(root: Path) -> int:
    store = RunStore(root)
    state = store.load()
    if state.get("status") == "running" and not store.runner_alive():
        state["status"] = "runner exited"  # crashed or killed; `start` continues it
    print(json.dumps(state, indent=2))
    return 0


def decide(root: Path, decision: str) -> str:
    """Answer the proposed rerun; the runner applies it at once, or once continued when it has stopped."""
    store = RunStore(root)
    proposal = store.load().get("proposal")
    if not proposal:
        raise LaunchError("no rerun is waiting for a decision")
    store.decide(decision)
    done = {"approve": "approved the rerun", "reject": "kept the results"}[decision]
    if store.runner_alive():
        return f"{done}; the run applies it after its next task finishes"
    run_id, _ = launch(root)
    return f"{done}; continued {run_id}"


def steer(root: Path, text: str) -> str:
    """Send a live instruction to the coordinator, never start or resume a run."""
    store = RunStore(root)
    state = store.load()
    if not text.strip():
        raise LaunchError("enter a command for the coordinator")
    if state.get("status") != "running" or store.stop_requested() or not store.runner_alive():
        raise LaunchError("no active run accepting commands")
    if "coordinator" not in load_plan(plan_path(root)).roles:
        raise LaunchError("this plan has no coordinator")
    path = store.command(text.strip(), state.get("started_at"))
    if store.load().get("status") != "running" and path.exists():
        path.unlink(missing_ok=True)
        raise LaunchError("the run ended before the coordinator could take the command")
    return "queued for the coordinator; see project Activity for the response"


def reply(root: Path, task: str, text: str) -> str:
    """Answer a blocked task. The coordinator that asked decides how it goes on, and its next attempts read the reply;
    a live run applies it at once, a paused one continues."""
    store = RunStore(root)
    state = store.load()
    known = {item.id for item in load_plan(plan_path(root)).tasks} | {item.get("id") for item in state.get("dynamic_tasks", [])}
    if task not in known or task in state.get("completed", []):
        raise LaunchError(f"no unfinished task {task!r}")
    store.reply(task, text.strip())
    if store.runner_alive():
        return f"replied to {task}; it starts again shortly"
    run_id, _ = launch(root)
    return f"replied to {task}; continued {run_id}"


def cmd_steer(root: Path, text: str) -> int:
    try:
        print(steer(root, text))
    except (LaunchError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


def cmd_attach(root: Path, task: str) -> int:
    try:
        print(attach(root, task))
    except (PlanError, LaunchError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


def cmd_reply(root: Path, task: str, text: str) -> int:
    try:
        print(reply(root, task, text))
    except (PlanError, LaunchError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


def attach(root: Path, task_id: str) -> str:
    """Open the coordinator session that handed a task to the person, in the coordinator's sandbox, to talk it through.

    Coordinator tasks wait meanwhile. Leaving after writing has that coordinator decide how the task goes on, and the
    person's words reach the task's worker verbatim; leaving without a word changes nothing.
    """
    plan, store = load_plan(plan_path(root)), RunStore(root)
    state = store.load()
    if not state.get("run_id") or task_id in state.get("completed", []):
        raise LaunchError(f"no unfinished task {task_id!r} in a started run")
    runner = SubprocessRunner(plan.default_cli, state["run_id"])
    try:
        request, role, busy = RunEngine(root, plan, runner, state["run_id"], store).session_of(task_id)
    except KeyError:
        raise LaunchError(f"no coordinator asked you about {task_id!r}; answer with build-wheel reply") from None
    if busy:  # the person's coordinator would work beside another on the same instance
        raise LaunchError(f"the coordinator is working on {busy} now; answer once it finishes, or use build-wheel reply")
    if request.cli != "pi":
        raise LaunchError(f"the coordinator runs on {request.cli}, whose sessions build_wheel doesn't resume; use build-wheel reply")
    try:
        command, environment = runner.sandboxed(request, role, root, root / ".build_wheel", interactive=True)
    except (OSError, ValueError) as exc:
        raise LaunchError(str(exc)) from None
    session_dir = runner.session_dir(request)
    turns = len(user_messages(session_dir, request.session_id))
    lock = store.hold_attach(task_id, {"role": request.role_name, "session_dir": str(session_dir), "session_id": request.session_id, "turns": turns})
    if lock is None:
        raise LaunchError(f"someone is already answering {task_id}")
    with lock:
        store.activity.emit("user_attached", role="user", task=task_id, detail="answering its question")
        for number in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            signal.signal(number, lambda *_: None)  # pi gets them too; closing the pane must still record the answer
        subprocess.run(command, cwd=root, env=environment)
        answered = len(user_messages(session_dir, request.session_id)) > turns
        if not answered:
            store.end_attach(task_id)
            store.activity.emit("user_detached", role="user", task=task_id, detail="closed its session without a reply")
    # An answered attach stays on disk, unlocked, for the runner to apply.
    if not answered:
        return f"{task_id}: nothing written, it still waits for you"
    if store.runner_alive():
        return f"{task_id}: answered; the coordinator decides shortly"
    run_id, _ = launch(root)
    return f"{task_id}: answered; continued {run_id}"


def cmd_decide(decision: str):
    def command(root: Path) -> int:
        try:
            print(decide(root, decision))
        except (PlanError, LaunchError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        return 0

    return command


def cmd_stop(root: Path) -> int:
    RunStore(root).request_stop()
    print("stop requested")
    return 0


def cmd_tui(root: Path) -> int:
    from .tui import run_tui

    run_tui(root)
    return 0


def cmd_install_skills(target_dir: str | None, force: bool) -> int:
    try:
        paths = install_skills(Path(target_dir).expanduser() if target_dir else default_skill_dir(), force=force)
    except (FileExistsError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    for path in paths:
        print(path)
    return 0


def parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="build-wheel")
    sub = parser.add_subparsers(dest="command", required=True)
    # The aliases keep older build-wheel skill instructions (prepare, resume) working.
    for name, function, aliases in (
        ("init", cmd_init, ()),
        ("check", cmd_check, ("prepare",)),
        ("start", cmd_start, ("resume",)),
        ("status", cmd_status, ()),
        ("stop", cmd_stop, ()),
        ("approve", cmd_decide("approve"), ()),
        ("reject", cmd_decide("reject"), ()),
        ("tui", cmd_tui, ()),
        ("_run", cmd_run, ()),
    ):
        command = sub.add_parser(name, aliases=aliases)
        command.add_argument("project", nargs="?", default=".")
        command.set_defaults(function=function)
    instruction = sub.add_parser("steer", help="give the coordinator a command during a run")
    instruction.add_argument("project")
    instruction.add_argument("text")
    answer = sub.add_parser("reply", help="answer a blocked task and let it go on")
    answer.add_argument("project")
    answer.add_argument("task")
    answer.add_argument("text", nargs="?", default="", help="what its next attempt is told; empty just retries it")
    talk = sub.add_parser("attach", help="talk a blocked task through with the coordinator that asked you, in its pi session")
    talk.add_argument("project")
    talk.add_argument("task")
    install = sub.add_parser("install-skills")
    install.add_argument("--target-dir")
    install.add_argument("--force", action="store_true")
    install.set_defaults(function=cmd_install_skills)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "install-skills":
            return args.function(args.target_dir, args.force)
        if args.command == "steer":
            return cmd_steer(project_path(args.project), args.text)
        if args.command == "reply":
            return cmd_reply(project_path(args.project), args.task, args.text)
        if args.command == "attach":
            return cmd_attach(project_path(args.project), args.task)
        return args.function(project_path(args.project))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
