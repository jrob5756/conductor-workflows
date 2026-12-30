import json
from pathlib import Path
import unittest

from jinja2 import Environment, StrictUndefined
import yaml


WORKFLOW = Path(__file__).resolve().parents[1] / "implement.yaml"
IMPLEMENTERS = {
    "coder": "epic_reviewer",
    "epic_fixer": "epic_reviewer",
    "fixer": "plan_reviewer",
}


class ImplementationEscalationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.document = yaml.safe_load(WORKFLOW.read_text())
        cls.agents = {agent["name"]: agent for agent in cls.document["agents"]}
        cls.jinja = Environment(undefined=StrictUndefined)
        cls.jinja.filters["json"] = json.dumps

    def context(self, history=(), allow_human_escalation=True):
        return {
            "workflow": {"input": {
                "plan": "feature.plan.md",
                "epic": "",
                "allow_human_escalation": allow_human_escalation,
                "max_epic_review_rounds": 4,
            }},
            "context": {"history": list(history)},
            "worktree_setup": {"output": {
                "plan": "/repo.worktrees/feature/feature.plan.md",
                "worktree_path": "/repo.worktrees/feature",
                "branch": "feature/feature",
            }},
            "epic_selector": {"output": {
                "current_epic": "EPIC-002",
                "epic_details": "Implement the next feature.",
                "plan_summary": "A two-epic plan.",
                "prerequisites_met": True,
            }},
            "coder": {"output": {
                "current_epic": "EPIC-002",
                "epic_details": "Implement the next feature.",
            }},
            "epic_reviewer": {"output": {
                "review_round": 2,
                "feedback": "Resolve the boundary case.",
                "blocking_issues": ["Boundary case is not handled."],
                "suggestions": [],
            }},
            "plan_reviewer": {"output": {
                "decision": "REQUEST_CHANGES",
                "feedback": "Resolve the integration issue.",
                "architecture_issues": [],
                "code_issues": ["Integration is incorrect."],
                "documentation_issues": [],
                "test_gaps": [],
                "suggestions": [],
            }},
        }

    def route(self, name, output, context):
        for route in self.agents[name]["routes"]:
            condition = route.get("when")
            if condition is None or self.jinja.from_string(condition).render(
                output=output, **context
            ).strip() == "True":
                return route["to"]
        self.fail(f"No matching route for {name}")

    def request(self, **overrides):
        return {
            "blocked": False,
            "needs_human_escalation": True,
            "escalation_questions": [{
                "question": "Which boundary behavior is required?",
                "choices": ["Reject (Recommended)", "Accept"],
            }],
            **overrides,
        }

    def test_questions_pause_before_review_and_resume_the_requesting_agent(self):
        for name, reviewer in IMPLEMENTERS.items():
            with self.subTest(agent=name):
                gate = f"{name}_questions"
                output = self.request()
                context = self.context()
                self.assertEqual(self.route(name, output, context), gate)
                self.assertEqual(self.agents[gate]["source"], f"{name}.output.escalation_questions")
                self.assertEqual(self.route(gate, {}, context), name)
                context["context"]["history"] = [gate]
                self.assertEqual(
                    self.route(name, self.request(needs_human_escalation=False,
                                                 escalation_questions=[]), context),
                    reviewer,
                )

    def test_unattended_and_empty_requests_preserve_existing_review_paths(self):
        for name, reviewer in IMPLEMENTERS.items():
            for enabled, output in (
                (False, self.request()),
                (True, self.request(needs_human_escalation=False)),
                (True, self.request(escalation_questions=[])),
            ):
                with self.subTest(agent=name, enabled=enabled, output=output):
                    self.assertEqual(
                        self.route(name, output, self.context(allow_human_escalation=enabled)),
                        reviewer,
                    )

    def test_verified_coder_blockers_still_halt_without_review_or_commit(self):
        for enabled in (False, True):
            context = self.context(allow_human_escalation=enabled)
            self.assertEqual(
                self.route("coder", self.request(blocked=True, needs_human_escalation=False), context),
                "epic_blocked",
            )
        self.assertEqual(
            self.route("coder", self.request(blocked=True), self.context()), "coder_questions",
        )
        self.assertEqual(self.route("epic_blocked", {}, self.context()), "$end")

    def test_question_gates_support_back_skip_and_abort_without_committing(self):
        for name in IMPLEMENTERS:
            with self.subTest(agent=name):
                gate = self.agents[f"{name}_questions"]
                self.assertEqual(gate["type"], "questions")
                for flag in ("allow_back", "allow_skip", "allow_skip_all", "allow_abort"):
                    self.assertTrue(gate[flag])
                self.assertEqual(gate["abort_route"], "$end")
                self.jinja.from_string(gate["prompt"]).render(**self.context())

    def test_resume_prompts_include_answers_and_partial_progress(self):
        for name in IMPLEMENTERS:
            with self.subTest(agent=name):
                gate = f"{name}_questions"
                context = self.context(history=[gate])
                context[name] = {"output": {
                    **context.get(name, {}).get("output", {}),
                    "progress": "Existing passing test and partial implementation.",
                }}
                context[gate] = {"output": {
                    "answered_any": True,
                    "transcript": "Use strict rejection at the boundary.",
                }}
                self.assertIn(f"{name}.output?", self.agents[name]["input"])
                self.assertIn(f"{gate}.output?", self.agents[name]["input"])
                prompt = self.jinja.from_string(self.agents[name]["prompt"]).render(**context)
                self.assertIn(context[gate]["output"]["transcript"], prompt)
                self.assertIn(context[name]["output"]["progress"], prompt)

    def test_skipped_answers_and_stale_answers_do_not_require_a_transcript(self):
        for name in IMPLEMENTERS:
            with self.subTest(agent=name):
                gate = f"{name}_questions"
                context = self.context(history=[gate])
                context[name] = {"output": context.get(name, {}).get("output", {})}
                context[gate] = {"output": {"answered_any": False}}
                prompt = self.jinja.from_string(self.agents[name]["prompt"]).render(**context)
                self.assertIn("The human skipped all questions.", prompt)

                context["context"]["history"] = ["epic_selector" if name == "coder" else "epic_reviewer"]
                context[gate]["output"] = {
                    "answered_any": True,
                    "transcript": "Stale decision from a previous epic or fix pass.",
                }
                prompt = self.jinja.from_string(self.agents[name]["prompt"]).render(**context)
                self.assertNotIn(context[gate]["output"]["transcript"], prompt)
                self.assertEqual(self.route(name, self.request(), context), gate)

    def test_human_answer_summary_includes_implementers_and_existing_reviewers(self):
        template = self.jinja.from_string(self.document["output"]["human_questions_answered"])
        self.assertEqual(template.render(), "False")
        for name in (*IMPLEMENTERS, "epic_reviewer", "plan_reviewer"):
            with self.subTest(agent=name):
                self.assertEqual(template.render(**{
                    f"{name}_questions": {"output": {"answered_any": True}},
                }), "True")
                self.assertEqual(template.render(**{
                    f"{name}_questions": {"output": {"answered_any": False}},
                }), "False")

    def test_existing_reviewer_escalation_precedes_approval_and_round_caps(self):
        output = {
            **self.request(),
            "blocking_issues": ["A real defect."],
            "review_round": 4,
        }
        context = self.context()
        self.assertEqual(self.route("epic_reviewer", output, context), "epic_reviewer_questions")
        self.assertEqual(
            self.route("epic_reviewer", {**output, "needs_human_escalation": False}, context),
            "mark_round_cap_reached",
        )
        self.assertEqual(self.route("mark_round_cap_reached", {}, context), "committer")
        self.assertEqual(
            self.route("plan_reviewer", {
                **self.request(),
                "architecture_issues": [], "code_issues": [],
                "documentation_issues": [], "test_gaps": [],
            }, context),
            "plan_reviewer_questions",
        )


