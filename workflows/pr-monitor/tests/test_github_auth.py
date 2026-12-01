import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import github_auth as auth
import poll
from state import empty_state, load_state, save_state


def completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["gh"], returncode, stdout, stderr)


class WrapperTransientTests(unittest.TestCase):
    def run_wrapper(self, user_response):
        def fake_gh(args, env, deadline=None):
            if args[:2] == ["auth", "token"]:
                return completed(stdout="secret-token\n")
            if args == ["api", "user"]:
                if isinstance(user_response, Exception):
                    raise user_response
                return user_response
            raise AssertionError(args)

        with patch.object(auth, "gh", side_effect=fake_gh), patch.object(
            auth.os, "execve",
        ) as execute, contextlib.redirect_stdout(io.StringIO()) as out:
            auth.main(["github.com", "me", "stored", "/scripts/poll.py"])
        return execute, out.getvalue()

    def test_identity_check_timeout_is_handed_to_poll_without_credentials(self):
        execute, out = self.run_wrapper(
            auth.AuthError("GitHub CLI could not complete the authentication check.", transient=True)
        )
        self.assertEqual(out, "")
        executable, args, env = execute.call_args.args
        self.assertEqual(args, [sys.executable, "/scripts/poll.py"])
        self.assertIn("authentication check", env[auth.PREFLIGHT_ERROR_VARIABLE])
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("secret-token", repr(env))

    def test_network_failure_from_gh_is_transient(self):
        execute, _ = self.run_wrapper(completed(1, stderr="error connecting to api.github.com"))
        self.assertIn("error connecting", execute.call_args.args[2][auth.PREFLIGHT_ERROR_VARIABLE])

    def test_rejected_credential_still_opens_authentication_gate(self):
        execute, out = self.run_wrapper(completed(1, stderr="HTTP 401: Bad credentials"))
        execute.assert_not_called()
        result = json.loads(out)
        self.assertTrue(result["auth_error"])
        self.assertFalse(result["transient_error"])


class PollPreflightErrorTests(unittest.TestCase):
    def test_preflight_error_counts_toward_consecutive_error_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            state = empty_state("org/repo")
            state["consecutive_errors"] = 2
            save_state(state_path, state)
            config = json.dumps({"name_with_owner": "org/repo", "state_file": str(state_path)})
            with patch.dict(os.environ, {auth.PREFLIGHT_ERROR_VARIABLE: "timed out"}), patch.object(
                poll, "fetch_open_prs_graphql",
            ) as fetch, patch.object(poll.sys, "stdin", io.StringIO(config)), \
                    contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
                poll.main()
            fetch.assert_not_called()
            result = json.loads(out.getvalue())
            self.assertFalse(result["auth_error"])
            self.assertTrue(result["transient_error"])
            self.assertEqual(result["consecutive_errors"], 3)
            self.assertEqual(load_state(state_path, "org/repo")["consecutive_errors"], 3)


if __name__ == "__main__":
    unittest.main()
