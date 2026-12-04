import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import conflict_check
import push_resolution
import request_rebase
from worktree_lifecycle import LifecycleError


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True,
    ).stdout.strip()


def bare(repo, *args):
    # safe.bareRepository=explicit refuses `git -C <bare>`; --git-dir always works.
    return subprocess.run(
        ["git", f"--git-dir={repo}", *args], capture_output=True, text=True, check=True,
    ).stdout.strip()


class ConflictRepo(unittest.TestCase):
    """A repository where `topic` and `main` both changed the same line."""

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@example.com")
        git(self.repo, "config", "user.name", "Test")
        self.commit("a.txt", "base\n", "base")
        git(self.repo, "switch", "-q", "-c", "topic")
        self.commit("a.txt", "topic\n", "topic")
        self.head = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "-q", "main")
        self.commit("a.txt", "main\n", "main")
        self.base = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "-q", "-c", "review", self.head)

    def commit(self, name, text, message):
        (self.repo / name).write_text(text)
        git(self.repo, "add", name)
        git(self.repo, "commit", "-q", "-m", message)

    def merge(self, resolved_text):
        git(self.repo, "switch", "-q", "--detach", self.head)
        subprocess.run(["git", "-C", str(self.repo), "merge", "-q", "--no-edit", self.base],
                       capture_output=True, check=False)
        (self.repo / "a.txt").write_text(resolved_text)
        git(self.repo, "add", "a.txt")
        git(self.repo, "commit", "-q", "--no-edit")
        return git(self.repo, "rev-parse", "HEAD")


class ConflictCheckTests(ConflictRepo):
    def pr(self, **changes):
        return {
            "state": "open", "mergeable": False, "mergeable_state": "dirty",
            "maintainer_can_modify": True,
            "head": {"sha": self.head, "ref": "topic", "repo": {"full_name": "fork/repo"}},
            "base": {"ref": "main", "repo": {"full_name": "owner/repo"}},
            **changes,
        }

    def check(self, pr, head=None):
        with patch.object(conflict_check, "query", return_value=pr):
            return conflict_check.check("owner/repo", "1", head or self.head, self.base, str(self.repo))

    def test_conflict_names_files_and_previews_the_author_request(self):
        result = self.check(self.pr())
        self.assertTrue(result["conflicting"])
        self.assertEqual(result["files"], ["a.txt"])
        self.assertTrue(result["cross_repo"])
        self.assertTrue(result["can_push"])
        self.assertIn("`a.txt`", result["rebase_request"])
        self.assertIn("`main`", result["rebase_request"])

    def test_fork_without_maintainer_edits_cannot_be_pushed(self):
        result = self.check(self.pr(maintainer_can_modify=False))
        self.assertTrue(result["conflicting"])
        self.assertFalse(result["can_push"])

    def test_clean_merge_is_not_conflicting(self):
        clean = git(self.repo, "rev-parse", self.base)
        result = self.check(self.pr(mergeable=True, mergeable_state="clean",
                                    head={"sha": clean, "ref": "topic", "repo": {"full_name": "owner/repo"}}),
                            head=clean)
        self.assertFalse(result["conflicting"])
        self.assertEqual(result["rebase_request"], "")

    def test_failed_lookup_falls_back_to_git(self):
        with patch.object(conflict_check, "query", side_effect=conflict_check.QueryError("HTTP 502")):
            result = conflict_check.check("owner/repo", "1", self.head, self.base, str(self.repo))
        self.assertTrue(result["conflicting"])
        self.assertIn("HTTP 502", result["error"])
        self.assertFalse(result["can_push"])


class PushResolutionTests(ConflictRepo):
    def test_verify_accepts_a_merge_containing_both_sides(self):
        resolution = self.merge("topic\nmain\n")
        self.assertEqual(push_resolution.verify(str(self.repo), self.head, self.base), resolution)

    def test_verify_rejects_leftover_conflict_markers(self):
        self.merge("<<<<<<< HEAD\ntopic\n=======\nmain\n>>>>>>> main\n")
        with self.assertRaisesRegex(LifecycleError, "Conflict markers"):
            push_resolution.verify(str(self.repo), self.head, self.base)

    def test_verify_rejects_a_commit_without_the_base(self):
        git(self.repo, "switch", "-q", "--detach", self.head)
        self.commit("a.txt", "topic\nmain\n", "not a merge")
        with self.assertRaisesRegex(LifecycleError, "base"):
            push_resolution.verify(str(self.repo), self.head, self.base)

    def run_main(self, resolved):
        remote = self.root / "fork.git"
        git(self.root, "init", "-q", "--bare", str(remote))
        git(self.repo, "push", "-q", str(remote), f"{self.head}:refs/heads/topic")
        with patch.object(push_resolution, "pinned_remote", return_value=(str(remote), [])), \
             patch.object(push_resolution, "wait_for_head", return_value=True), \
             patch.object(push_resolution, "cleanup_owned", return_value={"ok": True}) as cleanup:
            result = push_resolution.main([
                str(self.root), str(self.repo), "review", "owner/repo", "1", self.head, self.base,
                "fork/repo", "topic", resolved,
            ])
        return result, remote, cleanup

    def test_push_publishes_resolution_and_restores_checkout(self):
        resolution = self.merge("topic\nmain\n")
        (self.repo / "build.log").write_text("left behind by checks")
        result, remote, cleanup = self.run_main("true")
        self.assertTrue(result["pushed"], result)
        self.assertEqual(result["new_head_sha"], resolution)
        self.assertEqual(bare(remote, "rev-parse", "refs/heads/topic"), resolution)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.head)
        self.assertEqual(git(self.repo, "symbolic-ref", "HEAD"), "refs/heads/review")
        self.assertEqual(git(self.repo, "status", "--porcelain", "--ignored"), "")
        cleanup.assert_called_once()

    def test_unresolved_attempt_pushes_nothing_and_keeps_checkout(self):
        git(self.repo, "switch", "-q", "--detach", self.head)
        subprocess.run(["git", "-C", str(self.repo), "merge", "-q", self.base], capture_output=True, check=False)
        result, remote, cleanup = self.run_main("false")
        self.assertFalse(result["pushed"])
        self.assertIn("did not resolve", result["error"])
        self.assertEqual(bare(remote, "rev-parse", "refs/heads/topic"), self.head)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.head)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        cleanup.assert_not_called()


class RequestRebaseTests(unittest.TestCase):
    SHA = "a" * 40

    def test_moved_head_posts_nothing(self):
        pr = {"state": "open", "head": {"sha": "b" * 40}}
        with patch.object(request_rebase, "query", return_value=pr), \
             patch.object(request_rebase, "retrying_command") as post:
            result = request_rebase.main(["owner/repo", "1", self.SHA], json.dumps({"body": "Please rebase."}))
        self.assertFalse(result["ok"])
        self.assertIn("head moved", result["error"])
        post.assert_not_called()

    def test_posts_the_previewed_body_verbatim(self):
        pr = {"state": "open", "head": {"sha": self.SHA}}
        done = subprocess.CompletedProcess([], 0, stdout='{"html_url": "https://x/1#c"}', stderr="")
        with patch.object(request_rebase, "query", return_value=pr), \
             patch.object(request_rebase, "retrying_command", return_value=done) as post:
            result = request_rebase.main(["owner/repo", "1", self.SHA], json.dumps({"body": "Please rebase."}))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["comment_url"], "https://x/1#c")
        self.assertIn("body=Please rebase.", post.call_args.args[0])
        self.assertTrue(post.call_args.kwargs["mutation"])


if __name__ == "__main__":
    unittest.main()