class CoderModelPickerTests(unittest.TestCase):
    LIGHT = "custom-light"
    HEAVY = "custom-heavy"

    @classmethod
    def setUpClass(cls):
        cls.document = yaml.safe_load(WORKFLOW.read_text())
        cls.agents = {agent["name"]: agent for agent in cls.document["agents"]}
        cls.inputs = cls.document["workflow"]["input"]
        cls.jinja = Environment(undefined=StrictUndefined)
        cls.jinja.filters["json"] = json.dumps

    def render(self, template, **context):
        return self.jinja.from_string(template).render(**context)

    def context(self, epic="EPIC-002", decision_model="microsoft-decision-1-1",
                heavy=HEAVY, **steps):
        return {
            "workflow": {"input": {
                "coder_model": self.LIGHT,
                "coder_model_heavy": heavy,
                "decision_model": decision_model,
            }},
            "epic_selector": {"output": {
                "current_epic": epic,
                "epic_details": "Add a retry queue shared by every worker.",
                "all_complete": False,
            }},
            **steps,
        }

    def decision(self, ok=True, level="High", p_high=0.9, error_kind=None):
        output = {"ok": ok, "error_kind": error_kind}
        if ok:
            output["complexity"] = {
                "kind": "score",
                "level": level,
                "score": 2 * p_high,
                "probabilities": {"Low": (1 - p_high) / 2, "Medium": (1 - p_high) / 2,
                                  "High": p_high},
            }
        return {"output": output}

    def choose(self, decision, previous=None, **kwargs):
        steps = {"epic_complexity": decision}
        if previous is not None:
            steps["coder_model_choice"] = {"output": previous}
        return json.loads(self.render(self.agents["coder_model_choice"]["value"],
                                      **self.context(**kwargs, **steps)))

    def selector_route(self, context):
        for route in self.agents["epic_selector"]["routes"]:
            condition = route.get("when")
            if condition is None or self.render(
                condition, output=context["epic_selector"]["output"], **context
            ).strip() == "True":
                return route["to"]

    def test_defaults_use_sonnet_and_escalate_to_opus(self):
        light = self.inputs["coder_model"]["default"]
        heavy = self.inputs["coder_model_heavy"]["default"]
        self.assertRegex(light, r"^claude-sonnet-5\.\d+$")
        self.assertRegex(heavy, r"^claude-opus-5\.\d+$")
        self.assertEqual(self.agents["fixer"]["model"], light)
        self.assertEqual(self.inputs["decision_model"]["default"], "microsoft-decision-1-1")

    def test_picker_runs_after_selector_and_empty_inputs_disable_it(self):
        self.assertEqual(self.selector_route(self.context()), "epic_complexity")
        self.assertEqual(self.selector_route(self.context(decision_model="")), "coder")
        self.assertEqual(self.selector_route(self.context(heavy="")), "coder")
        done = self.context()
        done["epic_selector"]["output"]["all_complete"] = True
        self.assertEqual(self.selector_route(done), "plan_reviewer")
        self.assertEqual([r["to"] for r in self.agents["epic_complexity"]["routes"]],
                         ["coder_model_choice"])
        self.assertEqual([r["to"] for r in self.agents["coder_model_choice"]["routes"]],
                         ["coder"])

    def test_decision_context_is_the_selected_epic_as_json(self):
        step = self.agents["epic_complexity"]
        self.assertEqual(step["type"], "decision")
        self.assertEqual(self.render(step["model"], **self.context()), "microsoft-decision-1-1")
        context = json.loads(self.render(step["context"], **self.context()))
        self.assertEqual(context, {
            "epic": "EPIC-002",
            "epic_details": "Add a retry queue shared by every worker.",
        })
        levels = step["questions"]["complexity"]["levels"]
        self.assertEqual([level["label"] for level in levels], ["Low", "Medium", "High"])

    def test_only_a_confident_high_rating_selects_the_heavy_model(self):
        for decision, model, reason in (
            (self.decision(p_high=0.85), self.HEAVY, "P(High) 0.85 >= 0.85"),
            (self.decision(p_high=0.97), self.HEAVY, "Complexity High"),
            (self.decision(p_high=0.84), self.LIGHT, "Complexity High (P(High) 0.84 < 0.85)"),
            (self.decision(level="Medium", p_high=0.2), self.LIGHT, "Complexity Medium"),
            (self.decision(ok=False, error_kind="notEnabled"), self.LIGHT, "unavailable (notEnabled)"),
            ({"output": {"ok": True, "error_kind": None}}, self.LIGHT, "unavailable"),
        ):
            with self.subTest(decision=decision):
                choice = self.choose(decision)
                self.assertEqual(choice["epic"], "EPIC-002")
                self.assertEqual(choice["model"], model)
                self.assertIn(reason, choice["reason"])
                self.assertEqual(choice["choices"], [
                    {"epic": "EPIC-002", "model": model, "reason": choice["reason"]},
                ])

    def test_choices_accumulate_one_entry_per_epic(self):
        first = self.choose(self.decision(), epic="EPIC-001")
        second = self.choose(self.decision(level="Low", p_high=0.01), previous=first)
        self.assertEqual([(c["epic"], c["model"]) for c in second["choices"]],
                         [("EPIC-001", self.HEAVY), ("EPIC-002", self.LIGHT)])
        summary = self.render(self.document["output"]["coder_model_choices"],
                              coder_model_choice={"output": second})
        self.assertEqual(json.loads(summary), second["choices"])
        self.assertEqual(self.render(self.document["output"]["coder_model_choices"]), "[]")

    def test_coder_and_epic_fixer_keep_the_epics_choice_and_ignore_stale_ones(self):
        heavy_choice = self.choose(self.decision(), epic="EPIC-001")
        for name in ("coder", "epic_fixer"):
            with self.subTest(agent=name):
                template = self.agents[name]["model"]
                self.assertIn("coder_model_choice.output?", self.agents[name]["input"])
                self.assertEqual(self.render(template, **self.context(
                    epic="EPIC-001", coder_model_choice={"output": heavy_choice},
                )), self.HEAVY)
                # The previous epic's choice is never applied to the next one.
                self.assertEqual(self.render(template, **self.context(
                    epic="EPIC-002", coder_model_choice={"output": heavy_choice},
                )), self.LIGHT)
                # Picker disabled: the choice step never ran.
                self.assertEqual(self.render(template, **self.context()), self.LIGHT)


if __name__ == "__main__":
    unittest.main()
