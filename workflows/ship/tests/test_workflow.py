import importlib.util
import json
from pathlib import Path
import unittest

from jinja2 import Environment, StrictUndefined
import yaml


WORKFLOW = yaml.safe_load((Path(__file__).resolve().parents[1] / "workflow.yaml").read_text())
AGENTS = {agent["name"]: agent for agent in WORKFLOW["agents"]}


def first_route(step, output, autopilot=False, resolver_round=None, reviewed=True,
                fix_round=None, max_ci_fix_rounds=2, decision_model="", reruns=None):
    context = {"output": output, "workflow": {"input": {
        "autopilot": autopilot, "max_autopilot_rounds": 2, "max_conflict_rounds": 2,
        "max_ci_fix_rounds": max_ci_fix_rounds, "decision_model": decision_model}}}
    if resolver_round is not None:
        context["conflict_resolver"] = {"output": {"round": resolver_round}}
    if fix_round is not None:
        context["ci_fixer"] = {"output": {"round": fix_round}}
    if reruns is not None:
        context["ci_rerun"] = {"output": {"reruns": reruns}}
    if reviewed:
        context["review"] = {"output": {"merge_readiness": "ready"}}
    for route in AGENTS[step]["routes"]:
        when = route.get("when")
        if when is None or Environment().from_string(when).render(**context).strip() == "True":
            return route["to"]
    raise AssertionError(f"no route matched for {output}")


class MergeRoutingTests(unittest.TestCase):
    def test_merge_runs_the_script_without_the_skill(self):
        step = AGENTS["merge"]
        self.assertEqual(step["type"], "script")
        self.assertNotIn("plugins", step)
        self.assertTrue(step["args"][0].endswith("/scripts/merge.py"))

    def test_successful_merge_ends_the_run(self):
        self.assertEqual(first_route("merge", {"merged": True, "blocked_by_conflicts": False}), "$end")

    def test_unmerged_without_conflicts_fails_the_run(self):
        for autopilot in (False, True):
            with self.subTest(autopilot=autopilot):
                route = first_route("merge", {"merged": False, "blocked_by_conflicts": False}, autopilot)
                self.assertEqual(route, "merge_failed")
        self.assertEqual(AGENTS["merge_failed"]["type"], "terminate")
        self.assertEqual(AGENTS["merge_failed"]["status"], "failed")

    def test_conflicts_at_merge_time_are_checked_again(self):
        blocked = {"merged": False, "blocked_by_conflicts": True}
        for autopilot in (False, True):
            self.assertEqual(first_route("merge", blocked, autopilot), "conflict_check")


class ConflictRoutingTests(unittest.TestCase):
    def test_conflicts_are_resolved_automatically_until_the_budget_is_spent(self):
        conflicting = {"conflicting": True}
        for autopilot in (False, True):
            with self.subTest(autopilot=autopilot):
                self.assertEqual(first_route("conflict_check", conflicting, autopilot), "conflict_resolver")
                self.assertEqual(first_route("conflict_check", conflicting, autopilot, resolver_round=1),
                                 "conflict_resolver")
        self.assertEqual(first_route("conflict_check", conflicting, resolver_round=2), "merge_conflicts")
        self.assertEqual(first_route("conflict_check", conflicting, True, resolver_round=2), "merge_blocked")

    def test_the_draft_pr_is_checked_before_the_review(self):
        routes = [r["to"] for r in AGENTS["ship_draft"]["routes"]]
        self.assertEqual(routes, ["conflict_check"])
        self.assertEqual(first_route("conflict_check", {"conflicting": False}, reviewed=False), "review")
        self.assertEqual(first_route("conflict_check", {"conflicting": True}, reviewed=False), "conflict_resolver")

    def test_once_reviewed_a_clean_branch_goes_on_to_ci(self):
        self.assertEqual(first_route("conflict_check", {"conflicting": False}), "ci_wait")
        self.assertEqual(first_route("conflict_check", {"conflicting": False}, resolver_round=5), "ci_wait")

    def test_every_resolution_is_checked_again_before_ci(self):
        for resolved in (True, False):
            self.assertEqual(first_route("conflict_resolver", {"resolved": resolved}), "conflict_check")
        options = {o["value"]: o["route"] for o in AGENTS["merge_conflicts"]["options"]}
        self.assertEqual(options, {"resolve": "conflict_resolver", "stop": "stopped"})


