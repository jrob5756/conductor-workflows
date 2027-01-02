import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from jinja2 import Environment, StrictUndefined
import yaml

HERE = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((HERE / "workflow.yaml").read_text())
AGENTS = {agent["name"]: agent for agent in WORKFLOW["agents"]}

spec = importlib.util.spec_from_file_location("release", HERE / "scripts" / "release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


def render(template, **context):
    return Environment(undefined=StrictUndefined).from_string(template).render(**context)


def route(step, output, dry_run=False, **state):
    context = {"workflow": {"input": {"dry_run": dry_run}}, **state}
    for candidate in AGENTS[step]["routes"]:
        when = candidate.get("when")
        if when is None or render(when, output=output, **context).strip() == "True":
            return candidate["to"]
    raise AssertionError(f"no route matched for {output}")


class VersionTests(unittest.TestCase):
    def test_the_default_is_the_next_patch(self):
        self.assertEqual(release.choose_version("0.1.50", ""), "0.1.51")
        self.assertEqual(release.choose_version("0.1.9", " "), "0.1.10")

    def test_a_requested_version_must_be_greater_and_plain(self):
        self.assertEqual(release.choose_version("0.1.50", "v0.2.0"), "0.2.0")
        for bad in ("0.1.50", "0.1.49", "0.2.0rc1", "0.2"):
            with self.subTest(bad=bad), self.assertRaises(release.ReleaseError):
                release.choose_version("0.1.50", bad)

    def test_tags_compare_numerically(self):
        self.assertEqual(release.highest_tag(["v0.1.9", "v0.1.10", "v0.1.2", "nightly"]), "v0.1.10")

    def test_the_latest_published_release_skips_drafts(self):
        releases = [
            {"tagName": "v0.1.50", "isDraft": False, "publishedAt": "2026-12-05T00:00:00Z"},
            {"tagName": "v0.1.51", "isDraft": True, "publishedAt": ""},
            {"tagName": "v0.1.49", "isDraft": False, "publishedAt": "2026-12-01T00:00:00Z"},
        ]
        self.assertEqual(release.latest_published(releases), "v0.1.50")


class PyprojectTests(unittest.TestCase):
    TEXT = '[build-system]\nrequires = ["hatchling"]\n\n[project]\nname = "conductor-cli"\nversion = "0.1.50"\n\n[tool.x]\nversion = "0.1.50"\n'

    def test_only_the_project_version_changes(self):
        updated = release.set_project_version(self.TEXT, "0.1.50", "0.1.51")
        self.assertEqual(release.project_version(updated), "0.1.51")
        self.assertIn('[tool.x]\nversion = "0.1.50"', updated)

    def test_a_mismatched_version_is_refused(self):
        with self.assertRaises(release.ReleaseError):
            release.set_project_version(self.TEXT, "0.1.49", "0.1.51")


class LockDiffTests(unittest.TestCase):
    def test_only_the_project_version_line_may_change(self):
        ok = 'diff --git a/uv.lock b/uv.lock\n--- a/uv.lock\n+++ b/uv.lock\n@@ -9 +9 @@\n-version = "0.1.50"\n+version = "0.1.51"\n'
        self.assertTrue(release.lock_diff_ok(ok, "0.1.50", "0.1.51"))
        relocked = ok + '@@ -16 +16 @@\n-source = { registry = "https://pypi.org/simple" }\n+source = { registry = "https://internal/simple" }\n'
        self.assertFalse(release.lock_diff_ok(relocked, "0.1.50", "0.1.51"))
        self.assertFalse(release.lock_diff_ok("", "0.1.50", "0.1.51"))


class LockVersionTests(unittest.TestCase):
    LOCK = ('version = 1\nrevision = 3\n\n[[package]]\nname = "colorama"\nversion = "0.1.50"\n\n'
            '[[package]]\nname = "conductor-cli"\nversion = "0.1.50"\nsource = { editable = "." }\n')

    def test_only_conductor_cli_is_bumped(self):
        updated = release.set_lock_version(self.LOCK, "0.1.50", "0.1.51")
        self.assertIn('name = "conductor-cli"\nversion = "0.1.51"', updated)
        self.assertIn('name = "colorama"\nversion = "0.1.50"', updated)

    def test_a_mismatched_version_is_refused(self):
        with self.assertRaises(release.ReleaseError):
            release.set_lock_version(self.LOCK, "0.1.49", "0.1.51")


class ChangelogTests(unittest.TestCase):
    TEXT = "# Changelog\n\n## [Unreleased]\n\n<!-- towncrier release notes start -->\n\n## [0.1.51] - 2026-12-08\n\n### Fixed\n\n- A fix (#694)\n\n## [0.1.50] - 2026-12-05\n\n### Added\n\n- Old\n"

    def test_the_new_section_is_extracted_without_its_heading(self):
        self.assertEqual(release.changelog_section(self.TEXT, "0.1.51"), "### Fixed\n\n- A fix (#694)")
        self.assertEqual(release.section_count(self.TEXT, "0.1.51"), 1)
        self.assertEqual(release.changelog_section(self.TEXT, "0.1.52"), "")

    def test_fragments_exclude_the_readme(self):
        self.assertEqual(release.fragment_names(["changelog.d/README.md", "changelog.d/694.fixed.md",
                                                 "changelog.d/+slug.added.md", "changelog.d/.gitkeep"]),
                         ["+slug.added.md", "694.fixed.md"])

    def test_only_release_files_may_change(self):
        paths = ["CHANGELOG.md", "pyproject.toml", "uv.lock", "changelog.d/+slug.fixed.md", "src/x.py"]
        self.assertEqual(release.outside_release(paths), ["src/x.py"])

    def test_commits_carry_their_pr_number(self):
        commits = release.parse_commits("abc\ta\t2026-12-06\tfix(x): y (#700)\ndef\td\t2026-12-06\tchore: z\n")
        self.assertEqual([c["pr"] for c in commits], [700, 0])


class OriginTests(unittest.TestCase):
    def test_only_microsoft_conductor_is_accepted(self):
        for url in ("git@github.com:microsoft/conductor.git", "https://github.com/microsoft/conductor"):
            self.assertTrue(release.ORIGIN.search(url), url)
        for url in ("git@github.com:jrob5756/conductor.git", "https://github.com/microsoft/conductor-fork"):
            self.assertFalse(release.ORIGIN.search(url), url)


class VerifyTests(unittest.TestCase):
    RUNS = (0, '[{"databaseId": 7, "url": "run-url"}]', "")
    TIMEOUT = (1, "", "failed to get run: net/http: TLS handshake timeout")
    FAILED = (0, '{"status":"completed","conclusion":"failure","attempt":1}', "")
    TEST_FAILURE = (0, json.dumps({"attempt": 1, "jobs": [
        {"name": "Lint", "conclusion": "success"},
        {"name": "Test (Python 3.12)", "conclusion": "failure"},
        {"name": "Create Release", "conclusion": "skipped"},
    ]}), "")

    def test_job_view_reconnects_after_tls_timeout_and_reruns_failed_tests_once(self):
        assets = [{"name": name} for name in (*release.EXPECTED_ASSETS, "pkg.whl", "pkg.tar.gz")]
        replies = [self.RUNS, self.FAILED, self.TIMEOUT, self.TEST_FAILURE, (0, "", ""),
                   self.FAILED,  # GitHub still reports the original attempt briefly.
                   (0, '{"status":"completed","conclusion":"success","attempt":2}', ""),
                   (0, json.dumps({"assets": assets}), "")]
        with mock.patch.object(release, "run", side_effect=replies) as run, \
                mock.patch.object(release, "pin_identity") as pin, \
                mock.patch.object(release.time, "sleep"), \
                mock.patch.object(release, "cleanup", return_value=[]) as cleanup:
            result = release.verify({"tag": "v0.1.51"})
        pin.assert_called_once()
        self.assertEqual(run.call_args_list[2].args[0],
                         ["gh", "run", "view", "7", "-R", release.NAME_WITH_OWNER, "--json", "attempt,jobs"])
        self.assertEqual(run.call_args_list[2], run.call_args_list[3])
        self.assertEqual(run.call_args_list[4].args[0],
                         ["gh", "run", "rerun", "7", "-R", release.NAME_WITH_OWNER, "--failed"])
        self.assertEqual(result["run_url"], "run-url")
        self.assertEqual(result["assets"], sorted(a["name"] for a in assets))
        cleanup.assert_called_once()

    def test_persistent_tag_test_failure_still_fails_forward(self):
        replies = [self.RUNS, self.FAILED, self.TEST_FAILURE, (0, "", ""),
                   (0, '{"status":"completed","conclusion":"failure","attempt":2}', "")]
        with mock.patch.object(release, "run", side_effect=replies) as run, \
                mock.patch.object(release, "pin_identity"), mock.patch.object(release.time, "sleep"), \
                mock.patch.object(release, "cleanup") as cleanup:
            result = release.main(["verify", '{"tag":"v0.1.51"}'])
        self.assertEqual(route("verify", result), "failed")
        self.assertIn("fix forward", result["error"])
        self.assertEqual(run.call_count, len(replies))
        cleanup.assert_not_called()

    def test_never_retries_publication_or_unknown_failures(self):
        for jobs in ([], [{"name": "Create Release", "conclusion": "failure"}],
                     [{"name": "Lint", "conclusion": "failure"},
                      {"name": "Create Release", "conclusion": "skipped"}]):
            replies = [self.RUNS, self.FAILED, (0, json.dumps({"attempt": 1, "jobs": jobs}), "")]
            with self.subTest(jobs=jobs), mock.patch.object(release, "run", side_effect=replies), \
                    mock.patch.object(release, "pin_identity") as pin:
                result = release.main(["verify", '{"tag":"v0.1.51"}'])
                self.assertIn("fix forward", result["error"])
                pin.assert_not_called()

    def test_run_view_reconnects_after_tls_timeout(self):
        assets = [{"name": name} for name in (*release.EXPECTED_ASSETS, "pkg.whl", "pkg.tar.gz")]
        replies = [self.RUNS, self.TIMEOUT, (0, '{"status":"completed","conclusion":"success"}', ""),
                   (0, json.dumps({"assets": assets}), "")]
        with mock.patch.object(release, "run", side_effect=replies) as run, \
                mock.patch.object(release, "cleanup", return_value=[]) as cleanup:
            result = release.verify({"tag": "v0.1.51"})
        self.assertEqual(result["run_url"], "run-url")
        self.assertEqual(run.call_args_list[1].args[0][:4], ["gh", "run", "view", "7"])
        self.assertEqual(run.call_args_list[1], run.call_args_list[2])
        cleanup.assert_called_once()

    def test_run_view_fails_after_repeated_timeout_or_permanent_error(self):
        for prefix in ([self.RUNS], [self.RUNS, self.FAILED]):
            for failures in ([self.TIMEOUT, self.TIMEOUT], [(1, "", "HTTP 403")]):
                with self.subTest(prefix=prefix, failures=failures), \
                        mock.patch.object(release, "run", side_effect=prefix + failures) as run, \
                        mock.patch.object(release, "cleanup") as cleanup:
                    result = release.main(["verify", '{"tag":"v0.1.51"}'])
                    self.assertEqual(route("verify", result), "failed")
                    self.assertIn(failures[-1][2], result["error"])
                    self.assertEqual(run.call_count, len(prefix) + len(failures))
                    cleanup.assert_not_called()


class RoutingTests(unittest.TestCase):
    def test_nothing_pending_ends_successfully(self):
        self.assertEqual(route("release_state", {"ok": True, "nothing_to_release": True}), "nothing_to_release")
        self.assertEqual(AGENTS["nothing_to_release"]["status"], "success")
        self.assertEqual(route("release_state", {"ok": False}), "failed")
        self.assertEqual(route("release_state", {"ok": True, "nothing_to_release": False}), "prepare")

    def test_a_dry_run_never_reaches_a_push(self):
        self.assertEqual(route("build", {"ok": True}, dry_run=True), "discard")
        self.assertEqual([r["to"] for r in AGENTS["discard"]["routes"]], ["$end"])
        self.assertEqual(route("build", {"ok": True}), "open_pr")
        self.assertEqual(route("build", {"ok": False}, dry_run=True), "failed")

    def test_only_the_auditor_is_skipped_on_a_cache_hit(self):
        self.assertEqual(route("prepare", {"ok": True}), "audit_input")
        self.assertEqual(route("audit_input", {"ok": False}), "failed")
        self.assertEqual(route("audit_input", {"ok": True, "cache_hit": False}), "auditor")
        self.assertEqual(route("auditor", {}), "apply_audit")
        self.assertEqual(route("audit_input", {"ok": True, "cache_hit": True}), "apply_audit")
        self.assertEqual(route("apply_audit", {"ok": False}), "failed")
        self.assertEqual(route("apply_audit", {"ok": True}), "build")
        context = {"release_state": {"output": {}}, "workflow": {"input": {"dry_run": False}},
                   "audit_input": {"output": {"cached": {"notes": ["cached"]}, "cache_hit": True,
                                              "key": "k", "evidence": {}}}}
        self.assertEqual(json.loads(render(AGENTS["apply_audit"]["stdin"], **context))["proposal"],
                         {"notes": ["cached"]})
        self.assertEqual(render(AGENTS["open_pr"]["args"][-1], apply_audit={"output": {"audit": "all"}}),
                         '{"audit": "all"}')

    def test_only_the_ci_verified_head_is_merged(self):
        pr = {"open_pr": {"output": {"head_sha": "a" * 40}}}
        self.assertEqual(route("ci_wait", {"passed": True, "head_sha": "a" * 40}, **pr), "merge_tag")
        self.assertEqual(route("ci_wait", {"passed": True, "head_sha": "b" * 40}, **pr), "failed")
        self.assertEqual(route("ci_wait", {"passed": False, "head_sha": "a" * 40}, **pr), "failed")
        self.assertIn("--match-head-commit", (HERE / "scripts" / "release.py").read_text())

    def test_there_are_no_human_gates(self):
        self.assertFalse([a["name"] for a in WORKFLOW["agents"] if a.get("type") in ("human_gate", "questions")])

    def test_only_the_auditor_is_an_agent_and_it_works_in_the_worktree(self):
        agents = [a["name"] for a in WORKFLOW["agents"] if a.get("type") is None]
        self.assertEqual(agents, ["auditor"])
        self.assertEqual(AGENTS["auditor"]["working_dir"], "{{ release_state.output.worktree_path }}")
        self.assertEqual(set(AGENTS["auditor"]["tools"]), {"view", "grep", "glob"})


class PrepareTests(unittest.TestCase):
    """A retried pass must recover from the worktree and branch a failed pass left."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = str(Path(tmp.name, "conductor").resolve())
        self.git("init", "-q", "-b", "main", self.root, cwd=tmp.name)
        Path(self.root, "README.md").write_text("x\n")
        self.git("add", "README.md")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "init")
        self.state = {"repo_root": self.root, "base_sha": self.git("rev-parse", "HEAD"),
                      "branch": "chore/release-0.1.2",
                      "worktree_path": str(Path(tmp.name, "conductor.worktrees", "release-0.1.2"))}

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.root, check=True,
                              capture_output=True, text=True).stdout.strip()

    def test_a_retry_replaces_the_unpushed_worktree_and_branch(self):
        release.prepare(self.state)
        Path(self.state["worktree_path"], "changelog.d").mkdir()
        Path(self.state["worktree_path"], "changelog.d", "1.fixed.md").write_text("half-done audit\n")
        result = release.prepare(self.state)
        self.assertEqual(len(result["cleanup"]), 2, result)
        self.assertFalse(Path(self.state["worktree_path"], "changelog.d").exists())
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.state["worktree_path"]), self.state["base_sha"])

    def test_a_path_that_is_not_a_worktree_is_never_deleted(self):
        Path(self.state["worktree_path"]).mkdir(parents=True)
        Path(self.state["worktree_path"], "keep.txt").write_text("mine\n")
        with self.assertRaises(release.ReleaseError):
            release.prepare(self.state)
        self.assertTrue(Path(self.state["worktree_path"], "keep.txt").exists())


class BuildTests(unittest.TestCase):
    """`uv lock --offline` cannot re-resolve when the uv cache lacks a locked package."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.wt = tmp.name
        files = {
            "pyproject.toml": '[project]\nname = "conductor-cli"\nversion = "0.1.50"\n',
            "uv.lock": LockVersionTests.LOCK,
            "CHANGELOG.md": f"# Changelog\n\n{release.MARKER}\n",
            "changelog.d/1.fixed.md": "Fixed a thing.\n",
        }
        for name, text in files.items():
            Path(self.wt, name).parent.mkdir(exist_ok=True)
            Path(self.wt, name).write_text(text)
        for args in (["init", "-q"], ["add", "-A"],
                     ["-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "init"]):
            subprocess.run(["git", *args], cwd=self.wt, check=True, capture_output=True)
        real_must = release.must

        def fake_must(args, cwd=None, **kwargs):
            if args[0] == "make":
                Path(self.wt, "changelog.d", "1.fixed.md").unlink()
                Path(self.wt, "CHANGELOG.md").write_text(
                    f"# Changelog\n\n{release.MARKER}\n\n## [0.1.51] - 2026-01-01\n\n- Fixed a thing.\n")
                return ""
            if args[0] == "uv":
                project = release.project_version(Path(self.wt, "pyproject.toml").read_text())
                if f'name = "conductor-cli"\nversion = "{project}"' not in Path(self.wt, "uv.lock").read_text():
                    raise release.ReleaseError("`uv lock --offline` failed: oras was not found in the cache")
                return ""
            return real_must(args, cwd=cwd, **kwargs)

        release.must = fake_must
        self.addCleanup(setattr, release, "must", real_must)

    def test_the_lock_is_bumped_without_resolving_from_the_cache(self):
        result = release.build({"worktree_path": self.wt, "current_version": "0.1.50", "version": "0.1.51"})
        self.assertEqual(result["files"], ["CHANGELOG.md", "changelog.d/1.fixed.md", "pyproject.toml", "uv.lock"])
        self.assertIn('name = "conductor-cli"\nversion = "0.1.51"', Path(self.wt, "uv.lock").read_text())


class PinnedIdentityTests(unittest.TestCase):
    """Pushes must not depend on which gh account is globally active.

    With another stored account active, `gh auth git-credential` refuses the
    account named in origin's URL and git falls back to a password prompt,
    which fails without a terminal.
    """

    STATE = {"worktree_path": "", "version": "0.1.51", "tag": "v0.1.51", "branch": "chore/release-0.1.51",
             "last_tag": "v0.1.50", "commits": [], "base_sha": "0" * 40, "repo_root": ""}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        Path(tmp.name, "CHANGELOG.md").write_text("## [0.1.51] - 2026-01-01\n\n- Fixed a thing.\n")
        self.state = {**self.STATE, "worktree_path": tmp.name}
        self.calls = []
        env = mock.patch.dict(os.environ, {"GH_TOKEN": ""})
        env.start()
        self.addCleanup(env.stop)

    def fake_must(self, args, cwd=None, **kwargs):
        self.calls.append((args, os.environ.get("GH_TOKEN")))
        if args[:3] == ["gh", "pr", "create"]:
            return "https://github.com/microsoft/conductor/pull/7"
        if args[:3] == ["gh", "pr", "view"]:
            return json.dumps({"number": 7, "url": "https://github.com/microsoft/conductor/pull/7",
                               "headRefOid": "a" * 40})
        return ""

    def open_pr(self, select):
        account_env = {"GH_TOKEN": "test-token", "GH_HOST": "github.com", "GIT_TERMINAL_PROMPT": "0"}
        with mock.patch.object(release, "must", self.fake_must), \
                mock.patch.object(release.github_auth, "select_account", select), \
                mock.patch.object(release.github_auth, "account_environment", return_value=account_env):
            return release.open_pr(self.state, {"audit": "", "notes": []})

    def test_the_branch_is_pushed_with_the_writable_accounts_credential(self):
        select = mock.Mock(return_value=({"gh_user": "release-bot", "auth_source": "stored"}, {}))
        self.assertEqual(self.open_pr(select)["pr_number"], 7)
        select.assert_called_once_with("github.com", "microsoft/conductor")
        push = next((args, token) for args, token in self.calls if "push" in args)
        self.assertEqual(push[1], "test-token")
        self.assertEqual(push[0][:5], ["git", "-c", "credential.helper=",
                                       "-c", "credential.helper=!gh auth git-credential"])

    def test_no_writable_account_fails_before_anything_is_committed(self):
        select = mock.Mock(side_effect=release.github_auth.AuthError("No usable GitHub identity."))
        with self.assertRaisesRegex(release.ReleaseError, "No usable GitHub identity"):
            self.open_pr(select)
        self.assertEqual(self.calls, [])


class MergeBaseTests(unittest.TestCase):
    """A squash-merge onto a main that moved during CI releases an untested tree."""

    BASE, MOVED, HEAD, MERGE = "1" * 40, "2" * 40, "3" * 40, "4" * 40
    STATE = {"repo_root": "", "tag": "v0.1.51", "version": "0.1.51", "branch": "chore/release-0.1.51",
             "base_sha": BASE}

    def setUp(self):
        self.calls = []
        self.main = self.BASE
        for name, fake in (("run", self.fake_run), ("must", self.fake_must),
                           ("pin_identity", lambda: "release-bot")):
            patcher = mock.patch.object(release, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_run(self, args, cwd=None, **kwargs):
        self.calls.append(args)
        return 0, "", ""

    def fake_must(self, args, cwd=None, **kwargs):
        self.calls.append(args)
        if args[:2] == ["git", "ls-remote"] and "refs/heads/main" in args:
            return f"{self.main}\trefs/heads/main"
        if args[:3] == ["gh", "pr", "view"]:
            return json.dumps({"state": "MERGED", "mergeCommit": {"oid": self.MERGE}})
        if args[:2] == ["git", "rev-parse"]:
            return self.BASE
        if args[:2] == ["git", "show"] and args[2].endswith(":pyproject.toml"):
            return '[project]\nversion = "0.1.51"\n'
        if args[:2] == ["git", "show"]:
            return "## [0.1.51] - 2026-01-01\n"
        return ""

    def test_a_moved_main_closes_the_pr_instead_of_merging(self):
        self.main = self.MOVED
        with self.assertRaisesRegex(release.ReleaseError, "moved from 11111111 to 22222222.*next pass re-cuts"):
            release.merge_tag(self.STATE, "7", self.HEAD)
        self.assertFalse([c for c in self.calls if c[:3] == ["gh", "pr", "merge"]])
        self.assertFalse([c for c in self.calls if c[:2] == ["git", "tag"] or "refs/tags/v0.1.51" in c])
        self.assertTrue([c for c in self.calls if c[:3] == ["gh", "pr", "close"]])
        self.assertTrue([c for c in self.calls if "--delete" in c and "chore/release-0.1.51" in c])

    def test_an_unmoved_main_is_merged_and_tagged(self):
        self.assertEqual(release.merge_tag(self.STATE, "7", self.HEAD), {"merge_sha": self.MERGE})
        self.assertTrue([c for c in self.calls if c[:3] == ["gh", "pr", "merge"] and self.HEAD in c])
        self.assertIn(["git", "tag", "v0.1.51", self.MERGE], self.calls)


class FixForwardBaseTagTests(unittest.TestCase):
    """When a tagged release's workflow failed to publish, fix forward to the next patch."""

    def test_matching_tag_passes_through(self):
        self.assertEqual(release.resolve_base_tag("v0.1.54", "v0.1.54", []), ("v0.1.54", ""))

    def test_failed_release_workflow_fixes_forward_from_top_tag(self):
        runs = [{"status": "completed", "conclusion": "failure",
                 "url": "https://github.com/microsoft/conductor/actions/runs/1"}]
        base, note = release.resolve_base_tag("v0.1.54", "v0.1.55", runs)
        self.assertEqual(base, "v0.1.55")
        self.assertIn("v0.1.55", note)
        self.assertIn("fixing forward", note)

    def test_in_progress_or_missing_or_successful_run_still_blocks(self):
        with self.assertRaisesRegex(release.ReleaseError, "still in_progress"):
            release.resolve_base_tag("v0.1.54", "v0.1.55", [{"status": "in_progress", "conclusion": None, "url": ""}])
        with self.assertRaisesRegex(release.ReleaseError, "half-published"):
            release.resolve_base_tag("v0.1.54", "v0.1.55", [])
        with self.assertRaisesRegex(release.ReleaseError, "half-published"):
            release.resolve_base_tag("v0.1.54", "v0.1.55", [{"status": "completed", "conclusion": "success", "url": ""}])


if __name__ == "__main__":
    unittest.main()
