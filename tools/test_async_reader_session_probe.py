"""Provider-free guardrails for the finite host probe CLI."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path
import shlex
import tempfile
import unittest
from unittest.mock import patch

PROBE = Path(__file__).with_name("async_reader_session_probe.py")
spec = importlib.util.spec_from_file_location("async_reader_session_probe", PROBE)
probe = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(probe)


class ProbeCliTests(unittest.TestCase):
    def test_hook_command_preserves_space_and_shell_metacharacters(self):
        root = Path("/tmp/a user's fixture; not-a-command")
        python = Path("/tmp/python environment/bin/python")
        with patch.object(probe, "PYTHON", python):
            argv = shlex.split(probe.hook_command(root, "PostToolUse"))
        self.assertEqual(argv, [str(python), str(PROBE.resolve()), "--hook",
                               str(root), "PostToolUse"])

    def test_help_is_inert(self):
        with patch.object(probe, "fixture_main") as fixture, patch.object(probe, "bundle_main") as bundle:
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as exit:
                probe.main(["--help"])
            self.assertEqual(exit.exception.code, 0)
            fixture.assert_not_called()
            bundle.assert_not_called()

    def test_unknown_and_missing_mode_are_inert(self):
        with patch.object(probe, "fixture_main") as fixture, patch.object(probe, "bundle_main") as bundle:
            for argv in (["--bogus"], []):
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exit:
                    probe.main(argv)
                self.assertEqual(exit.exception.code, 2)
            fixture.assert_not_called()
            bundle.assert_not_called()

    def test_modes_are_explicit(self):
        with tempfile.TemporaryDirectory() as temp:
            receipt = Path(temp) / "fresh.json"
            with patch.object(probe, "fixture_main") as fixture, patch.object(probe, "bundle_main") as bundle:
                probe.main(["--fixture", "--output", str(receipt)])
                fixture.assert_called_once_with(receipt)
                bundle.assert_not_called()
                probe.main(["--bundle-preflight-current", "--output", str(receipt)])
                bundle.assert_called_once_with(preflight=True, current=True, output=receipt)

    def test_existing_actor_receipts_refused_before_spawn(self):
        with tempfile.TemporaryDirectory() as temp:
            receipt = Path(temp) / "existing.json"
            receipt.write_text("retained\n")
            with patch.object(probe.subprocess, "Popen", side_effect=AssertionError("actor spawned")):
                with self.assertRaisesRegex(RuntimeError, "refusing to overwrite"):
                    probe.fixture_main(receipt)
                with self.assertRaisesRegex(RuntimeError, "refusing to overwrite"):
                    probe.bundle_main(output=receipt)
            self.assertEqual(receipt.read_text(), "retained\n")

    def test_reader_snapshot_uses_named_read_only_api(self):
        config = {"state_dir": "/disposable"}
        value = {"emitted": [["node", "fingerprint"]]}
        with patch.object(probe.background_state, "read_reader", return_value=value) as read:
            self.assertIs(probe.reader_snapshot(config, "exact-session"), value)
        read.assert_called_once_with(config, "exact-session", lock_timeout=.5)
        with patch.object(probe.background_state, "read_reader", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "no reader control"):
                probe.reader_snapshot(config, "exact-session")

    def test_cleanup_unknown_or_partial_inventory_is_not_empty(self):
        for inventory in ({"sessions": [], "complete": False},
                          {"sessions": [{"state": "legacy", "session": None}], "complete": True}):
            with self.subTest(inventory=inventory), patch.object(probe.background_state, "inventory", return_value=inventory), \
                    patch.object(probe.host_process, "terminate_verified") as terminate, \
                    patch("reader_worker.end_session") as end, patch.object(probe.time, "sleep"):
                with self.assertRaisesRegex(RuntimeError, "cleanup incomplete"):
                    probe.cleanup_reader_workers({}, timeout=.01)
                terminate.assert_not_called()
                end.assert_not_called()

    def test_cleanup_never_signals_an_unwitnessed_or_reused_pid(self):
        identity = {"pid": 123, "start": "old"}
        for stored, actual in ((None, identity), (identity, {"pid": 123, "start": "new"})):
            row = {"state": "current", "session": "s", "reader": {"worker_pid": 123, "worker_identity": stored, "ended": True}}
            with self.subTest(stored=stored), patch.object(probe.background_state, "inventory", return_value={"sessions": [row], "complete": True}), \
                    patch.object(probe.host_process, "process_alive", return_value=True), \
                    patch.object(probe.host_process, "process_identity", return_value=actual), \
                    patch.object(probe.host_process, "terminate_verified") as terminate, \
                    patch("reader_worker.end_session"), patch.object(probe.time, "sleep"):
                with self.assertRaisesRegex(RuntimeError, "cleanup incomplete"):
                    probe.cleanup_reader_workers({}, timeout=.001)
                terminate.assert_not_called()

    def test_cleanup_signals_only_matching_worker_then_verifies_exit(self):
        identity = {"pid": 123, "start": "old"}
        row = {"state": "current", "session": "s", "reader": {"worker_pid": 123, "worker_identity": identity, "ended": True}}
        with patch.object(probe.background_state, "inventory", return_value={"sessions": [row], "complete": True}), \
                patch.object(probe.host_process, "process_alive", side_effect=[True, False, False]), \
                patch.object(probe.host_process, "process_identity", return_value=identity), \
                patch.object(probe.host_process, "terminate_verified", return_value=True) as terminate, \
                patch("reader_worker.end_session") as end, patch.object(probe.time, "sleep"):
            result = probe.cleanup_reader_workers({})
        end.assert_called_once_with({}, "s")
        terminate.assert_called_once_with(123, identity)
        self.assertTrue(result["complete"])
        self.assertEqual(result["identity_checked_signals"], 1)

    def test_cleanup_catches_worker_committed_while_ending_session(self):
        identity = {"pid": 123, "start": "late"}
        empty = {"state": "current", "session": "s",
                 "reader": {"worker_pid": None, "worker_identity": None, "ended": False}}
        late = {**empty, "reader": {"worker_pid": 123, "worker_identity": identity, "ended": True}}
        ended = {**empty, "reader": {**empty["reader"], "ended": True}}
        inventories = [{"sessions": [row], "complete": True} for row in (empty, late, ended)]
        with patch.object(probe.background_state, "inventory", side_effect=inventories), \
                patch.object(probe.host_process, "process_alive", side_effect=[True, False]), \
                patch.object(probe.host_process, "process_identity", return_value=identity), \
                patch.object(probe.host_process, "terminate_verified", return_value=True) as terminate, \
                patch("reader_worker.end_session") as end, patch.object(probe.time, "sleep"):
            result = probe.cleanup_reader_workers({})
        end.assert_called_once_with({}, "s")
        terminate.assert_called_once_with(123, identity)
        self.assertEqual(result["workers"], 1)

    def test_cleanup_refuses_uncommitted_end_or_worker_after_termination(self):
        empty = {"state": "current", "session": "s", "reader":
                 {"worker_pid": None, "worker_identity": None, "ended": True}}
        for last in ({**empty, "reader": {**empty["reader"], "ended": False}},
                     {**empty, "reader": {"worker_pid": 321, "worker_identity": {"pid": 321}, "ended": True}}):
            inventories = [{"sessions": [row], "complete": True} for row in (empty, empty, last)]
            with self.subTest(last=last), patch.object(probe.background_state, "inventory", side_effect=inventories), \
                    patch.object(probe.host_process, "process_alive", return_value=True), \
                    patch.object(probe.host_process, "terminate_verified") as terminate, \
                    patch("reader_worker.end_session"), patch.object(probe.time, "sleep"):
                with self.assertRaisesRegex(RuntimeError, "cleanup incomplete"):
                    probe.cleanup_reader_workers({}, timeout=.001)
                terminate.assert_not_called()

    def test_current_fake_reader_reports_current_model_and_exact_event_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            program, trace = root / "fake", root / "trace"
            probe.fake_reader(program, trace, current=True)
            requests = [{"id": 1, "method": "initialize"}, {"id": 2, "method": "thread/start"},
                        {"id": 3, "method": "turn/start", "params": {"input": [{"text": 'PAYLOAD:\n{"cards":[{"id":"fake-node"}]}'}]}}]
            completed = subprocess.run([sys.executable, str(program)],
                input="".join(json.dumps(item) + "\n" for item in requests), text=True,
                capture_output=True, check=True, timeout=3)
            rows = [json.loads(line) for line in completed.stdout.splitlines()]
            self.assertEqual(rows[1]["result"]["model"], probe.MODEL)
            for row in rows:
                if "method" in row:
                    self.assertEqual(row["params"]["threadId"], "fake-thread")
                    self.assertEqual(row["params"]["turnId"], "fake-reader-turn")
            self.assertEqual(json.loads(trace.read_text())["selected_id"], "fake-node")


if __name__ == "__main__":
    unittest.main()
