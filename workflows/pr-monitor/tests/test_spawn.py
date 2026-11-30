from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from spawn import build_command, parse_launch_output, spawn_reviews
from state import load_state, save_state


class SpawnTests(unittest.TestCase):
    def test_parse_launch_output_extracts_url_port_and_run_id(self):
        sample = (
            "Dashboard: http://127.0.0.1:54321/?token=abc\n"
            "Child stderr log: /tmp/conductor/conductor-workflow-20261130-080000-a1b2c3d4.bg.stderr.log\n"
            "Workflow running in background.\n"
        )
        parsed = parse_launch_output(sample)
        self.assertEqual(parsed["dashboard_url"], "http://127.0.0.1:54321/?token=abc")
        self.assertEqual(parsed["port"], 54321)
        self.assertEqual(parsed["run_id"], "a1b2c3d4")

    def test_build_command_passes_inputs(self):
        cmd = build_command(
            pr_review_workflow="/path/to/pr-review/workflow.yaml",
            pr_number=42,
            merge=False,
            ignored_checks=["license/cla", "other/check"],
        )
        self.assertEqual(
            cmd,
            [
                "conductor",
                "run",
                "/path/to/pr-review/workflow.yaml",
                "--web-bg",
                "--input",
                "pr=42",
                "--input",
                "merge=false",
                "--input",
                'ignored_checks=["license/cla", "other/check"]',
            ],
        )

    def test_spawn_updates_state_and_skips_active_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            calls: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=(
                        "Dashboard: http://127.0.0.1:51234\n"
                        "Child stderr log: /tmp/conductor-workflow-20261130-deadbeef.bg.stderr.log\n"
                    ),
                    stderr="",
                )

            cfg = {
                "repo_root": tmp,
                "name_with_owner": "org/repo",
                "pr_review_workflow": "/wf/pr-review/workflow.yaml",
                "state_file": str(state_file),
                "merge": True,
                "ignored_checks": ["license/cla"],
                "dry_run": False,
                "max_polls": 1,
                "session_polls": 1,
                "ready_prs": [
                    {
                        "number": 77,
                        "title": "Add widget",
                        "url": "https://github.com/org/repo/pull/77",
                        "head_sha": "abc123",
                        "activity_at": "2026-11-30T11:00:00Z",
                        "reason": "updated_after_review",
                        "triggers": ["new_commits"],
                    }
                ],
            }

            res = spawn_reviews(
                cfg,
                runner=fake_run,
                status_lookup=lambda run_id, port: {"run_id": run_id, "pid": 4242, "port": port},
                now_fn=lambda: "2026-11-30T12:00:00Z",
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["should_stop"])
            self.assertEqual(res["spawned_total"], 1)
            self.assertEqual(len(calls), 1)

            saved = load_state(state_file, "org/repo")
            entry = saved["prs"]["77"]
            self.assertEqual(entry["active_run"]["run_id"], "deadbeef")
            self.assertEqual(entry["active_run"]["pid"], 4242)
            self.assertEqual(entry["last_spawned_sha"], "abc123")

            # Re-invoking while active_run is set must skip without launching again
            res2 = spawn_reviews(
                cfg,
                runner=fake_run,
                status_lookup=lambda run_id, port: {},
                now_fn=lambda: "2026-11-30T12:05:00Z",
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(res2["skipped"]), 1)

    def test_dry_run_does_not_launch_or_mutate_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            save_state(state_file, load_state(state_file, "org/repo"))
            called = False

            def should_not_run(*args, **kwargs):
                nonlocal called
                called = True
                raise AssertionError("runner should not be called during dry_run")

            res = spawn_reviews(
                {
                    "repo_root": tmp,
                    "name_with_owner": "org/repo",
                    "pr_review_workflow": "pr-review",
                    "state_file": str(state_file),
                    "dry_run": True,
                    "ready_prs": [{"number": 9, "head_sha": "aaa", "reason": "new_pr"}],
                },
                runner=should_not_run,
            )
            self.assertFalse(called)
            self.assertEqual(len(res["spawned"]), 1)
            self.assertTrue(res["spawned"][0]["dry_run"])
            self.assertEqual(load_state(state_file, "org/repo")["spawned_total"], 0)


if __name__ == "__main__":
    unittest.main()
