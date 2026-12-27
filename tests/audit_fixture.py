"""Run the real plan check without spending a model call in lifecycle tests."""

import io
import json
from contextlib import redirect_stdout
from unittest import mock

from build_wheel.cli import main
from build_wheel.runner import AgentResult, SubprocessRunner


def verdict(task="verify", **changes):
    payload = {
        "verdict": "PASS",
        "summary": "The gate verifies the requested result.",
        "coverage": [{"requirement": "Verify the result", "status": "covered", "tasks": [task], "evidence": "Final gate"}],
        "informed": [],
        "worth": {"open": False},
        "findings": [],
        "questions": [],
        "counterexample": None,
        **changes,
    }
    return AgentResult(0, "BUILD_WHEEL_AUDIT " + json.dumps(payload), "")


def pass_audit(root, task):
    path = root / ".build_wheel/plan.json"
    plan = json.loads(path.read_text())
    plan["runtime"].update(model="worker/model", tiers={"dirty": {"model": "audit/model"}})
    path.write_text(json.dumps(plan))
    (root / ".build_wheel/requirements.json").write_text(json.dumps({"original_prompt": "Verify the result"}))
    with mock.patch.object(SubprocessRunner, "run", return_value=verdict(task)), redirect_stdout(io.StringIO()) as output:
        if main(["check", str(root)]) != 0:
            raise AssertionError(output.getvalue())
