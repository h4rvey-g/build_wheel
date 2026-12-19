from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import uuid
from pathlib import Path

from .activity import RunStore
from .graph import RunEngine
from .models import PlanError
from .plan import check_plan, load_plan, plan_path, template_plan
from .runner import SubprocessRunner
from .skills import default_skill_dir, install_skills


def project_path(value: str) -> Path:
    return Path(value).expanduser().resolve()


def cmd_init(root: Path) -> int:
    target = plan_path(root)
    if target.exists():
        print(f"plan already exists: {target}", file=sys.stderr)
        return 2
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(template_plan(), indent=2) + "\n")
    print(target)
    return 0


class LaunchError(RuntimeError):
    """The run can't be started from its current state."""


def cmd_check(root: Path) -> int:
    try:
        plan = load_plan(plan_path(root))
    except PlanError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    findings = check_plan(plan, root)
    for level, message in findings:
        print(f"{level}: {message}")
    if any(level == "error" for level, _ in findings):
        return 2
    print(f"ok: {len(plan.tasks)} tasks, {len(plan.roles)} roles")
    return 0


def launch(root: Path) -> tuple[str, subprocess.Popen]:
    """Start a detached run, or continue a stopped, failed, blocked, or crashed one."""
    plan = load_plan(plan_path(root))
    errors = [message for level, message in check_plan(plan, root) if level == "error"]
    if errors:
        raise LaunchError("; ".join(errors))
    store = RunStore(root)
    state = store.load()
    if state.get("status") == "running" and store.runner_alive():
        raise LaunchError("run already active")
    if state.get("status") == "completed":
        raise LaunchError("run already completed")
    run_id = state.get("run_id") or uuid.uuid4().hex[:12]
    state.update({"status": "running", "run_id": run_id, "started_at": time.time()})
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
        plan = load_plan(plan_path(root))
    except PlanError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    state = RunStore(root).load()
    run_id = state.get("run_id") or uuid.uuid4().hex[:12]
    runner = SubprocessRunner(plan.default_cli, run_id)
    result = RunEngine(root, plan, runner, run_id).run()
    return 0 if result.get("status") == "completed" else 1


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
        return args.function(project_path(args.project))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
