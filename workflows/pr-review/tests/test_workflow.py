from pathlib import Path
import unittest

from jinja2 import Environment, StrictUndefined
import yaml


WORKFLOW = Path(__file__).resolve().parents[1] / "workflow.yaml"


class WorkflowRoutingTests(unittest.TestCase):
    def test_reviewers_keep_tool_caches_out_of_worktree(self):
        for name in ("concept_review", "code_review", "followup_review"):
            with self.subTest(agent=name):
                instructions = self.agents[name]["system_prompt"]
                self.assertIn("ignored files", instructions)
                self.assertIn("ruff format --check --no-cache", instructions)
                self.assertIn("ruff check --no-cache", instructions)
                self.assertIn("subagents", instructions)

    def test_review_and_publication_use_pinned_base(self):
        for name in ("concept_review", "code_review", "followup_review"):
            agent = self.agents[name]
            self.assertIn("pr_worktree.output.base_sha", agent["input"])
            self.assertIn("git diff {{ pr_worktree.output.base_sha }}...HEAD", agent["prompt"])
            self.assertNotIn("{{ pr_worktree.output.remote }}/", agent["prompt"])
        for name in ("post_review", "post_followup_review", "post_approval", "post_note"):
            agent = self.agents[name]
            self.assertIn("pr_worktree.output.base_sha", agent["input"])
            self.assertIn("{{ pr_worktree.output.base_sha }}", agent["args"])

    MODEL = {"workflow": {"input": {"decision_model": "microsoft-decision-1-1"}}}
    FOLLOWUP = {"select_review": {"output": {"followup": True}}}

    @classmethod
    def setUpClass(cls):
        cls.document = yaml.safe_load(WORKFLOW.read_text())
        cls.agents = {agent["name"]: agent for agent in cls.document["agents"]}
        cls.jinja = Environment(undefined=StrictUndefined)

    def route(self, name, output, **context):
        for route in self.agents[name]["routes"]:
            condition = route.get("when")
            if condition is None or self.jinja.from_string(condition).render(
                output=output, **context
            ).strip() == "True":
                return route["to"]
        self.fail(f"No matching route for {name}")

    def test_conflicts_pause_before_review_and_resolution_restarts_on_new_head(self):
        self.assertEqual(self.route("pr_worktree", {"ok": True}), "conflict_check")
        self.assertEqual(self.route("conflict_check", {"ok": True, "conflicting": True}), "conflict_gate")
        self.assertEqual(self.route("conflict_check", {"ok": True, "conflicting": False}), "prior_review")
        self.assertEqual(self.route("conflict_check", {"ok": False, "error": "x"}), "prior_review")
        options = {o["value"]: o["route"] for o in self.agents["conflict_gate"]["options"]}
        self.assertEqual(options, {
            "ask_author": "request_rebase", "resolve": "resolution_preflight",
            "continue": "prior_review", "stop": "cleanup",
        })
        check = {"output": {"can_push": False, "head_repo": "fork/repo"}}
        values = self.agents["resolution_preflight"]["values"]
        blocked = self.jinja.from_string(values["blocked"]).render(conflict_check=check)
        self.assertEqual(blocked, "True")
        self.assertIn("maintainers", self.jinja.from_string(values["reason"]).render(conflict_check=check))
        self.assertEqual(self.route("resolution_preflight", {"blocked": True}), "conflict_gate")
        self.assertEqual(self.route("resolution_preflight", {"blocked": False}), "conflict_resolver")
        self.assertEqual(self.agents["conflict_resolver"]["plugins"], [])
        self.assertEqual(self.route("conflict_resolver", {"resolved": True}), "push_resolution")
        self.assertEqual(self.route("push_resolution", {"pushed": True}), "pr_worktree")
        self.assertEqual(self.route("push_resolution", {"pushed": False}), "conflict_gate")
        self.assertEqual(self.route("request_rebase", {"ok": True}), "cleanup")
        self.assertEqual(
            self.route("cleanup_report", {}, request_rebase={"output": {"ok": True}}), "rebase_requested",
        )
        self.assertEqual(
            self.route("cleanup_report", {}, request_rebase={"output": {"ok": False}}),
            "rebase_request_failed",
        )

    def test_conflict_gate_prompt_renders_failed_attempts_and_fork_limits(self):
        check = {"output": {
            "base_ref": "main", "summary": "Conflicts with `main` in: `a.py`", "rebase_request": "Please rebase.",
            "head_repo": "fork/repo", "head_ref": "topic", "can_push": False, "cross_repo": True,
        }}
        common = {"pr_resolver": {"output": {"pr_url": "url"}},
                  "pr_worktree": {"output": {"head_sha": "a" * 40}}, "conflict_check": check}
        template = self.jinja.from_string(self.agents["conflict_gate"]["prompt"])
        first = template.render(**common)
        self.assertIn("Please rebase.", first)
        self.assertIn("not allowed edits from maintainers", first)
        retry = template.render(
            **common,
            conflict_resolver={"output": {"summary": "Tried.", "unresolved": ["b.py"]}},
            push_resolution={"output": {"pushed": False, "error": "Conflict markers remain", "notes": ""}},
        )
        self.assertIn("pushed nothing", retry)
        self.assertIn("Conflict markers remain", retry)
        self.assertIn("- b.py", retry)

    def test_preflight_gates_unchanged_and_unknown(self):
        for status in ("unchanged", "unknown"):
            self.assertEqual(
                self.route("prior_review", {"ok": True, "change_status": status}),
                "unchanged_gate",
            )
        self.assertEqual(
            self.route("prior_review", {"ok": True, "change_status": "changed"}),
            "select_review",
        )
        self.assertEqual(self.route("prior_review", {"ok": False}), "cleanup")
        options = self.agents["unchanged_gate"]["options"]
        self.assertEqual([option["route"] for option in options], ["select_review", "cleanup"])
        self.assertEqual(self.route("select_review", {"followup": True}, **self.MODEL), "ci_start")
        self.assertEqual(self.route("select_review", {"followup": False}, **self.MODEL), "pr_facts")

    def test_account_selection_is_automatic_and_only_errors_prompt(self):
        self.assertEqual(self.route("bootstrap", {"ok": True, "auth_error": False}), "pr_resolver")
        self.assertEqual(self.route("bootstrap", {"ok": False, "auth_error": True}), "authentication_gate")
        self.assertEqual(self.route("bootstrap", {"ok": False, "auth_error": False}), "bootstrap_failed")
        gate = self.agents["authentication_gate"]
        self.assertEqual(gate["type"], "human_gate")
        self.assertEqual([option["route"] for option in gate["options"]], ["bootstrap_failed", "bootstrap"])
        self.assertEqual(self.agents["pr_resolver"]["type"], "script")
        self.assertNotIn("plugins", self.agents["pr_resolver"])

    def test_every_github_script_uses_the_same_pinned_identity(self):
        scripts = {
            "pr_resolver.py", "pr_worktree.py", "prior_review.py", "ci.py", "ci_evidence.py", "ci_retry.py",
            "post_review.py", "merge_readiness.py", "merge_pr.py",
            "conflict_check.py", "request_rebase.py", "push_resolution.py",
        }
        checked = []
        for name, agent in self.agents.items():
            args = agent.get("args", [])
            if name != "concept_evidence" and not any(
                any(argument.endswith("/" + script) for script in scripts) for argument in args
            ):
                continue
            checked.append(name)
            self.assertEqual(args[:4], [
                "{{ workflow.dir }}/scripts/github_auth.py",
                "{{ bootstrap.output.host }}", "{{ bootstrap.output.gh_user }}",
                "{{ bootstrap.output.auth_source }}",
            ], name)
            for field in ("host", "gh_user", "auth_source"):
                self.assertIn(f"bootstrap.output.{field}", agent["input"], name)
        self.assertEqual(set(checked), {
            "pr_resolver", "pr_worktree", "prior_review", "concept_evidence", "ci_start", "ci_wait", "ci_evidence", "ci_retry",
            "post_review", "post_followup_review", "post_approval", "post_note",
            "merge_readiness", "merge_pr",
            "conflict_check", "request_rebase", "push_resolution",
        })
        self.assertNotIn("GH_TOKEN", WORKFLOW.read_text())

    def test_reviewers_use_authenticated_reads_without_global_switches(self):
        for name in ("concept_review", "code_review", "followup_review"):
            self.assertIn("scripts/github_auth.py", self.agents[name]["prompt"])
            self.assertIn("Never run `gh auth switch`", self.agents[name]["prompt"])

    def test_ci_authorization_error_pauses_before_review_and_retry_does_not_rebootstrap(self):
        self.assertEqual(
            self.route("ci_start", {"ok": False, "auth_error": True}), "ci_authentication_gate",
        )
        self.assertEqual(self.route("ci_start", {"ok": False, "auth_error": False}), "cleanup")
        gate = self.agents["ci_authentication_gate"]
        self.assertEqual(gate["type"], "human_gate")
        self.assertEqual([option["route"] for option in gate["options"]], ["cleanup", "ci_start"])
        self.assertNotIn("code_review", [option["route"] for option in gate["options"]])
        self.assertEqual(
            self.route("ci_start", {"ok": True, "auth_error": False}, **self.FOLLOWUP), "followup_evidence",
        )

    def test_pr_endpoint_and_wrapper_authentication_errors_reach_retry_gate(self):
        for output in (
            {"found": False, "auth_error": True, "notes": "HTTP 403", "name_with_owner": "owner/repo"},
            {"ok": False, "found": False, "auth_error": True, "notes": "Credential expired"},
        ):
            self.assertEqual(self.route("pr_resolver", output), "pr_authentication_gate")
        self.assertEqual(
            [option["route"] for option in self.agents["pr_authentication_gate"]["options"]],
            ["pr_resolver_failed", "bootstrap"],
        )

    def test_merge_wrapper_failure_preserves_diagnostic_through_terminal_inputs(self):
        diagnostic = "Selected GitHub credential expired; nothing was executed."
        context = {
            "pr_resolver": {"output": {"pr_number": 1, "pr_url": "https://github.com/owner/repo/pull/1"}},
            "merge_pr": {"output": {"ok": False, "auth_error": True, "error": diagnostic}},
            "cleanup_report": {"output": {"summary": "Cleanup complete."}},
        }
        self.assertEqual(self.route("cleanup_report", {}, **context), "merge_failed")
        for reference in self.agents["merge_failed"]["input"]:
            agent, output, field = reference.split(".")
            self.assertIn(field, context[agent][output])
        reason = self.jinja.from_string(self.agents["merge_failed"]["reason"]).render(**context)
        self.assertIn(diagnostic, reason)

    def test_code_review_always_bracketed_by_ci(self):
        self.assertEqual(self.route("concept_review", {"blocking": [], "verdict": "good_addition"}), "ci_start")
        self.assertEqual(self.agents["concept_gate"]["options"][0]["route"], "ci_start")
        self.assertEqual(self.route("ci_start", {"ok": False}, concept_review={"output": {}}), "cleanup")
        self.assertEqual(self.route("code_review", {"findings": []}), "ci_wait")
        self.assertEqual(self.route("code_review", {"findings": [{"title": "bug"}]}), "ci_wait")
        self.assertEqual(self.route("ci_wait", {"ok": True}, code_review={"output": {}}), "build_questions")
        self.assertEqual(self.route("ci_wait", {"ok": False}), "cleanup")

    def test_followup_always_starts_and_waits_for_ci(self):
        self.assertEqual(self.route("select_review", {"followup": True}, **self.MODEL), "ci_start")
        self.assertEqual(self.route("ci_start", {"ok": True}, **self.FOLLOWUP), "followup_evidence")
        self.assertEqual(self.route("followup_evidence", {}), "followup_review")
        self.assertEqual(self.route("ci_start", {"ok": False}), "cleanup")
        self.assertEqual(self.route("followup_review", {"items": []}), "ci_wait")
        self.assertEqual(self.route("ci_wait", {"ok": True}), "build_followup_questions")
        self.assertEqual(self.route("ci_wait", {"ok": False}), "cleanup")
        self.assertIn("concept_review.output.verdict?", self.agents["ci_start"]["input"])
        self.assertIn("code_review.output.findings?", self.agents["ci_wait"]["input"])

    def test_followup_escalation_runs_ci_again_on_full_review_path(self):
        option = next(option for option in self.agents["followup_clear_gate"]["options"]
                      if option["value"] == "full_review")
        self.assertEqual(option["route"], "concept_evidence")
        self.assertEqual(self.route("concept_evidence", {}), "concept_review")
        context = {"followup_review": {"output": {}}, "concept_review": {"output": {}}, **self.FOLLOWUP}
        self.assertEqual(
            self.route("concept_review", {"blocking": [], "verdict": "good_addition"}, **context),
            "ci_start",
        )
        self.assertEqual(self.route("ci_start", {"ok": True}, **context), "code_review")
        self.assertEqual(self.route("code_review", {"findings": []}, **context), "ci_wait")
        self.assertEqual(
            self.route("ci_wait", {"ok": True}, code_review={"output": {}}, **context),
            "build_questions",
        )

    def test_failed_actions_only_take_the_advisory_path_and_retries_never_repeat_review(self):
        import json

        for followup in (False, True):
            ctx = {} if followup else {"code_review": {"output": {"findings": []}}}
            builder = "build_followup_questions" if followup else "build_questions"
            apply = "apply_followup_triage" if followup else "apply_triage"
            self.assertEqual(self.route("ci_wait", {"ok": True, "findings": []}, **ctx), builder)
            self.assertEqual(self.route("ci_wait", {"ok": True, "findings": [{"title": "External"}]}, **ctx), builder)
            self.assertEqual(self.route("ci_wait", {"ok": True, "findings": [{"actions": {"id": 11}}]}, **ctx), "ci_evidence")
            self.assertEqual(self.route("ci_evidence", {"ok": True}), "ci_diagnosis")
            fallback = self.agents["ci_diagnosis"]["on_failure"]["to"]
            self.assertEqual(self.route("ci_evidence", {"ok": False}), fallback)
            self.assertEqual(self.route(fallback, {}, **ctx), builder)
            self.assertEqual(self.route(apply, {"ok": True, "retry": [11]}), "ci_retry")
            self.assertEqual(self.route("ci_retry", {"ok": True}), "ci_wait")
            self.assertEqual(self.route("ci_retry", {"ok": False}), "cleanup")
            self.assertEqual(self.route(builder, {"ok": True, "rechecked": True, "question_count": 0}), apply)
            context = {apply: {"output": {"retry": [11]}}, "ci_start": {"output": {"runs": []}},
                       "ci_wait": {"output": {"findings": [{"actions": {"id": 11}}]}}}
            args = json.loads(self.jinja.from_string(self.agents["ci_retry"]["stdin"]).render(**context))
            self.assertEqual(args["decisions"]["retry"], [11])
        template = self.jinja.from_string(self.agents["ci_wait"]["stdin"])
        self.assertEqual(json.loads(template.render(ci_start={"output": 1}, ci_retry={"output": 2})), 2)
        self.assertEqual(self.route("cleanup_report", {}, ci_retry={"output": {"ok": False}}), "ci_failed")

    def test_verified_ci_duplicates_bypass_followup_reviewer_but_reach_reconciliation(self):
        import json

        prior = [
            {"id": "p1", "source_type": "code", "body": "Add a release note."},
            {"id": "p2", "source_type": "ci", "body": "Release note check failed."},
            {"id": "p3", "source_type": "legacy", "body": "Also update the docs."},
        ]
        for item in prior:
            item.update(kind="finding", path="", replies=[])
        history = {"output": {"prior_items": prior, "last_review_state": "COMMENTED",
                              "last_review_at": "", "last_review_commit": "", "items_dropped": 0,
                              "context_comments": []}}
        prompt = self.jinja.from_string(self.agents["followup_review"]["prompt"]).render(
            workflow={"dir": "."}, bootstrap={"output": {"host": "", "gh_user": "", "auth_source": ""}},
            pr_resolver={"output": {"pr_number": 1, "pr_title": "Update", "pr_url": ""}},
            pr_worktree={"output": {"worktree_path": ".", "branch": "topic", "base_sha": "a" * 40}},
            prior_review=history, followup_evidence={"output": {}},
        )
        self.assertIn("### `p1`", prompt)
        self.assertNotIn("### `p2`", prompt)
        self.assertNotIn("Release note check failed.", prompt)
        self.assertIn("### `p3`", prompt)
        rendered = self.jinja.from_string(self.agents["build_followup_questions"]["stdin"]).render(
            followup_review={"output": {"items": [], "duplicate_sources": []}},
            prior_review=history, ci_wait={"output": {"findings": []}},
        )
        self.assertEqual(json.loads(rendered)["prior_items"], prior)

    def test_followup_ci_findings_bypass_model_and_prevent_clear_route(self):
        import json

        findings = [{"severity": "BLOCKING", "title": "CI failed", "body": "Build failed", "suggestion": "Fix build"}]
        rendered = self.jinja.from_string(self.agents["build_followup_questions"]["stdin"]).render(
            followup_review={"output": {"items": [], "duplicate_sources": []}},
            prior_review={"output": {"prior_items": []}},
            ci_wait={"output": {"findings": findings}},
        )
        self.assertEqual(json.loads(rendered)["ci_findings"], findings)
        self.assertEqual(
            self.route("build_followup_questions", {"ok": True, "question_count": 1}),
            "followup_triage",
        )
        self.assertEqual(
            self.route("build_followup_questions", {"ok": True, "question_count": 0},
                       **self.clean_followup(auto_approve=False)),
            "followup_clear_gate",
        )
        for name in ("followup_gate", "followup_clear_gate"):
            self.assertIn("ci_wait.output.summary", self.agents[name]["input"])
            self.assertIn("{{ ci_wait.output.summary }}", self.agents[name]["prompt"])

    def test_ci_findings_are_included_without_model_filtering(self):
        import json

        rendered = self.jinja.from_string(self.agents["build_questions"]["stdin"]).render(
            code_review={"output": {"findings": []}},
            ci_wait={"output": {"findings": [{"severity": "BLOCKING", "title": "CI failed"}]}},
        )
        self.assertEqual(json.loads(rendered), {
            "code_findings": [], "ci_findings": [{"severity": "BLOCKING", "title": "CI failed"}],
        })

    def test_clean_and_dropped_findings_offer_approval(self):
        for merge in (True, False):
            workflow = {"input": {"merge": merge}}
            gate = "review_clear_gate" if merge else "review_clear_approve_only"
            self.assertEqual(self.route("build_questions", {"ok": True, "question_count": 0}, workflow=workflow), gate)
            self.assertEqual(self.route("apply_triage", {"ok": True, "approved_count": 0}, workflow=workflow), gate)
        self.assertEqual(self.route("apply_triage", {"ok": False}), "cleanup")
        self.assertEqual(self.agents["review_clear_gate"]["options"][0]["route"], "approval_writer")

    @staticmethod
    def clean_followup(auto_approve=True, merge=True, **overrides):
        context = {
            "workflow": {"input": {"auto_approve": auto_approve, "merge": merge}},
            "pr_resolver": {"output": {"state": "OPEN", "is_draft": False, "author": "them", "gh_user": "me"}},
            "prior_review": {"output": {"items_dropped": 0, "other_login_items": 0, "thread_error": ""}},
        }
        for key, value in overrides.items():
            step, field = key.split("__")
            context[step]["output"][field] = value
        return context

    def test_followups_with_everything_addressed_approve_without_a_gate(self):
        route = lambda count, **ctx: self.route("build_followup_questions", {"ok": True, "question_count": count}, **ctx)
        self.assertEqual(route(0, **self.clean_followup()), "auto_approval")
        self.assertEqual(self.route("auto_approval", {}), "confirm_threads_approve")
        self.assertEqual(route(1, **self.clean_followup()), "followup_triage")
        for unusual in ({"pr_resolver__is_draft": True}, {"pr_resolver__state": "CLOSED"},
                        {"pr_resolver__author": "ME"}, {"prior_review__items_dropped": 2},
                        {"prior_review__other_login_items": 1}, {"prior_review__thread_error": "403"}):
            with self.subTest(unusual=unusual):
                self.assertEqual(route(0, **self.clean_followup(**unusual)), "followup_clear_gate")

    def test_approving_is_the_merge_decision(self):
        self.assertEqual(self.route("post_approval", {"ok": True},
                                    workflow={"input": {"merge": True}}), "merge_readiness")
        self.assertEqual(self.route("post_approval", {"ok": True},
                                    workflow={"input": {"merge": False}}), "cleanup")
        self.assertEqual(self.route("post_approval", {"ok": False}), "cleanup")
        self.assertEqual(self.route("merge_readiness", {"ok": True, "can_merge": True}), "merge_pr")
        self.assertEqual(self.route("merge_readiness", {"ok": True, "can_merge": False}), "merge_blocked_gate")
        self.assertEqual(self.route("merge_readiness", {"ok": False}), "merge_blocked_gate")
        self.assertNotIn("merge_gate", self.agents)
        merge_sources = [
            agent["name"] for agent in self.agents.values()
            if any(route.get("to", route.get("route")) == "merge_pr"
                   for route in agent.get("routes", []) + agent.get("options", []))
        ]
        self.assertEqual(merge_sources, ["merge_readiness"])
        recheck = next(o for o in self.agents["merge_blocked_gate"]["options"] if o["value"] == "recheck")
        self.assertEqual(recheck["route"], "merge_readiness")
        self.assertIn("{{ pr_worktree.output.head_sha }}", self.agents["merge_pr"]["args"])

    def test_approval_choices_match_the_merge_policy_without_changing_other_actions(self):
        for base in ("review_clear", "followup", "followup_clear"):
            normal = self.agents[f"{base}_gate"]
            only = self.agents[f"{base}_approve_only"]
            self.assertIn("Approve and merge", normal["options"][0]["label"])
            self.assertIn("Approve only", only["options"][0]["label"])
            self.assertNotIn("merge", only["options"][0]["label"].lower())
            self.assertEqual(only["options"], [{**normal["options"][0], "label": only["options"][0]["label"]},
                                               *normal["options"][1:]])
        context = self.clean_followup(auto_approve=False, merge=False)
        self.assertEqual(self.route("build_followup_questions", {"ok": True, "question_count": 0}, **context),
                         "followup_clear_approve_only")
        for kept, blocking, gate in ((0, 0, "followup_clear_approve_only"), (1, 0, "followup_approve_only"),
                                     (1, 1, "followup_blocking_gate")):
            output = {"ok": True, "approved_count": kept, "blocking_count": blocking}
            self.assertEqual(self.route("apply_followup_triage", output, **context), gate)

    def test_preflight_inputs_are_available_at_execution(self):
        self.assertNotIn("pr_worktree.output.head_sha", self.agents["author_gate"]["input"])
        self.assertIn("pr_worktree.output.head_sha", self.agents["prior_review"]["input"])
        self.assertIn("pr_worktree.output.worktree_path", self.agents["prior_review"]["input"])

    def render_declared(self, name, field, values):
        """Render a template with only inputs the step declares, as explicit context mode does."""
        declared = {reference.rstrip("?") for reference in self.agents[name]["input"]}
        context = {}
        for path, value in values.items():
            self.assertIn(path, declared, f"{name} reads {path} without declaring it")
            node = context
            *parents, leaf = path.split(".")
            for part in parents:
                node = node.setdefault(part, {})
            node[leaf] = value
        return self.jinja.from_string(self.agents[name][field]).render(**context)

    SKIPPED = {
        "concept_skip.output.skip": True,
        "concept_skip.output.note": "Concept review skipped: docs_only (decision model, 97%; user-facing 2%).",
    }

    def test_decision_model_only_classifies_a_first_pass(self):
        for model in ("", "  "):
            with self.subTest(model=model):
                context = {"workflow": {"input": {"decision_model": model}}}
                self.assertEqual(self.route("select_review", {"followup": False}, **context), "concept_evidence")
                self.assertEqual(self.route("select_review", {"followup": True}, **context), "ci_start")
        self.assertEqual(self.route("select_review", {"followup": True}, **self.MODEL), "ci_start")
        self.assertEqual(self.route("pr_facts", {"ok": True}), "classify_pr")
        self.assertEqual(self.route("pr_facts", {"ok": False}), "concept_evidence")
        self.assertEqual(self.route("classify_pr", {"ok": False, "error_kind": "notEnabled"}), "concept_skip")
        self.assertEqual(self.route("concept_skip", {"skip": True}), "ci_start")
        self.assertEqual(self.route("concept_skip", {"skip": False}), "concept_evidence")
        self.assertEqual(self.document["workflow"]["input"]["decision_model"]["default"], "microsoft-decision-1-1")
        # The follow-up's escape to a full review never asks the decision model.
        option = next(o for o in self.agents["followup_clear_gate"]["options"] if o["value"] == "full_review")
        self.assertEqual(option["route"], "concept_evidence")

    def test_prepared_review_models_effort_and_fallback(self):
        import json

        shared = {"pr_worktree.output.worktree_path": "/repo", "pr_worktree.output.base_sha": "b" * 40,
                  "pr_worktree.output.head_sha": "a" * 40, "pr_resolver.output.pr_body": 'A "quoted" change'}
        concept = self.render_declared("concept_evidence", "stdin", {**shared, "bootstrap.output.name_with_owner": "o/r"})
        self.assertNotIn("prior", json.loads(concept))
        prior = {"last_review_commit": "c" * 40, "items_dropped": 0, "thread_error": "", "prior_items": [{"id": "p1"}]}
        data = {**shared, **{f"prior_review.output.{k}": v for k, v in prior.items()}}
        self.assertEqual(json.loads(self.render_declared("followup_evidence", "stdin", data))["prior"], prior)
        for stage in ("concept", "followup"):
            name = stage + "_review"
            for output in ({"model": "gpt-6.2-sol"}, {"model": "gpt-6.3-astra"}, {"auth_error": True}):
                inputs = {stage + "_evidence.output": output}
                model = self.render_declared(name, "model", inputs)
                self.assertEqual(model, output.get("model", "gpt-6.3-astra"))
                effort = self.jinja.from_string(self.agents[name]["reasoning"]["effort"]).render(
                    **{stage + "_evidence": {"output": output}})
                self.assertEqual(effort, "medium" if stage == "concept" and model == "gpt-6.2-sol" else "high")

    def test_skipped_concept_review_continues_as_a_first_pass(self):
        first_pass = {"select_review": {"output": {"followup": False}}}
        self.assertEqual(self.route("ci_start", {"ok": True}, **first_pass), "code_review")
        self.assertEqual(self.route("ci_wait", {"ok": True}, code_review={"output": {}}), "build_questions")

    def test_decision_step_inputs_render(self):
        import json

        classify = self.agents["classify_pr"]
        self.assertEqual(classify["type"], "decision")
        self.assertEqual(set(classify["questions"]), {"kind", "user_facing"})
        self.assertEqual(set(classify["questions"]["kind"]["options"]), {
            "docs_only", "tests_only", "dependency_bump", "ci_or_build", "refactor", "bug_fix", "feature", "other",
        })
        self.assertEqual(classify["questions"]["user_facing"]["kind"], "boolean")
        facts = {"title": "Fix typo", "files": [{"path": "README.md", "added": 1, "deleted": 1}]}
        rendered = self.render_declared("classify_pr", "context", {"pr_facts.output.context": facts})
        self.assertEqual(json.loads(rendered), facts)
        self.assertEqual(
            self.jinja.from_string(classify["model"]).render(workflow={"input": {"decision_model": " m "}}), "m",
        )
        # A checkpoint written before pr_body existed still renders.
        stdin = self.render_declared("pr_facts", "stdin", {"pr_resolver.output.pr_title": 'Say "hi"'})
        self.assertEqual(json.loads(stdin), {"title": 'Say "hi"', "body": ""})
        decision = {"ok": True, "kind": {"value": "docs_only", "probabilities": {"docs_only": 0.9}}}
        stdin = self.jinja.from_string(self.agents["concept_skip"]["stdin"]).render(
            classify_pr={"output": decision}, workflow={"input": {"decision_model": "m"}},
        )
        self.assertEqual(json.loads(stdin), {"decision": decision, "model": "m"})

    def test_templates_handle_a_skipped_concept_review(self):
        note = self.SKIPPED["concept_skip.output.note"]
        pr = {"pr_resolver.output.pr_number": 7, "pr_resolver.output.pr_title": "Fix typo",
              "pr_resolver.output.pr_url": "url"}
        cases = {
            ("comment_writer", "prompt"): {
                "pr_resolver.output.pr_number": 7, "pr_resolver.output.pr_title": "Fix typo",
                "apply_triage.output.approved": [{"id": "r1", "severity": "RECOMMENDED", "title": "t",
                                                  "path": "README.md", "line": 1, "body": "b",
                                                  "suggestion": "", "guidance": ""}],
                "apply_triage.output.approved_count": 1, "apply_triage.output.blocking_count": 0,
                "apply_triage.output.recommended_count": 1,
            },
            ("triage", "prompt"): {
                "pr_resolver.output.pr_number": 7, "pr_resolver.output.pr_title": "Fix typo",
                "pr_resolver.output.state": "OPEN", "pr_resolver.output.is_draft": False,
                "pr_resolver.output.notes": "", "build_questions.output.question_count": 1,
                "build_questions.output.blocking_count": 0, "build_questions.output.recommended_count": 1,
            },
            ("review_clear_gate", "prompt"): {
                "workflow.input.merge": True, "pr_resolver.output.pr_url": "url",
                "pr_resolver.output.author": "them", "pr_resolver.output.gh_user": "me",
                "ci_wait.output.summary": "CI passed.",
            },
            ("review_posted", "reason"): {
                "pr_resolver.output.pr_number": 7, "apply_triage.output.approved_count": 1,
                "apply_triage.output.dropped_count": 0, "apply_triage.output.reclassified_count": 0,
                "post_review.output.review_url": "url", "post_review.output.inline_posted": 1,
                "post_review.output.body_count": 0, "post_review.output.posted_count": 1,
                "post_review.output.error": "", "cleanup_report.output.summary": "Cleanup done.",
            },
            ("followup_posted", "reason"): {
                "pr_resolver.output.pr_number": 7, "post_approval.output.review_url": "url",
                "cleanup_report.output.summary": "Cleanup done.",
            },
            ("no_review", "reason"): {
                **{k: v for k, v in pr.items() if k != "pr_resolver.output.pr_title"},
                "cleanup_report.output.summary": "Cleanup done.",
            },
        }
        for (name, field), values in cases.items():
            with self.subTest(name=name):
                reviewed = self.render_declared(name, field, values)
                self.assertNotIn("skipped", reviewed)
                if name == "comment_writer":
                    # No concept_review or concept_gate output; the author-facing
                    # review never says how it was triaged.
                    self.assertNotIn("Verdict", reviewed)
                    self.assertNotIn("concept_skip", str(self.agents[name]["input"]))
                    continue
                skipped = self.render_declared(name, field, {**values, **self.SKIPPED})
                self.assertIn(note, skipped)
                not_skipped = self.render_declared(
                    name, field, {**values, "concept_skip.output.skip": False, "concept_skip.output.note": ""},
                )
                self.assertEqual(not_skipped, reviewed)

    def test_concept_pass_does_not_load_broader_review_skill(self):
        concept = self.agents["concept_review"]
        self.assertEqual(concept["plugins"], [])
        self.assertNotIn("/concept-review", concept["prompt"])
        self.assertIn("implemented perfectly", concept["system_prompt"])

    def test_index_matches_workflow(self):
        index = yaml.safe_load((WORKFLOW.parents[2] / "index.yaml").read_text())
        self.assertEqual(index["workflows"]["pr-review"]["path"], "workflows/pr-review/workflow.yaml")
        self.assertEqual(
            index["workflows"]["pr-review"]["description"],
            self.document["workflow"]["description"],
        )

    def test_repository_policy_inputs_and_review_only_exclusions(self):
        import json

        inputs = self.document["workflow"]["input"]
        self.assertEqual(inputs["ignored_checks"]["default"], ["license/cla"])
        self.assertIs(inputs["merge"]["default"], True)
        self.assertEqual(inputs["merge"]["type"], "boolean")
        for excluded in ([], ["license/cla"], ["other/check"]):
            argument = self.jinja.from_string(self.agents["ci_wait"]["args"][-1]).render(
                workflow={"input": {"ignored_checks": excluded}}
            )
            self.assertEqual(json.loads(argument), excluded)
        for name in ("merge_readiness", "merge_pr"):
            self.assertNotIn("workflow.input.ignored_checks", self.agents[name]["input"])
        for name in ("review_clear_gate", "followup_gate", "followup_clear_gate", "post_approval"):
            self.assertIn("workflow.input.merge", self.agents[name]["input"])

    def test_closed_merged_and_unknown_states_stop_before_own_pr_gate(self):
        context = {"bootstrap": {"output": {"name_with_owner": "owner/repo",
                                            "gh_logins": ["me"]}}}
        for state in ("CLOSED", "MERGED", "unknown"):
            output = {"found": True, "name_with_owner": "owner/repo",
                      "state": state, "author": "me", "gh_user": "me"}
            self.assertEqual(self.route("pr_resolver", output, **context), "pr_not_open")
        self.assertEqual(self.agents["pr_not_open"]["type"], "terminate")
        self.assertNotIn("pr_worktree", self.agents["pr_not_open"]["input"])

    def test_both_writers_use_id_body_items_and_publisher_validates(self):
        import json

        approved = [{"id": "b1", "body": "CI failure", "path": "", "line": 0}]
        items = [{"finding_id": "b1", "body": "CI did not pass"}]
        opening = 'Thanks for working on "exports".\nA few points need attention.'
        for writer, publisher, triage in (
            ("comment_writer", "post_review", "apply_triage"),
            ("followup_comment_writer", "post_followup_review", "apply_followup_triage"),
        ):
            self.assertIn("items", self.agents[writer]["output"])
            self.assertNotIn("posted_count", self.agents[writer]["output"])
            self.assertEqual(self.route(writer, {"items": []}), publisher)
            rendered = self.jinja.from_string(self.agents[publisher]["stdin"]).render(
                **{writer: {"output": {"items": items, "opening": opening}},
                   triage: {"output": {"approved": approved}},
                   "build_followup_questions": {"output": {"confirmations": []}}}
            )
            expected = {
                "mode": "findings", "opening": opening, "items": items, "approved": approved,
            }
            if writer == "followup_comment_writer":
                expected["confirmations"] = []
            self.assertEqual(json.loads(rendered), expected)

    def test_concept_note_and_approval_use_distinct_plain_modes(self):
        import json

        rendered = self.jinja.from_string(self.agents["post_review"]["stdin"]).render(
            concept_gate={"output": {"selected": "post_concept"}},
            comment_writer={"output": {"review_body": "Concept finding", "items": []}},
        )
        self.assertEqual(json.loads(rendered), {"mode": "concept", "body": "Concept finding"})
        rendered = self.jinja.from_string(self.agents["post_approval"]["stdin"]).render(
            approval_writer={"output": {"body": 'Looks good. Thanks for fixing "export"!\n'}},
        )
        self.assertEqual(json.loads(rendered), {
            "mode": "approval", "body": 'Looks good. Thanks for fixing "export"!\n',
        })
        for gate in ("followup_clear_gate", "followup_clear_approve_only"):
            rendered = self.jinja.from_string(self.agents["post_note"]["stdin"]).render(
                **{gate: {"output": {"additional_input": {"note": "Verbatim"}}}},
            )
            self.assertEqual(json.loads(rendered), {"mode": "note", "body": "Verbatim"})

    def test_all_approval_gates_use_contribution_specific_writer(self):
        for name in ("review_clear_gate", "followup_gate", "followup_clear_gate"):
            approve = next(option for option in self.agents[name]["options"]
                           if option["value"] == "approve")
            expected = "approval_writer" if name == "review_clear_gate" else "confirm_threads_approve"
            self.assertEqual(approve["route"], expected)
            self.assertNotIn("LGTM, thanks for contributing!", self.agents[name]["prompt"])
        self.assertEqual(self.route("confirm_threads_approve", {"ok": False}), "approval_writer")
        self.assertEqual(self.route("confirm_threads_note", {"ok": False}), "post_note")
        self.assertEqual(self.route("approval_writer", {"body": "Looks good, thanks!"}), "post_approval")
        self.assertEqual(self.agents["approval_writer"]["type"], "script")
        self.assertIn("approval_writer.output.body", self.agents["post_approval"]["input"])

    def approval(self, title, number=7, **optional):
        import json
        import subprocess

        writer = self.agents["approval_writer"]
        args = [self.jinja.from_string(arg).render(workflow={"dir": str(WORKFLOW.parent)})
                for arg in writer["args"]]
        stdin = self.render_declared("approval_writer", "stdin", {
            "bootstrap.output.name_with_owner": "owner/repo",
            "pr_resolver.output.pr_number": number,
            "pr_resolver.output.pr_title": title,
            **optional,
        })
        result = subprocess.run([writer["command"], *args], input=stdin, text=True, capture_output=True, check=True)
        body = json.loads(result.stdout)["body"]
        posted = self.render_declared("post_approval", "stdin", {"approval_writer.output.body": body})
        self.assertEqual(json.loads(posted), {"mode": "approval", "body": body})
        return body

    def test_approval_personalizes_recognized_titles_without_echoing_arbitrary_text(self):
        for title, phrase in (
            ("feat(cli): add JSON export", "adding JSON export"),
            ("fix: handle expired sessions", "handling expired sessions"),
            ("docs: update installation instructions", "updating the installation instructions"),
        ):
            with self.subTest(title=title):
                self.assertIn(f"Thanks for {phrase}!", self.approval(title))
        fallback = self.approval("feat: miscellaneous changes")
        for suffix in (" @someone", " [link](https://example.org)", " and more"):
            self.assertEqual(self.approval("feat: add JSON export" + suffix), fallback)
        self.assertEqual(self.approval('feat: add JSON export\n"CI passed"'), self.approval(""))

    def test_approval_reuses_confident_classification_and_handles_absent_or_uncertain_results(self):
        title = "feat: add CSV import"
        classified = self.approval(title, **{"concept_skip.output": {"kind": "docs_only", "probability": 0.98}})
        self.assertEqual(classified, self.approval("docs: revise examples"))
        unsure = self.approval(title, **{"concept_skip.output": {"kind": "docs_only", "probability": 0.4}})
        self.assertEqual(unsure, self.approval(title))
        self.assertNotEqual(unsure, classified)

    def test_followup_thanks_do_not_depend_on_thread_sync_success_or_claim_resolution(self):
        for ok in (True, False):
            body = self.approval("fix: handle expired sessions", **{"confirm_threads_approve.output.ok": ok})
            self.assertRegex(body, r"Thanks for (the updates|following up|taking another look)!$")

    def test_general_approvals_are_repeatable_across_processes_and_vary_between_prs(self):
        self.assertEqual(self.approval(""), self.approval("An unrecognized change"))
        self.assertGreater(len({self.approval("Update", number=n) for n in range(1, 6)}), 1)

    def test_followup_gates_can_resolve_fixed_threads_without_publishing(self):
        for name in ("followup_gate", "followup_blocking_gate", "followup_clear_gate"):
            options = {option["value"]: option["route"] for option in self.agents[name]["options"]}
            self.assertEqual(options["resolve_only"], "confirm_threads_only")
            self.assertEqual(options["stop"], "cleanup")
        node = self.agents["confirm_threads_only"]
        self.assertIn("{{ workflow.dir }}/scripts/sync_threads.py", node["args"])
        self.assertEqual(self.route("confirm_threads_only", {"ok": False}), "cleanup")
        self.assertEqual(self.route("cleanup_report", {}), "no_review")
        reason = self.jinja.from_string(self.agents["no_review"]["reason"])
        resolved = reason.render(
            pr_resolver={"output": {"pr_number": 7, "pr_url": "url"}},
            cleanup_report={"output": {"summary": "Cleanup: done."}},
            confirm_threads_only={"output": {"synced": 2, "error": "T9: forbidden"}},
        )
        self.assertIn("2 fixed threads confirmed and resolved", resolved)
        self.assertIn("T9: forbidden", resolved)
        untouched = reason.render(
            pr_resolver={"output": {"pr_number": 7, "pr_url": "url"}},
            cleanup_report={"output": {"summary": "Cleanup: done."}},
        )
        self.assertIn("Nothing was posted", untouched)

    def test_review_writers_request_warm_openings_without_reclassifying_findings(self):
        for name in ("comment_writer", "followup_comment_writer"):
            writer = self.agents[name]
            self.assertEqual(writer["output"]["opening"]["type"], "string")
            self.assertIn("brief, genuine appreciation", writer["system_prompt"])
            self.assertIn("not merge blockers", " ".join(writer["prompt"].split()))
        self.assertIn("including that warm opening", self.agents["comment_writer"]["prompt"])

    def test_fatal_ci_start_routes_to_failed_termination_after_cleanup(self):
        self.assertEqual(self.route("ci_start", {"ok": False}), "cleanup")
        self.assertEqual(self.route("cleanup", {"ok": True}), "cleanup_report")
        self.assertEqual(
            self.route("cleanup_report", {}, ci_start={"output": {"ok": False}}), "ci_failed"
        )
        self.assertEqual(self.agents["ci_failed"]["status"], "failed")

    def test_cleanup_and_posting_terminal_counts_are_truthful(self):
        cleanup = self.jinja.from_string(self.agents["cleanup_report"]["values"]["summary"]).render(
            cleanup={"output": {"ok": False, "worktree_removed": False,
                                "branch_deleted": False, "notes": "Dirty worktree retained."}}
        )
        self.assertIn("not removed", cleanup)
        self.assertIn("Dirty worktree retained", cleanup)
        rendered = self.jinja.from_string(self.agents["review_posted"]["reason"]).render(
            pr_resolver={"output": {"pr_number": 1}},
            apply_triage={"output": {"approved_count": 99, "dropped_count": 0,
                                     "reclassified_count": 0}},
            post_review={"output": {"posted_count": 10, "inline_posted": 8, "body_count": 2,
                                    "inline_demoted": 0, "review_url": "url", "error": ""}},
            cleanup_report={"output": {"summary": cleanup}},
        )
        self.assertIn("10 findings", rendered)
        self.assertIn("8 anchored inline and 2 in the body", rendered)
        self.assertNotIn("worktree has been removed", rendered)
        self.assertIn(cleanup, rendered)
        for route in self.agents["cleanup_report"]["routes"]:
            terminal = self.agents[route["to"]]
            self.assertIn("cleanup_report.output.summary", terminal["input"])


    def test_writer_prompt_renders_findings_without_thread_fields(self):
        prompt = self.jinja.from_string(self.agents["followup_comment_writer"]["prompt"])
        base = {"id": "b1", "severity": "BLOCKING", "title": "T", "path": "", "line": 0,
                "status": "new", "body": "B", "suggestion": "", "guidance": ""}
        threaded = {**base, "id": "b2", "thread_id": "T1", "thread_resolved": True}
        rendered = prompt.render(
            pr_resolver={"output": {"pr_number": 1, "pr_title": "x"}},
            prior_review={"output": {"last_review_at": "t", "last_interaction_at": "t"}},
            apply_followup_triage={"output": {"approved": [base, threaded], "approved_count": 2,
                                              "blocking_count": 2, "recommended_count": 0}},
            build_followup_questions={"output": {"confirmations": []}},
        )
        self.assertEqual(rendered.count("a reply on your original comment's thread"), 1)
        self.assertIn("reopens", rendered)


    def test_blocking_points_after_triage_never_offer_approval(self):
        self.assertEqual(
            self.route("apply_followup_triage", {"ok": True, "approved_count": 2, "blocking_count": 1}),
            "followup_blocking_gate",
        )
        self.assertEqual(
            self.route("apply_followup_triage", {"ok": True, "approved_count": 2, "blocking_count": 0},
                       workflow={"input": {"merge": True}}),
            "followup_gate",
        )
        values = [o["value"] for o in self.agents["followup_blocking_gate"]["options"]]
        self.assertEqual(values, ["comment", "resolve_only", "stop"])
        self.assertNotIn("approval_writer", str(self.agents["followup_blocking_gate"]["options"]))

    def test_triage_prompts_stay_short_so_first_question_is_visible(self):
        for name in ("triage", "followup_triage"):
            self.assertLess(len(self.agents[name]["prompt"].splitlines()), 12)


if __name__ == "__main__":
    unittest.main()
