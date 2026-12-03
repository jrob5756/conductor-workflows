import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import decide  # noqa: E402

FAKE_SDK = '''
import os


class _Rpc:
    async def request(self, method, body):
        if "boom" in body["context"].get("text", ""):
            error = RuntimeError("deadline")
            error.data = {"kind": "timeout"}
            raise error
        flags = os.environ.get("COPILOT_CLI_ENABLED_FEATURE_FLAGS", "").split(",")
        question = body["questions"][0]
        return {"model": body["model"], "usage": {"inputTokens": 7},
                "answers": [{"kind": "boolean", "name": question["name"],
                             "probability": 0.9 if "DECISIONS_API" in flags else 0.0}]}


class RuntimeConnection:
    @staticmethod
    def for_spawned_stdio():
        return None


class CopilotClient:
    def __init__(self, **kwargs):
        self._client = _Rpc()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False
'''


class DecideTests(unittest.TestCase):
    def ask(self, requests):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "copilot").mkdir()
            (Path(tmp) / "copilot" / "__init__.py").write_text(FAKE_SDK)
            old = dict(os.environ)
            os.environ["PYTHONPATH"] = tmp
            os.environ["COPILOT_CLI_ENABLED_FEATURE_FLAGS"] = "OTHER"
            try:
                return decide.ask(requests, "m", interpreter=sys.executable)
            finally:
                os.environ.clear()
                os.environ.update(old)

    def test_answers_are_keyed_by_request_and_question_and_failures_are_kept_apart(self):
        question = [decide.boolean("research", "Is it a question?")]
        result = self.ask([{"id": "a", "context": decide.context("hello"), "questions": question},
                           {"id": "b", "context": decide.context("boom"), "questions": question}])
        self.assertTrue(result["ok"])
        self.assertEqual(result["answers"]["a"]["research"]["probability"], 0.9)  # flag reached the runtime
        self.assertEqual(result["failed"], {"b": "timeout"})
        self.assertEqual(result["input_tokens"], 7)

    def test_nothing_answered_is_a_failure_to_fall_back_on(self):
        result = self.ask([{"id": "b", "context": decide.context("boom"), "questions": [decide.boolean("x", "?")]}])
        self.assertFalse(result["ok"])
        self.assertIn("timeout", result["error"])

    def test_without_conductor_there_is_nothing_to_ask_with(self):
        old = os.environ["PATH"]
        os.environ["PATH"] = ""
        try:
            result = decide.ask([{"id": "a", "context": decide.context("x"), "questions": []}])
        finally:
            os.environ["PATH"] = old
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()