class CiWaitRoutingTests(unittest.TestCase):
    def test_publish_checks_for_conflicts_before_any_ci_wait_or_merge(self):
        for autopilot in (False, True):
            with self.subTest(autopilot=autopilot):
                context = {
                    "output": {}, "workflow": {"input": {"autopilot": autopilot}},
                    "review": {"output": {"merge_readiness": "ready"}},
                }
                routes = [r for r in AGENTS["publish"]["routes"]
                          if r.get("when") is None
                          or Environment().from_string(r["when"]).render(**context).strip() == "True"]
                self.assertEqual(routes[0]["to"], "conflict_check")
        self.assertNotIn("merge", [r["to"] for r in AGENTS["publish"]["routes"]])

    def test_ci_result_gates_the_merge(self):
        self.assertEqual(first_route("ci_wait", {"ok": True, "passed": True}), "merge_gate")
        self.assertEqual(first_route("ci_wait", {"ok": True, "passed": True}, autopilot=True), "merge")
        self.assertEqual(AGENTS["ci_failed"]["status"], "failed")
        options = {o["value"]: o["route"] for o in AGENTS["ci_failed_gate"]["options"]}
        self.assertEqual(options, {"fix": "ci_fixer", "retry": "ci_wait", "merge": "merge", "stop": "stopped"})

    def test_failed_ci_is_fixed_automatically_until_the_budget_is_spent(self):
        failed = {"ok": True, "passed": False}
        for autopilot in (False, True):
            with self.subTest(autopilot=autopilot):
                self.assertEqual(first_route("ci_wait", failed, autopilot), "ci_fixer")
                self.assertEqual(first_route("ci_wait", failed, autopilot, fix_round=1), "ci_fixer")
        self.assertEqual(first_route("ci_wait", failed, fix_round=2), "ci_failed_gate")
        self.assertEqual(first_route("ci_wait", failed, True, fix_round=2), "ci_failed")

    def test_a_zero_budget_always_asks(self):
        failed = {"ok": True, "passed": False}
        self.assertEqual(first_route("ci_wait", failed, max_ci_fix_rounds=0), "ci_failed_gate")
        self.assertEqual(first_route("ci_wait", failed, True, max_ci_fix_rounds=0), "ci_failed")

    def test_ci_that_could_not_be_verified_is_not_sent_to_the_fixer(self):
        unverified = {"ok": False, "passed": False, "error": "HTTP 401"}
        self.assertEqual(first_route("ci_wait", unverified), "ci_failed_gate")
        self.assertEqual(first_route("ci_wait", unverified, autopilot=True), "ci_failed")

    def test_a_pushed_ci_fix_is_checked_for_conflicts_then_waited_on_again(self):
        for autopilot in (False, True):
            self.assertEqual(first_route("ci_fixer", {"pushed": True, "retry_ci": False}, autopilot),
                             "conflict_check")
        self.assertEqual(first_route("conflict_check", {"conflicting": False}), "ci_wait")

    def test_a_flaky_failure_is_re_run(self):
        for autopilot in (False, True):
            self.assertEqual(first_route("ci_fixer", {"pushed": False, "retry_ci": True}, autopilot),
                             "ci_wait")

    def test_a_ci_fix_that_could_not_help_stops_for_a_human_or_fails_autopilot(self):
        stuck = {"pushed": False, "retry_ci": False}
        self.assertEqual(first_route("ci_fixer", stuck), "ci_failed_gate")
        self.assertEqual(first_route("ci_fixer", stuck, autopilot=True), "ci_failed")

    def test_merge_is_pinned_to_the_ci_verified_head(self):
        self.assertEqual(AGENTS["merge"]["args"][-1], "{{ ci_wait.output.head_sha }}")



SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_SPEC = importlib.util.spec_from_file_location("ship_ci_triage_for_workflow_test", SCRIPTS / "ci_triage.py")
ci_triage = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ci_triage)

HEAD = "a" * 40
INPUTS = {"autopilot": False, "max_ci_fix_rounds": 2, "decision_model": "microsoft-decision-1-1",
          "coder_model": "claude-opus-5.5", "coder_model_light": "claude-sonnet-5.5"}


def strict(template, **context):
    return Environment(undefined=StrictUndefined).from_string(template).render(**context)


def route_in(step, output, state):
    for route in AGENTS[step]["routes"]:
        when = route.get("when")
        if when is None or strict(when, output=output, **state).strip() == "True":
            return route["to"]
    raise AssertionError(f"no route matched for {output}")


def flaky_decision(probability=0.97):
    rest = (1 - probability) / 3
    return {"ok": True, "model": "microsoft-decision-1-1", "cause": {
        "kind": "choice", "value": "flaky",
        "probabilities": {"change": rest, "flaky": probability, "infrastructure": rest, "unclear": rest}}}


