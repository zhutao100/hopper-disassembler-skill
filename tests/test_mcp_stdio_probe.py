import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "hopper-disassembler-analysis/scripts/mcp_stdio_probe.py"
SERVER = ROOT / "tests/fixtures/mcp_session_server.py"


class MCPSessionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.counter = self.work / "starts"

    def invoke(self, *options, server_options=()):
        output = self.work / "transcript.json"
        result = subprocess.run(
            [
                sys.executable,
                str(PROBE),
                sys.executable,
                "--args",
                json.dumps([str(SERVER), str(self.counter), *server_options]),
                "--output",
                str(output),
                "--quiet",
                *options,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertTrue(output.exists(), result.stderr)
        return result.returncode, json.loads(output.read_text())

    def workflow(self, names, **kwargs):
        path = self.work / "calls.json"
        path.write_text(json.dumps([{"name": name, "arguments": {}} for name in names]))
        return self.invoke("--calls-file", str(path), **kwargs)

    @staticmethod
    def calls(result):
        return [
            entry["message"]["params"]["name"]
            for entry in result["records"]
            if entry["direction"] == "in" and entry["message"].get("method") == "tools/call"
        ]

    def test_workflow_uses_one_process_and_graceful_eof(self):
        names = ["list_apps", "get_app_state", "type_text", "get_app_state", "press_key"]
        code, result = self.workflow(names)
        self.assertEqual(code, 0)
        self.assertTrue(result["passed"])
        self.assertEqual(self.calls(result), names)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(self.counter.read_text(), "1")
        self.assertEqual(self.counter.with_suffix(".eof").read_text(), "closed")

    def test_one_session_avoids_a_relaunch_descriptor_failure(self):
        options = {"server_options": ("--fail-relaunch",)}
        code, _ = self.invoke("--call", "list_apps", **options)
        self.assertEqual(code, 0)
        code, failed = self.invoke("--call", "get_app_state", **options)
        self.assertEqual(code, 1)
        self.assertFalse(failed["passed"])
        self.counter.unlink()
        code, result = self.workflow(["list_apps", "get_app_state", "press_key"], **options)
        self.assertEqual(code, 0)
        self.assertEqual(self.counter.read_text(), "1")
        self.assertTrue(result["passed"])

    def test_failed_call_stops_before_any_later_input(self):
        code, result = self.workflow(["get_app_state", "fail", "press_key"])
        self.assertEqual(code, 1)
        self.assertFalse(result["passed"])
        self.assertEqual(self.calls(result), ["get_app_state", "fail"])
        self.assertEqual(self.counter.read_text(), "1")

    def test_unresponsive_eof_uses_bounded_signal_cleanup(self):
        code, result = self.workflow(["get_app_state"], server_options=("--ignore-eof",))
        self.assertEqual(code, 0)
        self.assertTrue(result["passed"])
        self.assertEqual(result["exit_code"], -15)
        self.assertLess(result["elapsed_seconds"], 8)

    def test_legacy_two_call_interface_and_colliding_elicitation_id(self):
        code, result = self.invoke(
            "--call",
            "get_app_state",
            "--then-call",
            "press_key",
            "--accept-elicitation",
            server_options=("--elicit",),
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.calls(result), ["get_app_state", "press_key"])
        self.assertEqual(result["exit_code"], 0)


if __name__ == "__main__":
    unittest.main()
