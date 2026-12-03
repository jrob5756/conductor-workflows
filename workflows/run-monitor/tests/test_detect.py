import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from detect import (  # noqa: E402
    detect_cost_outliers,
    detect_finished,
    detect_live,
    detect_step_failure,
    detect_tool_loops,
    fingerprint,
    parse_engine_tracebacks,
    parse_log,
)

ENGINE = "/opt/tools/conductor/lib/site-packages/conductor"


def write_log(folder: Path, events: list[tuple[str, dict]], name: str = "conductor-demo-1.events.jsonl",
              steps: dict[str, str] | None = None) -> Path:
    steps = steps or {"plan": "agent", "build": "script", "stop": "terminate", "gate": "human_gate"}
    lines = [{"type": "workflow_started", "timestamp": 1000.0, "data": {
        "name": "demo", "version": "0.1.47", "run_id": "abcd1234", "yaml_source": "",
        "agents": [{"name": n, "type": t} for n, t in steps.items()], "system": {"pid": 1},
    }}]
    for offset, (kind, data) in enumerate(events, start=1):
        lines.append({"type": kind, "timestamp": 1000.0 + offset, "data": data})
    path = folder / name
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    return path


def tool(step: str, name: str, args: str) -> tuple[str, dict]:
    return "agent_tool_start", {"agent_name": step, "tool_name": name, "arguments": args}


class DetectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_of(self, events, **kwargs):
        return parse_log(write_log(self.dir, events, **kwargs))

    def test_failed_step_is_reported_once_and_designed_failures_are_not(self):
        run = self.run_of([
            ("agent_started", {"agent_name": "build"}),
            ("script_failed", {"agent_name": "build", "error_type": "ScriptError", "message": "boom",
                               "exit_code": 2, "stderr": "line1\nTraceback: bad"}),
            ("workflow_failed", {"error_type": "ScriptError", "message": "boom", "agent_name": "build"}),
        ])
        [occ] = detect_step_failure(run)
        self.assertEqual((occ["kind"], occ["step"], occ["error_type"]), ("step_failed", "build", "ScriptError"))
        self.assertIn("Traceback: bad", occ["details"]["stderr_tail"])

        terminated = self.run_of([
            ("agent_failed", {"agent_name": "stop", "error_type": "WorkflowTerminated", "is_explicit": True}),
            ("workflow_failed", {"error_type": "WorkflowTerminated", "agent_name": "stop"}),
        ])
        self.assertEqual(detect_step_failure(terminated), [])

        stopped = self.run_of([
            ("script_failed", {"agent_name": "build", "error_type": "ExecutionError", "exit_code": -15}),
            ("workflow_failed", {"error_type": "ExecutionError", "stopped_by_user": True}),
        ])
        self.assertEqual(detect_step_failure(stopped), [])

    def test_tool_loop_needs_an_unbroken_streak_and_ignores_fan_out_tools(self):
        streak = [tool("plan", "bash", '{"command": "ls"}')] * 4
        run = self.run_of([("agent_started", {"agent_name": "plan"}), *streak])
        [occ] = detect_tool_loops(run, 4)
        self.assertEqual(occ["details"], {"tool": "bash", "calls": 4})

        interleaved = [e for pair in zip(streak, [tool("plan", "view", '{"path": "a"}')] * 4) for e in pair]
        self.assertEqual(detect_tool_loops(self.run_of([("agent_started", {"agent_name": "plan"}), *interleaved]), 4), [])

        skills = [tool("plan", "skill", '{"skill": "code-review"}')] * 9
        self.assertEqual(detect_tool_loops(self.run_of([("agent_started", {"agent_name": "plan"}), *skills]), 4), [])

    def test_parse_recoveries_share_a_fingerprint_when_only_values_differ(self):
        first = self.run_of([("agent_parse_recovery", {"agent_name": "plan", "reason": "schema",
                              "error": "got dict (received: object with keys ['a', 'b'])"})], name="one.events.jsonl")
        second = self.run_of([("agent_parse_recovery", {"agent_name": "plan", "reason": "schema",
                               "error": "got dict (received: object with keys ['a', 'b', 'c'])"})],
                             name="two.events.jsonl")
        kwargs = dict(baselines={}, engine_dir=ENGINE, loop_threshold=0, cost_factor=0, min_cost=0, min_samples=0)
        first.terminal = second.terminal = "completed"
        [a] = detect_finished(first, **kwargs)
        [b] = detect_finished(second, **kwargs)
        self.assertEqual(fingerprint(a), fingerprint(b))
        self.assertTrue(fingerprint(a).startswith("rmfp"))

    def test_stall_only_when_an_agent_is_silent_and_nothing_is_awaited(self):
        silent = self.run_of([("agent_started", {"agent_name": "plan"})])
        [occ] = detect_live(silent, now=silent.last_ts + 3600, stall_after=1800, loop_threshold=0)
        self.assertEqual((occ["kind"], occ["step"]), ("stalled", "plan"))
        self.assertEqual(detect_live(silent, now=silent.last_ts + 60, stall_after=1800, loop_threshold=0), [])

        at_gate = self.run_of([("agent_started", {"agent_name": "plan"}), ("gate_presented", {"agent_name": "gate"})])
        self.assertEqual(detect_live(at_gate, now=at_gate.last_ts + 3600, stall_after=1800, loop_threshold=0), [])

        in_script = self.run_of([("agent_started", {"agent_name": "build"}), ("script_started", {"agent_name": "build"})])
        self.assertEqual(detect_live(in_script, now=in_script.last_ts + 3600, stall_after=1800, loop_threshold=0), [])

    def test_cost_outlier_against_the_step_median(self):
        run = self.run_of([("agent_completed", {"agent_name": "plan", "cost_usd": 9.0, "model": "m"})])
        baselines = {"demo::plan": [1.0, 1.2, 0.8, 1.1, 0.9]}
        [occ] = detect_cost_outliers(run, baselines, factor=3, min_cost=1, min_samples=5)
        self.assertEqual(occ["details"]["median_usd"], 1.0)
        self.assertEqual(detect_cost_outliers(run, baselines, factor=10, min_cost=1, min_samples=5), [])
        self.assertEqual(detect_cost_outliers(run, {"demo::plan": [1.0]}, factor=3, min_cost=1, min_samples=5), [])

    def test_only_tracebacks_raised_inside_the_engine_count(self):
        text = "\n".join([
            "Traceback (most recent call last):",
            f'  File "{ENGINE}/engine/workflow.py", line 10, in run',
            f'  File "{ENGINE}/providers/copilot.py", line 20, in send',
            "KeyError: 'session'",
            "Traceback (most recent call last):",
            f'  File "{ENGINE}/engine/workflow.py", line 10, in run',
            '  File "<string>", line 1, in <module>',
            "ModuleNotFoundError: No module named 'pydantic'",
        ])
        [tb] = parse_engine_tracebacks(text, ENGINE)
        self.assertEqual(tb["exception"], "KeyError: 'session'")
        self.assertEqual([f["file"] for f in tb["frames"]], ["conductor/engine/workflow.py", "conductor/providers/copilot.py"])


if __name__ == "__main__":
    unittest.main()