class CiTriageRoutingTests(unittest.TestCase):
    def test_failed_ci_is_triaged_first_only_with_a_decision_model(self):
        failed = {"ok": True, "passed": False}
        model = "microsoft-decision-1-1"
        self.assertEqual(first_route("ci_wait", failed, decision_model=model), "ci_failure_logs")
        self.assertEqual(first_route("ci_wait", failed, True, decision_model=model), "ci_failure_logs")
        self.assertEqual(first_route("ci_wait", failed, decision_model=""), "ci_fixer")
        unverified = {"ok": False, "passed": False}
        self.assertEqual(first_route("ci_wait", unverified, decision_model=model), "ci_failed_gate")

    def test_triage_reruns_spend_the_same_budget_as_fix_rounds(self):
        failed = {"ok": True, "passed": False}
        model = "microsoft-decision-1-1"
        self.assertEqual(first_route("ci_wait", failed, decision_model=model, reruns=1), "ci_failure_logs")
        self.assertEqual(first_route("ci_wait", failed, decision_model=model, reruns=2), "ci_failed_gate")
        self.assertEqual(first_route("ci_wait", failed, decision_model=model, reruns=1, fix_round=1),
                         "ci_failed_gate")
        self.assertEqual(first_route("ci_wait", failed, True, decision_model=model, reruns=1, fix_round=1),
                         "ci_failed")
        self.assertEqual(first_route("ci_wait", failed, decision_model=model, max_ci_fix_rounds=0),
                         "ci_failed_gate")

    def test_only_a_sure_verdict_skips_the_fixer(self):
        self.assertEqual(first_route("ci_failure_logs", {"triage": True}), "ci_triage")
        self.assertEqual(first_route("ci_failure_logs", {"triage": False}), "ci_fixer")
        self.assertEqual([r["to"] for r in AGENTS["ci_triage"]["routes"]], ["ci_rerun"])
        self.assertEqual(first_route("ci_rerun", {"rerun": True}), "ci_wait")
        self.assertEqual(first_route("ci_rerun", {"rerun": False}), "ci_fixer")

    def test_the_triage_step_is_a_decision_reached_only_after_fresh_logs(self):
        step = AGENTS["ci_triage"]
        self.assertEqual(step["type"], "decision")
        self.assertEqual(step["model"], "{{ workflow.input.decision_model }}")
        self.assertEqual(list(step["questions"]["cause"]["options"]),
                         ["change", "flaky", "infrastructure", "unclear"])
        self.assertEqual(set(ci_triage.RERUN_VERDICTS) - set(step["questions"]["cause"]["options"]), set())
        into = {a["name"] for a in WORKFLOW["agents"] for r in a.get("routes", []) if r["to"] == "ci_triage"}
        self.assertEqual(into, {"ci_failure_logs"})
        into = {a["name"] for a in WORKFLOW["agents"] for r in a.get("routes", []) if r["to"] == "ci_rerun"}
        self.assertEqual(into, {"ci_triage"})

    def test_the_triage_scripts_read_their_own_previous_output_only_when_it_exists(self):
        base = {"workflow": {"input": INPUTS}, "bootstrap": {"output": {"name_with_owner": "o/r"}},
                "ci_wait": {"output": {"head_sha": HEAD}}, "planner": {"output": {"summary": "S"}},
                "coder": {"output": {"files_changed": ["x.py"]}},
                "ci_failure_logs": {"output": {"head_sha": HEAD, "triage": True, "context": {}}},
                "ci_triage": {"output": {"ok": False}}}
        first = json.loads(strict(AGENTS["ci_failure_logs"]["stdin"], **{**base, "ci_failure_logs": {"output": None}}))
        self.assertEqual(first["previous"], {})
        self.assertEqual(first["files_changed"], ["x.py"])
        again = json.loads(strict(AGENTS["ci_failure_logs"]["stdin"], **base))
        self.assertEqual(again["previous"]["head_sha"], HEAD)
        applied = json.loads(strict(AGENTS["ci_rerun"]["stdin"], **base))
        self.assertEqual(applied["previous"], {})
        self.assertEqual(applied["decision_model"], "microsoft-decision-1-1")
        applied = json.loads(strict(AGENTS["ci_rerun"]["stdin"], **base, ci_rerun={"output": {"reruns": 1}}))
        self.assertEqual(applied["previous"], {"reruns": 1})

    def test_the_fixer_sees_the_triage_hint_only_for_the_failure_it_was_given(self):
        prompt = AGENTS["ci_fixer"]["prompt"]
        wait = {"head_sha": HEAD, "summary": "PR CI did not pass: CI #1 attempt 1", "findings": [], "error": ""}
        rerun = {"rerun": False, "hint": "guessed `flaky` — check it yourself", "head_sha": HEAD,
                 "ci_summary": wait["summary"]}

        def render(**rerun_overrides):
            context = {"ci_wait": {"output": wait}, "ci_rerun": {"output": {**rerun, **rerun_overrides}},
                       "ship_draft": {"output": {"pr_number": 7}}, "planner": {"output": {
                           "plan": "", "verification_commands": []}},
                       "bootstrap": {"output": {}}, "worktree_verify": {"output": {}}}
            return Environment().from_string(prompt).render(**context)

        self.assertIn("**Triage hint:**", render())
        self.assertNotIn("**Triage hint:**", render(ci_summary="PR CI did not pass: CI #1 attempt 2"))
        self.assertNotIn("**Triage hint:**", render(head_sha="b" * 40))
        self.assertNotIn("**Triage hint:**", render(hint=""))
        self.assertNotIn("**Triage hint:**", Environment().from_string(prompt).render(
            ci_wait={"output": wait}, ship_draft={"output": {"pr_number": 7}}, bootstrap={"output": {}},
            worktree_verify={"output": {}}, planner={"output": {"plan": "", "verification_commands": []}}))

    def simulate(self, max_rounds, fixer_pushes):
        """Drive the CI loop with CI failing forever and the triage always sure it is flaky."""
        state = {"workflow": {"input": {**INPUTS, "max_ci_fix_rounds": max_rounds}}}
        heads, actions, step = iter(c * 40 for c in "abcdefghij"), [], "ci_wait"
        head = next(heads)
        for _ in range(100):
            if step == "ci_wait":
                output = {"ok": True, "passed": False, "head_sha": head, "summary": f"{head} {len(actions)}",
                          "findings": [{"title": "PR CI did not pass",
                                        "body": f"https://github.com/o/r/actions/runs/1/job/{len(actions)}"}]}
            elif step == "ci_failure_logs":
                output = ci_triage.gather({"ci": state["ci_wait"]["output"], "previous": (
                    state.get("ci_failure_logs") or {}).get("output")}, fetch=lambda *a: {
                    "job_id": a[2], "log_tail": "Timeout", "annotations": []})
            elif step == "ci_triage":
                output = flaky_decision()
            elif step == "ci_rerun":
                output = ci_triage.apply({"ci": state["ci_wait"]["output"], "decision": state["ci_triage"]["output"],
                                          "gathered": state["ci_failure_logs"]["output"],
                                          "previous": (state.get("ci_rerun") or {}).get("output")})
                if output["rerun"]:
                    actions.append("rerun")
            elif step == "ci_fixer":
                round_ = (state["ci_fixer"]["output"]["round"] if "ci_fixer" in state else 0) + 1
                output = {"round": round_, "pushed": fixer_pushes, "retry_ci": not fixer_pushes}
                actions.append("fix")
                if fixer_pushes:
                    head = next(heads)
            elif step == "conflict_check":
                output = {"conflicting": False}
                state["review"] = {"output": {}}
            else:
                return actions, step
            state[step] = {"output": output}
            step = route_in(step, output, state)
        raise AssertionError("the CI loop did not terminate")

    def test_the_automatic_ci_loop_is_bounded_by_max_ci_fix_rounds(self):
        for max_rounds in (0, 1, 2, 5):
            for pushes in (False, True):
                with self.subTest(max_rounds=max_rounds, fixer_pushes=pushes):
                    actions, end = self.simulate(max_rounds, pushes)
                    self.assertEqual(end, "ci_failed_gate")
                    self.assertEqual(len(actions), max_rounds)
        self.assertEqual(self.simulate(2, False)[0], ["rerun", "fix"])
        self.assertEqual(self.simulate(5, True)[0], ["rerun", "fix", "rerun", "fix", "rerun"])


