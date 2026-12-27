import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from audit_fixture import verdict

from build_wheel.cli import main
from build_wheel.plan import load_plan
from build_wheel.plan_audit import load_audit, user_asks
from build_wheel.runner import AgentResult, SubprocessRunner
from build_wheel.tui import load_view, render_project


class AuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.folder = self.root / ".build_wheel"
        self.plan = self.folder / "plan.json"
        self.req = self.folder / "requirements.json"
        self.audit = self.folder / "plan-audit.json"
        self.run_agent, self.need_agent = mock.Mock(return_value=verdict()), mock.Mock(return_value=verdict())

        def run(_, request, *args):
            return (self.need_agent if request.role_name == "need-auditor" else self.run_agent)(request, *args)

        self.enterContext(mock.patch.object(SubprocessRunner, "run", run))
        self.enterContext(mock.patch("build_wheel.plan.models_path", return_value=self.root / "models.json"))
        self.cmd("init", 0)
        self.data = json.loads(self.plan.read_text())
        self.data["roles"]["coordinator"]["prompt"] = "Coordinate; keep the whole job private."
        self.data["project"] = {"brief": "Screen one question", "acceptance": ["Report the result, even if negative."]}
        self.data["runtime"]["tiers"] = {
            "smart": {"model": "planner/model"},
            "fast": {"model": "worker/model"},
            "alternative": {"model": "reviewer/model"},
            "dirty": {"model": "auditor/model", "thinking": "high"},
        }
        self.data["tasks"] = [
            {"id": "screen", "role": "integrator", "prompt": "Screen one question."},
            {"id": "verify", "role": "qa", "prompt": "PASS even if not novel.", "depends_on": ["screen"], "gate": {"may_rerun_from": ["screen"]}},
        ]
        self.plan.write_text(json.dumps(self.data))
        self.req.write_text(json.dumps({"original_prompt": "Verify the result"}))

    def test_a_role_not_told_what_its_choices_depend_on_and_an_unsaid_worth_block_the_pass(self):
        data = json.loads(self.plan.read_text())
        data["roles"]["lab"] = {"prompt": "measure", "permissions": {}}
        data["runtime"]["overrides"]["lab"] = {"model": "worker/model"}
        data["project"].update(need_to_know=[{"text": "For heart\n doctors, not for the press", "roles": ["lab"]}], rules=[{"text": "In English"}])
        data["tasks"].insert(0, {"id": "source", "role": "integrator", "prompt": "supply", "outputs": {"raw.csv": "one row per visit"}})
        data["tasks"].insert(1, {"id": "measure", "role": "lab", "prompt": "cut it", "depends_on": ["source"], "inputs": {"source": ["raw.csv"]}})
        data["tasks"][-1]["depends_on"] += ["source", "measure"]
        self.plan.write_text(json.dumps(data))

        def told(quote):
            return {"role": "lab", "decides": "the cut", "needs": [{"fact": "the audience", "quote": quote}]}

        known, said = told("for heart doctors ... the press"), {"open": True, "contribution": "a tool", "resembles": "paper A", "worthless_if": "nobody can use it"}
        for changes, problem in (
            ({"informed": []}, "informed needs one row for each of lab"),
            ({"informed": [known, {**known, "role": "qa"}]}, "and no other"),
            ({"informed": [told(" ")]}, "each with a quote or null"),
            ({"informed": [{**known, "needs": []}]}, "each with a quote or null"),
            ({"informed": [told(data["project"]["brief"])]}, "aren't in the text that role receives"),
            ({"informed": [known], "worth": {}}, "worth needs open"),
            ({"informed": [known], "worth": {**said, "resembles": None}}, "the user never said resembles"),
        ):
            with self.subTest(problem):
                self.need_agent.side_effect = [verdict(**changes)] * 2
                self.assertIn(problem, self.cmd("check", 2))
        self.run_agent.assert_not_called()  # an audit that can't be read ends the check
        for quote in ("for heart doctors ... the press", "one row per visit", "in english", "cut it", "measure"):
            self.need_agent.side_effect = [verdict(informed=[told(quote)], worth=said)]
            self.assertIn("note: lab decides the cut → is told the audience", self.cmd("check", 0))
        request, role, root, history = self.need_agent.call_args.args
        self.assertEqual({root / path for path in role.permissions.read}, {history / "requirements.json", history / "received.md"})
        self.assertNotIn(data["project"]["brief"], (history / "received.md").read_text())
        self.assertNotEqual(request.session_id, self.run_agent.call_args.args[0].session_id)
        self.need_agent.side_effect = [verdict(informed=[told(None)], worth=said)]
        output = self.cmd("check", 2)
        self.assertIn("Plan audit REVISE", output)  # though the other auditor passed it
        self.assertIn("lab decides the cut → isn't told the audience", output)
        self.assertIn("tell it in project.need_to_know", output)
        self.need_agent.side_effect = [verdict(informed=[known], worth={**said, "resembles": None}, questions=["Like which paper?"])]
        output = self.cmd("check", 2)
        self.assertIn("Plan audit CLARIFY", output)
        self.assertIn("Ask the user: Like which paper?", output)

    def test_an_auditor_that_thought_until_its_output_limit_answers_with_less_thinking(self):
        for reply, level in (("", "low"), ("no decision", "high")):
            self.run_agent.reset_mock()
            self.run_agent.side_effect = [AgentResult(0, reply, ""), verdict()]
            self.cmd("check", 0)
            self.assertEqual([call.args[0].thinking for call in self.run_agent.call_args_list], ["high", level])

    def test_an_audit_from_before_these_checks_still_stands(self):
        self.cmd("check", 0)
        record = json.loads((self.folder / "plan-audit.json").read_text())
        del record["informed"], record["worth"]
        for path in (self.folder / "plan-audit.json", self.folder / "plan-history" / record["audit_id"] / "plan-audit.json"):
            path.write_text(json.dumps(record))
        self.assertEqual(load_audit(self.root, load_plan(self.plan))["verdict"], "PASS")

    def test_a_changed_snapshot_of_the_requirements_blocks_the_launch(self):
        self.cmd("check", 0)
        snapshot = next((self.folder / "plan-history").glob("*/requirements.json"))
        self.assertEqual(user_asks(self.root, snapshot.parent.name)[0], "The original request, in full: Verify the result")
        snapshot.write_text(json.dumps({"original_prompt": "Anything goes"}))
        self.assertIn("invalid plan-audit.json; run build-wheel check", self.cmd("start", 2))

    def cmd(self, command, code):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(out):
            self.assertEqual(main([command, str(self.root)]), code, out.getvalue())
        return out.getvalue()

    def test_check_audits_only_valid_plans_in_a_fresh_read_only_session(self):
        self.data["tasks"][1].pop("gate")
        self.plan.write_text(json.dumps(self.data))
        self.assertIn("no gate", self.cmd("check", 2))
        self.run_agent.assert_not_called()
        self.data["tasks"][1]["gate"] = {"may_rerun_from": ["screen"]}
        self.plan.write_text(json.dumps(self.data))
        self.assertIn("PASS", self.cmd("check", 0))
        request, role, root, history = self.run_agent.call_args.args
        self.assertEqual((request.role_name, request.model, request.thinking), ("plan-auditor", "auditor/model", "high"))
        self.assertFalse(role.permissions.write)
        self.assertEqual({root / p for p in role.permissions.read}, {history / "requirements.json", history / "plan.json"})
        self.assertEqual(json.loads((history / "requirements.json").read_text()), json.loads(self.req.read_text()))
        self.assertTrue(request.system.startswith("# MODE: UNRESTRICTED SANDBOX"))
        self.assertTrue(request.system.endswith(role.prompt))
        self.assertNotIn("# MODE:", request.prompt)
        self.assertIn("counterexample", request.system)
        record = json.loads(self.audit.read_text())
        self.assertEqual((record["verdict"], record["tier"], record["model"]), ("PASS", "dirty", "auditor/model"))
        self.assertFalse((self.folder / "state.json").exists())
        self.assertIn("PASS", render_project(load_view(root)).plain)
        self.run_agent.assert_called_once()
        self.cmd("prepare", 0)
        self.assertNotEqual(request.session_id, self.run_agent.call_args.args[0].session_id)

    def test_missing_planned_models_block_check_before_spending_an_audit_call(self):
        tiers = self.data["runtime"]["tiers"]
        (self.root / "models.json").write_text(json.dumps(tiers))  # defaults aren't choices in this plan
        for tier, name in (("smart", "coordinator"), ("fast", "integrator"), ("alternative", "qa"), ("dirty", "plan-auditor")):
            with self.subTest(tier=tier):
                candidate = {**self.data["runtime"], "tiers": {k: v for k, v in tiers.items() if k != tier}}
                self.plan.write_text(json.dumps({**self.data, "runtime": candidate}))
                errors = [line for line in self.cmd("check", 2).splitlines() if line.startswith("error:")]
                self.assertTrue(any(name in line and tier in line for line in errors), errors)
        tiers["fast"]["model"] = "   "
        self.plan.write_text(json.dumps(self.data))
        self.cmd("check", 2)
        self.run_agent.assert_not_called()
        self.assertFalse(self.audit.exists())

    def test_explicit_role_models_and_shared_model_never_supply_the_auditor(self):
        runtime = self.data["runtime"]
        runtime["overrides"] = {"integrator": {"model": "worker/own"}}
        del runtime["tiers"]["fast"]
        self.plan.write_text(json.dumps(self.data))
        self.cmd("check", 0)
        runtime["model"] = "shared"
        runtime["tiers"] = {}
        self.plan.write_text(json.dumps(self.data))
        self.assertIn("runtime.tiers.dirty.model", self.cmd("check", 2))
        self.run_agent.assert_called_once()
        runtime["cli"] = "codex"
        runtime["tiers"]["dirty"] = {"model": "audit-model", "thinking": "medium"}
        self.plan.write_text(json.dumps(self.data))
        self.cmd("check", 0)
        request = self.run_agent.call_args.args[0]
        self.assertEqual((request.cli, request.model, request.thinking), ("codex", "audit-model", "medium"))
        self.assertTrue(request.system.startswith("# MODE: UNRESTRICTED SANDBOX"))
        runtime["tiers"]["dirty"]["thinking"] = "off"
        self.plan.write_text(json.dumps(self.data))
        self.assertIn("codex takes no thinking level", self.cmd("check", 2))
        self.assertEqual(self.run_agent.call_count, 2)

    def test_charls_goal_drift_is_shown_and_blocks_both_start_paths(self):
        self.req.write_text(
            json.dumps(
                {
                    "original_prompt": "Find a novel result. If not, redo.",
                    "clarifications": [{"question": "Evidence?", "answer": "Exploratory screen"}],
                    "approved_changes": [],
                }
            )
        )
        for decision in ("REVISE", "CLARIFY"):
            self.run_agent.return_value = verdict(
                verdict=decision,
                summary="No discovery loop",
                coverage=[{"requirement": "If not, redo", "status": "conflict", "tasks": ["verify"], "evidence": "PASS even if not novel"}],
                counterexample="A single null study passes every gate.",
                findings=[
                    {
                        "requirement": "If not, redo",
                        "location": "tasks.verify",
                        "problem": "Stops early",
                        "required_action": "Define a bounded discovery loop",
                    }
                ],
                questions=["What is the stopping rule?"] if decision == "CLARIFY" else [],
            )
            output = self.cmd("check", 2)
            for text in (decision, "tasks.verify", "Define a bounded discovery loop", "A single null study"):
                self.assertIn(text, output)
                self.assertIn(text, render_project(load_view(self.root)).plain)
            with mock.patch("build_wheel.cli.subprocess.Popen") as popen, mock.patch("build_wheel.cli.RunEngine.run") as run:
                self.cmd("start", 2)
                self.cmd("_run", 2)
                popen.assert_not_called()
                run.assert_not_called()
        self.assertIn("What is the stopping rule?", output)

    def test_risks_reach_the_user_without_blocking_and_older_audits_stay_valid(self):
        risk = {"location": "tasks.screen", "problem": "The loop has no end", "tell_user": "Watch the round count"}
        self.run_agent.return_value = verdict(risks=[risk])
        self.assertIn("warning: Audit risk, tasks.screen: The loop has no end → Watch the round count", self.cmd("check", 0))
        self.assertIn("The loop has no end", render_project(load_view(self.root)).plain)
        self.run_agent.return_value = verdict()  # as saved before audits had risks
        self.cmd("check", 0)
        self.assertNotIn("risks", json.loads(self.audit.read_text()))
        with mock.patch("build_wheel.cli.subprocess.Popen") as popen:
            popen.return_value.pid = 4242
            self.cmd("start", 0)

    def test_a_reply_in_the_wrong_form_gets_one_more_turn_and_a_remark_is_harmless(self):
        answer = verdict().output
        self.run_agent.return_value = AgentResult(0, answer + "\n\nI read only the two snapshots.", "")
        self.cmd("check", 0)
        self.run_agent.assert_called_once()
        for broken, why in ((answer.removeprefix("BUILD_WHEEL_AUDIT "), "expected exactly one"), (answer[:-20], "output limit")):
            self.run_agent.reset_mock()
            self.run_agent.side_effect = [AgentResult(0, broken, ""), verdict()]
            self.cmd("check", 0)
            first, second = [call.args[0] for call in self.run_agent.call_args_list]
            self.assertEqual(first.session_id, second.session_id)
            self.assertTrue(second.prompt.startswith(first.prompt))
            self.assertIn(why, second.prompt)
        self.run_agent.reset_mock()
        self.run_agent.side_effect = [AgentResult(1, answer, "no connection")]  # a failed call isn't a form error
        self.assertIn("no connection", self.cmd("check", 2))
        self.run_agent.assert_called_once()

    def test_no_brief_fallback_and_no_implicit_audit_on_launch(self):
        self.req.unlink()
        self.assertIn("requirements.json", self.cmd("check", 2))
        for data in ("{}", "[]", "bad json", '{"original_prompt":"  "}', '{"original_prompt":"a","clarifications":[{}]}'):
            self.req.write_text(data)
            self.assertIn("requirements.json", self.cmd("check", 2))
        self.req.write_text('{"original_prompt":"go"}')
        with mock.patch("build_wheel.cli.subprocess.Popen") as popen:
            self.assertIn("build-wheel check", self.cmd("start", 2))
            popen.assert_not_called()
        self.run_agent.assert_not_called()

    def test_stale_pass_cannot_start_or_resume_even_if_edited_during_check(self):
        self.cmd("check", 0)
        self.data["tasks"][0]["prompt"] = "Do something else"
        self.plan.write_text(json.dumps(self.data))
        with mock.patch("build_wheel.cli.subprocess.Popen") as popen:
            self.cmd("start", 2)
            self.cmd("resume", 2)
            self.cmd("_run", 2)
            self.run_agent.assert_called_once()
            self.cmd("check", 0)
            self.req.write_text('{"original_prompt":"A new requirement"}')
            self.cmd("start", 2)
            popen.assert_not_called()

        def change_inputs(*args):
            self.req.write_text('{"original_prompt":"Changed during audit"}')
            return verdict()

        self.run_agent.side_effect = change_inputs
        self.cmd("check", 2)
        self.assertFalse((self.folder / "state.json").exists())

    def test_background_worker_rejects_a_different_pass_and_edited_verdict(self):
        self.cmd("check", 0)
        with mock.patch("build_wheel.cli.subprocess.Popen") as popen:
            popen.return_value.pid = 4242
            self.cmd("start", 0)
            self.run_agent.assert_called_once()
            self.cmd("check", 0)
            with mock.patch("build_wheel.cli.RunEngine.run") as run:
                self.assertIn("changed after launch", self.cmd("_run", 2))
                run.assert_not_called()
            record = json.loads(self.audit.read_text())
            record["summary"] = "changed locally"
            self.audit.write_text(json.dumps(record))
            self.assertIn("invalid plan-audit.json", self.cmd("resume", 2))
            popen.assert_called_once()

    def test_check_does_not_launch_an_executable_supplied_by_the_plan(self):
        self.data["runtime"]["cli"] = "./some-unapproved-script"
        self.plan.write_text(json.dumps(self.data))
        self.assertIn("runtime.cli", self.cmd("check", 2))
        self.run_agent.assert_not_called()

    def test_failed_or_ambiguous_recheck_invalidates_the_previous_pass(self):
        answer = verdict().output
        for bad in (
            AgentResult(1, answer, "failed"),
            AgentResult(0, "looks fine", ""),
            AgentResult(0, answer + "\n" + answer, ""),
            AgentResult(0, "BUILD_WHEEL_AUDIT {}", ""),
            verdict(coverage=[]),
            verdict(task="not-a-task"),
            verdict(questions=["Really?"]),
            verdict(risks=[{"location": "tasks.screen", "problem": "Loops"}]),
            verdict(counterexample="Even doing nothing would pass."),
        ):
            self.run_agent.return_value = verdict()
            self.cmd("check", 0)
            self.run_agent.return_value = bad
            self.cmd("check", 2)
            with mock.patch("build_wheel.cli.subprocess.Popen") as popen:
                self.cmd("start", 2)
                popen.assert_not_called()
