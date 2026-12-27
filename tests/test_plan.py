import copy
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from build_wheel.models import Plan, PlanError
from build_wheel.plan import (
    check_plan,
    load_models,
    load_plan,
    plan_path,
    save_plan,
    set_role_runtime,
    set_role_tier,
    set_tier_model,
    template_plan,
)

# the user's own ~/.build_wheel/models.json stays out of the tests
mock.patch("build_wheel.plan.models_path", return_value=Path(tempfile.mkdtemp()) / "models.json").start()


class PlanTests(unittest.TestCase):
    def test_write_paths_are_effective_read_paths(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["tasks"] = [{"id": "one", "role": "qa", "prompt": "run checks"}]
        plan = Plan.from_dict(data)
        self.assertIn(".build_wheel", plan.roles["qa"].permissions.read)

    def test_paths_cannot_escape_project(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["roles"]["qa"]["permissions"]["read"] = ["../private"]
        with self.assertRaises(PlanError):
            Plan.from_dict(data)

    def test_round_trip(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["tasks"] = [{"id": "one", "role": "qa", "prompt": "run checks"}]
        plan = Plan.from_dict(data)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plan.json"
            save_plan(path, plan)
            self.assertEqual(load_plan(path).to_dict(), plan.to_dict())

    def test_parallel_must_be_a_whole_number_of_at_least_one(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        self.assertIsNone(Plan.from_dict(data).parallel)  # no limit
        self.assertNotIn("parallel", Plan.from_dict(data).to_dict()["runtime"])
        for bad in (0, True, 2.5, "4"):
            data["runtime"]["parallel"] = bad
            with self.assertRaisesRegex(PlanError, "runtime.parallel"):
                Plan.from_dict(data)

    def test_dependency_cycles_are_rejected(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["tasks"] = [
            {"id": "a", "role": "qa", "prompt": "a", "depends_on": ["b"]},
            {"id": "b", "role": "qa", "prompt": "b", "depends_on": ["a"]},
        ]
        with self.assertRaisesRegex(PlanError, "cycle"):
            Plan.from_dict(data)

    def test_inputs_must_name_declared_outputs_upstream_and_round_trip(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["roles"]["survey"] = {"prompt": "survey", "permissions": {"read": ["docs"]}}
        data["tasks"] = [
            {"id": "a", "role": "survey", "prompt": "a", "outputs": {"t.csv": "one row per study", "notes/": "free text"}},
            {"id": "b", "role": "survey", "prompt": "b", "outputs": {"t.csv": "other"}},
            {"id": "c", "role": "integrator", "prompt": "c", "depends_on": ["a", "b"], "inputs": {"a": ["t.csv", "notes"]}},
        ]
        plan = Plan.from_dict(data)
        self.assertEqual(plan.tasks[0].outputs, {"t.csv": "one row per study", "notes": "free text"})
        self.assertEqual(Plan.from_dict(plan.to_dict()).to_dict(), plan.to_dict())
        for change, problem in (
            (lambda tasks: tasks[2].update(depends_on=["b"]), "doesn't depend on"),
            (lambda tasks: tasks[2].update(inputs={"a": ["x.csv"]}), "doesn't declare them"),
            (lambda tasks: tasks[2].update(inputs={"a": ["t.csv"], "b": ["t.csv"]}), "two inputs named 't.csv'"),
            (lambda tasks: tasks[0].update(id="a/b"), "without '/'"),
        ):
            broken = copy.deepcopy(data)
            change(broken["tasks"])
            with self.assertRaisesRegex(PlanError, problem):
                Plan.from_dict(broken)
        broken = copy.deepcopy(data)
        broken["collaborations"] = {"auth": {"owner": "coordinator", "participants": ["coordinator"]}}
        with self.assertRaisesRegex(PlanError, "collaborations are gone"):
            Plan.from_dict(broken)

    def test_check_guards_the_compartments(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["roles"]["lab"] = {"prompt": "lab", "permissions": {"read": ["docs"], "contact": ["coordinator", "field"]}}
        data["roles"]["field"] = {"prompt": "field", "permissions": {"read": [".build_wheel/plan.json"]}}
        data["roles"]["writer"] = {"prompt": "write", "permissions": {"read": ["."]}}
        data["tasks"] = [
            {"id": "measure", "role": "lab", "prompt": "x", "outputs": {"m.csv": "mmHg"}, "review": {"by": "field"}},
            {"id": "survey", "role": "integrator", "prompt": "y", "review": {"by": "field"}},
        ]
        findings = check_plan(Plan.from_dict(data), Path("."))
        self.assertIn(("note", "core roles, which see the brief, the whole plan and every cell: coordinator, integrator, qa, writer"), findings)
        self.assertIn(("warning", "project roles in the core, which see the whole job: writer; move them into compartments"), findings)
        self.assertIn(("error", "field isn't core but can reach run metadata (.build_wheel/plan.json); give it all of .build_wheel or none of it"), findings)
        messages = "\n".join(message for _, message in findings)
        self.assertIn("pass between compartments without the core seeing them: lab -> field", messages)
        self.assertIn("field reviews work of integrator, lab, so it sees more than one compartment", messages)
        self.assertIn("reach only core roles: measure/m.csv", messages)

    def test_check_names_the_compartments_that_are_told_nothing_of_what_their_work_is_for(self):
        data = template_plan()
        data["roles"].update({name: {"prompt": name, "permissions": {}} for name in ("maker", "judge", "spare")})
        data["tasks"] = [{"id": "make", "role": "maker", "prompt": "make", "review": {"by": "judge"}}, {"id": "ship", "role": "integrator", "prompt": "ship"}]
        for told, named in (([], "maker, judge;"), (["maker"], ": judge;"), (["maker", "judge"], None)):
            data["project"]["need_to_know"] = [{"text": "For clinicians", "roles": told}] if told else []
            messages = [message for _, message in check_plan(Plan.from_dict(data), Path("/nonexistent")) if "told nothing" in message]
            self.assertEqual(len(messages), bool(named))
            self.assertIn(named or "", "".join(messages))

    def test_check_warns_when_the_final_verdict_lies_outside_the_core(self):
        data = template_plan()
        data["roles"]["judge"] = {"prompt": "judge", "permissions": {}}
        data["tasks"] = [
            {"id": "work", "role": "integrator", "prompt": "work"},
            {"id": "final", "role": "judge", "prompt": "judge", "depends_on": ["work"], "gate": {"may_rerun_from": ["work"]}},
        ]
        for role, warned in (("judge", True), ("qa", False)):
            data["tasks"][1]["role"] = role
            messages = [message for level, message in check_plan(Plan.from_dict(data), Path("/nonexistent")) if level == "warning"]
            self.assertEqual(any("isn't given the user's requirements" in message for message in messages), warned)

    def test_check_finds_template_dead_edges_shared_writes_and_secret_readers(self):
        data = template_plan()
        errors = [message for level, message in check_plan(Plan.from_dict(data), Path(".")) if level == "error"]
        self.assertTrue(any("runtime.tiers.dirty.model" in error for error in errors))
        self.assertTrue(any("brief or acceptance" in error for error in errors))
        self.assertIn("coordinator prompt is still the preset", errors[1])
        prompt = data["roles"]["coordinator"]["prompt"]
        self.assertIn("only as a last resort", prompt)
        data["roles"]["coordinator"]["prompt"] = prompt.partition("\n\n")[0]
        self.assertIn(("error", errors[1]), check_plan(Plan.from_dict(data), Path(".")))
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["roles"]["coordinator"]["prompt"] = "Coordinate. Secret: the whole job."
        data["runtime"].update(model="pi/shared", tiers={"dirty": {"model": "pi/audit"}})
        data["roles"]["qa"]["permissions"]["write"] = ["src"]
        data["roles"]["integrator"]["permissions"]["write"] = ["src/app"]
        # qa's task depends on the integrator's, so it can reach qa, but no integrator task is sure to read what qa sends
        data["tasks"] = [{"id": "one", "role": "integrator", "prompt": "x"}, {"id": "two", "role": "qa", "prompt": "y", "depends_on": ["one"]}]
        # without a gate after all other work, a failing final QA would still complete the run
        self.assertIn("no gate comes after all other tasks", "\n".join(message for level, message in check_plan(Plan.from_dict(data), Path(".")) if level == "error"))
        data["tasks"][1]["gate"] = {"may_rerun_from": ["one"]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env").write_text("")
            findings = check_plan(Plan.from_dict(data), root)
        messages = "\n".join(message for _, message in findings)
        self.assertNotIn("error", [level for level, _ in findings])
        self.assertIn("integrator -> coordinator, integrator; qa -> coordinator, integrator, qa", messages)
        self.assertNotIn("never runs", messages)  # the coordinator decides on failures and escalations
        self.assertIn("two roles can write src/app: integrator (src/app), qa (src)", messages)
        self.assertIn(".env is readable by coordinator, integrator, qa", messages)

    def test_instances_task_writes_reviews_gates_and_unassigned_tasks_round_trip_and_are_checked(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["roles"]["analyst"] = {"prompt": "analyse", "instances": 2, "permissions": {"write": ["results"]}}
        data["tasks"] = [
            {"id": "lock", "role": "coordinator", "prompt": "lock"},
            {"id": "draw", "role": "analyst", "prompt": "draw", "depends_on": ["lock"], "write": ["results/draw"], "review": {"by": "qa", "prompt": "fonts"}},
            {"id": "model", "role": "analyst", "prompt": "model", "depends_on": ["lock"]},
            {"id": "check", "prompt": "check", "depends_on": ["draw"], "gate": {"may_rerun_from": ["lock"], "approve": "auto"}},
        ]
        plan = Plan.from_dict(data)
        self.assertEqual(Plan.from_dict(plan.to_dict()).to_dict(), plan.to_dict())
        self.assertEqual((plan.roles["analyst"].instances, plan.tasks[3].role), (2, None))
        with tempfile.TemporaryDirectory() as directory:
            messages = "\n".join(message for _, message in check_plan(plan, Path(directory)))
        self.assertIn("the coordinator picks the role at run time, so permissions and messages aren't checked here for: check", messages)
        self.assertIn("analyst has 2 instances, but these tasks write all of its paths, so they take turns: model", messages)
        for change, problem in (
            (lambda tasks: tasks[1].update(write=["scripts"]), "writes outside its role"),
            (lambda tasks: tasks[1]["review"].update(by="analyst"), "its own role"),
            (lambda tasks: tasks[1]["review"].update(by="nobody"), "unknown role 'nobody'"),
            (lambda tasks: tasks[3]["gate"].update(may_rerun_from=["model"]), "may only rerun tasks it depends on"),
            (lambda tasks: tasks[3]["gate"].update(approve="sometimes"), "gate.approve"),
        ):
            broken = copy.deepcopy(data)
            change(broken["tasks"])
            with self.assertRaisesRegex(PlanError, problem):
                Plan.from_dict(broken)
        broken = copy.deepcopy(data)
        broken["roles"]["analyst"]["instances"] = 0
        with self.assertRaisesRegex(PlanError, "instances"):
            Plan.from_dict(broken)
        del broken["roles"]["coordinator"]
        for role in broken["roles"].values():
            role["permissions"]["contact"] = []
        broken["roles"]["analyst"]["instances"] = 1
        broken["tasks"] = [{"id": "check", "prompt": "check"}]
        with self.assertRaisesRegex(PlanError, "need a coordinator"):
            Plan.from_dict(broken)

    def test_a_role_model_and_thinking_level_are_set_cleared_and_checked_against_its_cli(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["runtime"]["overrides"] = {"qa": {"cli": "claude"}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            save_plan(plan_path(root), Plan.from_dict(data))
            set_role_runtime(root, "qa", "opus", "max")
            set_role_runtime(root, "integrator", "gpt", None)
            self.assertEqual(load_plan(plan_path(root)).role_runtime, {"qa": {"cli": "claude", "model": "opus", "thinking": "max"}, "integrator": {"model": "gpt"}})
            set_role_runtime(root, "integrator", None, None)
            set_role_runtime(root, "qa", None, "low")
            plan = load_plan(plan_path(root))
            self.assertEqual(plan.role_runtime, {"qa": {"cli": "claude", "thinking": "low"}})
            with self.assertRaises(PlanError):
                set_role_runtime(root, "nobody", "m", None)
            self.assertEqual(load_plan(plan_path(root)), plan)  # a rejected change writes nothing
            data["runtime"]["overrides"] = {"qa": {"cli": "claude", "thinking": "off"}, "integrator": {"cli": "aider", "thinking": "high"}}
            errors = [message for level, message in check_plan(Plan.from_dict(data), root) if level == "error"]
        self.assertIn("qa: claude takes no thinking level 'off'; use one of low, medium, high, xhigh, max", errors)
        self.assertIn("integrator: aider takes no thinking level 'high'", errors)

    def test_a_role_runs_on_its_model_type_unless_it_has_a_model_of_its_own(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        self.assertEqual({name: role["tier"] for name, role in data["roles"].items()}, {"coordinator": "smart", "integrator": "fast", "qa": "alternative"})
        data["runtime"]["tiers"] = {"smart": {"model": "openai/gpt", "thinking": "xhigh"}, "alternative": {"model": "anthropic/opus"}}
        plan = Plan.from_dict(data)
        self.assertEqual(plan.runtime_for("coordinator"), {"cli": "pi", "model": "openai/gpt", "thinking": "xhigh"})
        self.assertEqual(plan.runtime_for("integrator"), {"cli": "pi", "model": None, "thinking": None})  # fast not chosen
        data["runtime"].update(
            model="base",
            tiers={"smart": {"model": "google/gemini"}},  # this plan's choice replaces the user's as a whole
            overrides={"qa": {"model": "own/model"}, "integrator": {"cli": "claude"}},
        )
        plan = Plan.from_dict(data)
        self.assertEqual(plan.runtime_for("coordinator"), {"cli": "pi", "model": "google/gemini", "thinking": None})
        self.assertEqual(plan.runtime_for("qa"), {"cli": "pi", "model": "own/model", "thinking": None})
        self.assertEqual(plan.runtime_for("integrator"), {"cli": "claude", "model": "base", "thinking": None})
        self.assertEqual(Plan.from_dict(plan.to_dict()), plan)
        for bad in ({"roles": {"qa": "clever"}}, {"tiers": {"cheap": {}}}, {"tiers": {"fast": {"model": 3}}}):
            broken = copy.deepcopy(data)
            if "roles" in bad:
                broken["roles"]["qa"]["tier"] = bad["roles"]["qa"]
            else:
                broken["runtime"]["tiers"] = bad["tiers"]
            with self.assertRaises(PlanError):
                Plan.from_dict(broken)

    def test_model_defaults_seed_new_plans_but_cannot_change_an_existing_plan(self):
        from build_wheel.cli import cmd_init

        with tempfile.TemporaryDirectory() as directory, mock.patch("build_wheel.plan.models_path", return_value=Path(directory) / "home" / "models.json"):
            root = Path(directory)
            set_tier_model(None, "smart", "openai/gpt", "xhigh")
            set_tier_model(None, "dirty", "audit/one", None)
            self.assertEqual(cmd_init(root), 0)
            self.assertEqual(load_plan(plan_path(root)).tiers, load_models())
            set_tier_model(None, "dirty", "audit/two", None)
            set_tier_model(root, "fast", "google/flash", None)
            set_role_runtime(root, "qa", "own-model", None)
            set_role_tier(root, "qa", "fast")
            plan = load_plan(plan_path(root))
            self.assertEqual(plan.role_runtime, {})
            self.assertEqual(plan.tiers["dirty"]["model"], "audit/one")
            notes = [message for level, message in check_plan(plan, root) if level == "note" and message.startswith("model types")]
            self.assertIn("smart openai/gpt · thinking xhigh: coordinator", notes[0])
            self.assertIn("fast google/flash: integrator, qa", notes[0])
            self.assertIn("dirty audit/one: plan-auditor", notes[0])
            set_tier_model(root, "smart", None, None)
            self.assertNotIn("smart", load_plan(plan_path(root)).tiers)
            set_tier_model(root, "fast", "google/flash", "lots")
            errors = [m for level, m in check_plan(load_plan(plan_path(root)), root) if level == "error"]
            self.assertTrue(any("runtime.tiers.fast: pi takes no thinking level 'lots'" in m for m in errors))
            models_path_file = root / "home" / "models.json"
            models_path_file.write_text("{")
            with self.assertRaisesRegex(PlanError, "invalid JSON"):
                load_models()

    def test_check_warns_on_shared_vendor_and_rejects_a_role_without_a_model(self):
        data = template_plan()
        data["project"] = {"brief": "demo", "acceptance": ["works"]}
        data["runtime"]["tiers"] = {"smart": {"model": "openai/gpt"}, "alternative": {"model": "openai/mini"}, "dirty": {"model": "reviewer"}}
        del data["roles"]["integrator"]["tier"]
        with tempfile.TemporaryDirectory() as directory:
            findings = check_plan(Plan.from_dict(data), Path(directory))
        self.assertTrue(any(level == "warning" and "alternative runs on openai, like smart" in m for level, m in findings))
        self.assertTrue(any(level == "error" and "no model selected for integrator" in m for level, m in findings))
        data["runtime"]["tiers"] = {}  # one finding per model type, not per role
        with tempfile.TemporaryDirectory() as directory:
            unset = [m for _, m in check_plan(Plan.from_dict(data), Path(directory)) if m.startswith("no model selected")]
        named = [name for m in unset for name in m.removeprefix("no model selected for ").partition(";")[0].split(", ")]
        self.assertEqual(sorted(named), sorted(data["roles"]))
        self.assertEqual(len(unset), len({role.get("tier") for role in data["roles"].values()}))


if __name__ == "__main__":
    unittest.main()