class PlanApprovalRoutingTests(unittest.TestCase):
    def route(self, questions=(), ask=True, auto=True, asked=False, revised=False):
        context = {"output": {"open_questions": list(questions)}, "workflow": {"input": {
            "ask_questions": ask, "auto_approve_plan": auto, "autopilot": False}}}
        if asked:
            context["ask_questions"] = {"output": {"transcript": "Q: A"}}
        if revised:
            context["plan_approval"] = {"output": {"selected": "revise"}}
        return route_in("planner", context.pop("output"), context)

    def test_a_first_pass_plan_without_questions_is_approved_automatically(self):
        self.assertEqual(self.route(), "coder_route")
        self.assertEqual(AGENTS["planner"]["routes"][-1], {"to": "plan_approval"})

    def test_a_human_still_approves_every_other_plan(self):
        for case in ({"auto": False}, {"ask": False}, {"asked": True}, {"revised": True}):
            with self.subTest(**case):
                self.assertEqual(self.route(**case), "plan_approval")
        self.assertEqual(self.route([{"question": "Q"}]), "ask_questions")


class CoderPickTests(unittest.TestCase):
    def pick(self, inputs=None, complexity=None, ran=True):
        inputs = {**INPUTS, **(inputs or {})}
        route = strict(AGENTS["coder_route"]["value"], workflow={"input": inputs}).strip() == "True"
        context = {"workflow": {"input": inputs}, "coder_route": {"output": route}}
        if ran:
            context["coder_complexity"] = {"output": complexity}
        return route, yaml.safe_load(strict(AGENTS["coder_pick"]["value"], **context))

    def low(self, p_low, ok=True, level=None):
        rest = (1 - p_low) / 2
        return {"ok": ok, "model": "microsoft-decision-1-1", "complexity": {
            "kind": "score", "level": level or ("Low" if p_low > 0.5 else "Medium"), "score": 0.4,
            "probabilities": {"Low": p_low, "Medium": rest, "High": rest}}}

    def test_the_picker_runs_once_before_the_first_coder_round(self):
        self.assertEqual(first_route("planner", {"open_questions": []}, autopilot=True), "coder_route")
        options = {o["value"]: o["route"] for o in AGENTS["plan_approval"]["options"]}
        self.assertEqual(options["approve"], "coder_route")
        into = {a["name"] for a in WORKFLOW["agents"] for r in a.get("routes", []) + a.get("options", [])
                if r.get("to", r.get("route")) in ("coder_route", "coder_complexity", "coder_pick")}
        self.assertEqual(into, {"planner", "plan_approval", "coder_route", "coder_complexity"})
        self.assertEqual(first_route("coder", {"complete": False, "round": 1}, autopilot=True), "coder")
        self.assertEqual({o["value"]: o["route"] for o in AGENTS["implementation_stalled"]["options"]}["continue"],
                         "coder")
        self.assertEqual(AGENTS["coder"]["model"], "{{ coder_pick.output.model }}")
        self.assertEqual(AGENTS["coder_complexity"]["type"], "decision")
        self.assertEqual([lvl["label"] for lvl in AGENTS["coder_complexity"]["questions"]["complexity"]["levels"]],
                         ["Low", "Medium", "High"])

    def test_only_a_sure_low_plan_gets_the_light_model(self):
        route, out = self.pick(complexity=self.low(0.9))
        self.assertTrue(route)
        self.assertEqual((out["model"], out["light"], out["level"]), ("claude-sonnet-5.5", True, "Low"))
        self.assertIn("P(Low) 90%", out["reason"])
        for complexity in (self.low(0.84), self.low(0.2, level="High"), self.low(0.99, ok=False),
                           {"ok": False, "error_kind": "notEnabled", "model": "m"}):
            with self.subTest(complexity=complexity):
                _, out = self.pick(complexity=complexity)
                self.assertEqual((out["model"], out["light"]), ("claude-opus-5.5", False))
        self.assertIn("notEnabled", self.pick(complexity={"ok": False, "error_kind": "notEnabled"})[1]["reason"])

    def test_an_empty_or_identical_model_turns_the_picker_off(self):
        for inputs in ({"decision_model": ""}, {"coder_model_light": ""},
                       {"coder_model_light": "claude-opus-5.5"}):
            with self.subTest(inputs=inputs):
                route, out = self.pick(inputs, ran=False)
                self.assertFalse(route)
                self.assertEqual(first_route("coder_route", route), "coder_pick")
                self.assertEqual(out["model"], "claude-opus-5.5")
                self.assertIn("picker off", out["reason"])
        self.assertEqual(first_route("coder_route", True), "coder_complexity")

    def test_a_disabled_picker_ignores_any_complexity_output(self):
        _, out = self.pick({"decision_model": ""}, complexity=self.low(0.99))
        self.assertEqual(out["model"], "claude-opus-5.5")
        _, out = self.pick({"coder_model": "gpt-6.1-sol"}, complexity=None)
        self.assertEqual(out["model"], "gpt-6.1-sol")


if __name__ == "__main__":
    unittest.main()
