"""Portable prior-state and actual old-writer probes, without live host access."""
from __future__ import annotations

import hashlib
from contextlib import closing
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

FIXTURES = Path(__file__).parent / "fixtures" / "background-state-be3fd124"
SPEC = importlib.util.spec_from_file_location("background_fixture_probe", FIXTURES / "probe.py")
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)


def cases():
    return sorted((FIXTURES / "cases").glob("*/*"))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def database(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


class BackgroundStateFixtureTests(unittest.TestCase):
    def test_closed_hash_inventory_and_frozen_source_identity(self):
        manifest = json.loads((FIXTURES / "manifest.json").read_bytes())
        actual = {str(p.relative_to(FIXTURES)) for p in FIXTURES.rglob("*")
                  if p.is_file() and p.name != "manifest.json" and "__pycache__" not in p.parts}
        # A nested predecessor manifest is itself fixture evidence.
        actual.add("predecessor/manifest.json")
        self.assertEqual(actual, set(manifest["files"]))
        for name, entry in manifest["files"].items():
            with self.subTest(path=name):
                self.assertEqual(sha(FIXTURES / name), entry["sha256"])
                self.assertEqual((FIXTURES / name).stat().st_size, entry["bytes"])
        sources = probe.verified_sources()
        self.assertEqual(sources["source_commit"], "be3fd1240eaade609a1e97078d7288fc9df31a78")

    def test_both_hosts_retain_real_phase_call_and_receipt_boundaries(self):
        self.assertEqual(len(cases()), 8)
        for case in cases():
            with self.subTest(case=str(case)):
                metadata = json.loads((case / "case.json").read_bytes())
                reader = json.loads((case / "reader.json").read_bytes())
                recording = json.loads((case / "recording.json").read_bytes())
                with closing(database(case / "reader.accounting.sqlite3")) as db:
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                    schema, host, session, aggregate, legacy = db.execute(
                        "SELECT schema,host,session,aggregate,legacy_raw FROM meta").fetchone()
                    self.assertEqual((schema, host, session),
                        ("mneme.packet-accounting.v1", metadata["host"], metadata["session"]))
                    usage = json.loads(aggregate)
                    self.assertEqual(usage, metadata["aggregate_usage"])
                    self.assertGreater(usage["input_tokens"], 250000)
                    reserved = db.execute("SELECT id,payload FROM calls WHERE status='reserved'").fetchall()
                    if metadata["case"] == "reserved":
                        self.assertEqual(len(reserved), 1)
                        key = next(j["key"] for j in recording["jobs"] if j["phase"] == "assessing")
                        self.assertEqual(reserved[0][0], "recording:" + key)
                        self.assertEqual(json.loads(reserved[0][1]), {"recording": key})
                        self.assertTrue(any(j["phase"] == "observing" for j in recording["jobs"]))
                    else:
                        self.assertEqual(reserved, [])
                    if metadata["case"] == "legacy_consumed":
                        self.assertIsNotNone(legacy)
                        predecessor = "codex-reader-v2.json" if host == "codex" else "claude-reader-v1.json"
                        self.assertEqual(legacy, (FIXTURES / "predecessor" / predecessor).read_bytes())
                        packets = db.execute("SELECT kind,turn,usage FROM packets ORDER BY kind").fetchall()
                        self.assertEqual([(r[0], r[1]) for r in packets],
                                         [("turn_end", "consumed"), ("user_message", "consumed")])
                        self.assertTrue(all(json.loads(row[2])["unknown_usage"] for row in packets))
                    else:
                        self.assertEqual(recording["receipts"][0]["turn_id"], "completed")
                differs = any(reader[k] != usage[k] for k in usage)
                self.assertEqual(differs, metadata["case"] == "uncertain_write")
                if metadata["case"] == "uncertain_write":
                    self.assertEqual({j["phase"] for j in recording["jobs"]}, {"write_intent", "unresolved"})
                    intent = next(j for j in recording["jobs"] if j["phase"] == "write_intent")
                    self.assertEqual(intent["active_branch"], "save")
                    self.assertEqual(intent["payload"]["source"]["key"], intent["key"])
                    self.assertIn("citations", intent)
                    if metadata["host"] == "claude_code":
                        self.assertEqual(intent["source_snapshot"]["trigger"], "resume")
                        self.assertEqual(intent["observation"]["turn_finality"], "unproven")

    def run_probe(self, root):
        completed = subprocess.run([sys.executable, "-B", str(FIXTURES / "probe.py"), "--root", str(root)],
            check=True, text=True, capture_output=True, timeout=10)
        return json.loads(completed.stdout)

    def test_actual_prior_writers_accept_every_unconverted_fixture(self):
        for case in cases():
            with self.subTest(case=str(case)), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary) / "state"
                probe.materialize(case, root)
                result = self.run_probe(root)
                for lane in ("reader", "recording"):
                    self.assertEqual(result[lane], {"success": True, "result": "old_writer_committed",
                                                   "callback_invoked": True})

    def test_actual_prior_writers_refuse_both_retained_unknown_schema_markers(self):
        for case in cases():
            with self.subTest(case=str(case)), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary) / "state"
                marker = probe.materialize(case, root)
                for name in ("reader.json", "recording.json"):
                    (root / marker["files"][name]).write_text('{"schema":"synthetic.future-format.v99"}\n')
                paths = [root / value for value in marker["files"].values()]
                before = {str(p): sha(p) for p in paths}
                result = self.run_probe(root)
                for lane in ("reader", "recording"):
                    self.assertEqual(result[lane], {"success": False, "result": None,
                                                   "callback_invoked": False})
                self.assertEqual({str(p): sha(p) for p in paths}, before)

    def test_database_only_fence_does_not_fence_prior_recording_writer(self):
        for host in ("codex", "claude_code"):
            with self.subTest(host=host), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary) / "state"
                marker = probe.materialize(FIXTURES / "cases" / host / "idle", root)
                path = root / marker["files"]["reader.accounting.sqlite3"]
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("UPDATE meta SET schema='synthetic.future-format.v99'")
                result = self.run_probe(root)
                self.assertFalse(result["reader"]["callback_invoked"])
                self.assertFalse(result["reader"]["success"])
                self.assertTrue(result["recording"]["callback_invoked"])
                self.assertTrue(result["recording"]["success"])


if __name__ == "__main__":
    unittest.main()
