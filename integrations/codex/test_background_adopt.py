"""Explicit adoption uses only disposable, source-bound historical fixtures."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import background_adopt as adopt
import background_state as state

FIXTURES = Path(__file__).parent / "fixtures" / "background-state-be3fd124"
spec = importlib.util.spec_from_file_location("background_prior_probe", FIXTURES / "probe.py")
prior = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prior)


class Cut(Exception):
    pass


class AdoptionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.serial = 0

    def fixture(self, host="codex", case="idle"):
        self.serial += 1
        root = self.base / (host + "-" + case + "-" + str(self.serial))
        marker = prior.materialize(FIXTURES / "cases" / host / case, root)
        config = adopt.configuration(root, host)
        return config, marker["session"]

    def receipt(self):
        self.serial += 1
        return self.base / ("operation-" + str(self.serial))

    def raw_sources(self, config, session):
        return {key: path.read_bytes() if path is not None and path.exists() else None
                for key, path in adopt.paths(config, session).items() if key in adopt.KINDS}

    def old_probe(self, config):
        result = subprocess.run([sys.executable, "-B", str(FIXTURES / "probe.py"),
                                 "--root", str(config["state_dir"])], text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def cli(self, *arguments, code=0):
        result = subprocess.run([sys.executable, "-B", str(Path(adopt.__file__)), *map(str, arguments)],
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        self.assertEqual(result.returncode, code, result.stderr or result.stdout)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def test_all_real_current_pairs_adopt_without_losing_identity_or_history(self):
        for host in ("codex", "claude_code"):
            for case in ("idle", "reserved", "uncertain_write", "legacy_consumed"):
                with self.subTest(host=host, case=case):
                    config, session = self.fixture(host, case)
                    before = self.raw_sources(config, session)
                    source = adopt._snapshot(config, session)
                    value = adopt.plan(config, session)
                    self.assertIsNone(value["workspace"])
                    self.assertIn("workspace_evidence_missing", value["warnings"])
                    receipt = self.receipt()
                    result = adopt.apply(value, receipt)
                    self.assertEqual(result["status"], "complete")
                    for kind, raw in before.items():
                        if raw is not None:
                            self.assertEqual((receipt / ("before-" + kind)).read_bytes(), raw)
                    with state.inspect_session(config, session) as tx:
                        self.assertEqual(tx.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], len(source["database"]["packets"]))
                        self.assertEqual({r[0] for r in tx.db.execute("SELECT id FROM calls")}, {r["id"] for r in source["database"]["calls"]})
                        self.assertEqual(tx.db.execute("SELECT COUNT(*) FROM calls WHERE status='reserved'").fetchone()[0], 0)
                        aggregate = json.loads(tx.db.execute("SELECT aggregate FROM meta").fetchone()[0])
                        self.assertEqual(aggregate, json.loads(source["database"]["meta"]["aggregate"]))
                        for old in source["recording"]["jobs"]:
                            row = tx.get_recording_job(old["key"])
                            self.assertIsNotNone(row)
                            for key in ("payload", "admission", "citations", "active_branch"):
                                if key in old:
                                    self.assertEqual(row[key], old[key])
                            if old["phase"] in ("assessing", "write_intent"):
                                self.assertEqual(row["phase"], "unresolved")
                        for old in source["recording"]["receipts"]:
                            self.assertIsNotNone(tx.recording_turn(old["turn_id"]))
                        if case == "legacy_consumed":
                            events = tx.db.execute("SELECT id,finality FROM events").fetchall()
                            self.assertTrue(events)
                            self.assertTrue(all(finality == "consumed" for _, finality in events))
                            self.assertTrue(all(not tx.allowed(event) for event, _ in events))
                    after = self.raw_sources(config, session)
                    old = self.old_probe(config)
                    for lane in ("reader", "recording"):
                        self.assertFalse(old[lane]["success"])
                        self.assertFalse(old[lane]["callback_invoked"])
                    self.assertEqual(after, self.raw_sources(config, session))

    def test_inspection_and_plan_do_not_create_files(self):
        config = adopt.configuration(self.base / "absent")
        self.assertEqual(adopt.inspect(config, "missing")["reason"], "no_legacy_background_state")
        self.assertFalse(config["state_dir"].exists())
        config, session = self.fixture()
        before = sorted(str(p.relative_to(config["state_dir"])) for p in config["state_dir"].rglob("*"))
        adopt.plan(config, session)
        adopt.inspect(config, session)
        self.assertEqual(before, sorted(str(p.relative_to(config["state_dir"])) for p in config["state_dir"].rglob("*")))

    def test_plan_drift_and_wrong_workspace_refuse_before_receipt_or_payload_changes(self):
        config, session = self.fixture(case="reserved")
        with self.assertRaisesRegex(adopt.AdoptionError, "workspace_evidence_missing"):
            adopt.plan({**config, "project_root": Path("/invented/project")}, session)
        value = adopt.plan(config, session)
        path = adopt.paths(config, session)["reader"]
        data = json.loads(path.read_bytes()); data["future_optional"] = True
        path.write_bytes(adopt.encoded(data))
        before = self.raw_sources(config, session)
        receipt = self.receipt()
        with self.assertRaisesRegex(adopt.AdoptionError, "planned_preimage_changed"):
            adopt.apply(value, receipt)
        self.assertFalse(receipt.exists())
        self.assertEqual(before, self.raw_sources(config, session))

    def test_stored_workspace_is_checked_not_replaced(self):
        config, session = self.fixture()
        path = adopt.paths(config, session)["main"]
        path.write_bytes(adopt.encoded({"schema": "mneme.codex-hooks.state.v2", "registry_workspace": "/actual/project"}))
        with self.assertRaisesRegex(adopt.AdoptionError, "workspace_changed"):
            adopt.plan({**config, "project_root": Path("/wrong/project")}, session)
        value = adopt.plan({**config, "project_root": Path("/actual/project")}, session)
        self.assertEqual(value["workspace"], "/actual/project")

    def test_unknown_sidecar_and_hardlink_are_preserved(self):
        for suffix in adopt.SIDECARS:
            config, session = self.fixture()
            path = Path(str(adopt.paths(config, session)["database"]) + suffix)
            path.write_bytes(b"unrecognized SQLite recovery state")
            before = self.raw_sources(config, session)
            with self.assertRaisesRegex(adopt.AdoptionError, "sqlite_sidecar"):
                adopt.plan(config, session)
            self.assertEqual(before, self.raw_sources(config, session))
            self.assertEqual(path.read_bytes(), b"unrecognized SQLite recovery state")
        config, session = self.fixture()
        path = adopt.paths(config, session)["reader"]
        os.link(path, self.base / "linked-reader")
        with self.assertRaisesRegex(ValueError, "multiply_linked"):
            adopt.plan(config, session)

    def test_busy_worker_never_killed_or_imported(self):
        config, session = self.fixture()
        path = adopt.paths(config, session)["reader"]
        data = json.loads(path.read_bytes()); data["worker_pid"] = os.getpid()
        data["worker_identity"] = None; path.write_bytes(adopt.encoded(data))
        value = adopt.plan(config, session)
        receipt = self.receipt()
        with self.assertRaisesRegex(adopt.AdoptionError, "busy"):
            adopt.apply(value, receipt)
        self.assertFalse(receipt.exists())

    def test_durable_cuts_recover_without_replaying_provider_or_write(self):
        boundaries = ("after_operation", "before_backup_reader", "after_backup_reader",
                      "before_backup_recording", "after_backup_recording", "before_backup_database", "after_backup_database",
                      "after_backups", "after_stage_commit", "after_stage_receipt", "after_retire_reader",
                      "before_retire_reader", "before_retire_recording", "after_retire_recording", "before_database_publish", "after_database_publish",
                      "before_completion_receipt", "after_completion_receipt")
        for boundary in boundaries:
            with self.subTest(boundary=boundary):
                config, session = self.fixture(case="uncertain_write")
                value = adopt.plan(config, session)
                receipt = self.receipt()
                def cut(name):
                    if name == boundary: raise Cut(name)
                with self.assertRaises(Cut):
                    adopt.apply(value, receipt, failpoint=cut)
                result = adopt.recover(receipt)
                self.assertEqual(result["status"], "complete")
                self.assertEqual(adopt.recover(receipt)["publication"], "already_published")
                with state.inspect_session(config, session) as tx:
                    self.assertEqual(tx.recording_counts()["unsettled"], 2)

    def test_process_death_at_publication_cuts_has_exact_explicit_recovery(self):
        for boundary in ("after_stage_commit", "after_retire_reader", "after_database_publish"):
            with self.subTest(boundary=boundary):
                config, session = self.fixture(case="uncertain_write")
                value = adopt.plan(config, session)
                plan_file = self.base / (boundary + "-plan.json")
                plan_file.write_bytes(adopt.encoded(value))
                receipt = self.receipt()
                script = ("import json,os,sys; sys.path.insert(0,sys.argv[1]); import background_adopt as adopt; "
                          "adopt.apply(json.load(open(sys.argv[2])),sys.argv[3],"
                          "failpoint=lambda name: os._exit(73) if name==sys.argv[4] else None)")
                result = subprocess.run([sys.executable, "-B", "-c", script, str(Path(adopt.__file__).parent),
                                         str(plan_file), str(receipt), boundary],
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
                self.assertEqual(result.returncode, 73, result.stderr)
                self.assertEqual(adopt.recover(receipt)["status"], "complete")
                with state.inspect_session(config, session) as tx:
                    self.assertEqual(tx.recording_counts()["unsettled"], 2)

    def test_worker_lease_contention_refuses_without_retirement(self):
        config, session = self.fixture()
        value = adopt.plan(config, session)
        before = self.raw_sources(config, session)
        lock = adopt.host_files.open_regular(adopt.paths(config, session)["worker_lock"], os.O_CREAT | os.O_RDWR)
        receipt = self.receipt()
        try:
            adopt.host_files.lock_file(lock, blocking=False)
            with self.assertRaisesRegex(adopt.AdoptionError, "worker_or_state_busy"):
                adopt.apply(value, receipt)
        finally:
            os.close(lock)
        self.assertFalse(receipt.exists())
        self.assertEqual(before, self.raw_sources(config, session))

    def test_after_publication_recovery_accepts_legitimate_new_writes(self):
        config, session = self.fixture()
        receipt = self.receipt()
        def cut(name):
            if name == "after_database_publish": raise Cut(name)
        with self.assertRaises(Cut):
            adopt.apply(adopt.plan(config, session), receipt, failpoint=cut)
        with state.transaction(config, session) as tx:
            event, _ = tx.bind("user_message", "new-turn", "a" * 64)
        result = adopt.recover(receipt)
        self.assertEqual(result["publication"], "already_published")
        with state.inspect_session(config, session) as tx:
            self.assertEqual(tx.lookup("user_message", "new-turn", "a" * 64), event)

    def test_post_fence_drift_is_not_overwritten(self):
        config, session = self.fixture()
        receipt = self.receipt()
        def cut(name):
            if name == "after_retire_reader": raise Cut(name)
        with self.assertRaises(Cut):
            adopt.apply(adopt.plan(config, session), receipt, failpoint=cut)
        recording = adopt.paths(config, session)["recording"]
        changed = json.loads(recording.read_bytes()); changed["later_old_writer"] = True
        recording.write_bytes(adopt.encoded(changed))
        before = self.raw_sources(config, session)
        with self.assertRaisesRegex(adopt.AdoptionError, "planned_preimage_changed"):
            adopt.recover(receipt)
        self.assertEqual(before, self.raw_sources(config, session))

    def test_precommit_stage_failure_preserves_live_source_and_can_replan(self):
        config, session = self.fixture()
        before = self.raw_sources(config, session)
        value = adopt.plan(config, session)
        receipt = self.receipt()
        def cut(name):
            if name == "before_stage_commit": raise Cut(name)
        with self.assertRaises(Cut):
            adopt.apply(value, receipt, failpoint=cut)
        self.assertEqual(before, self.raw_sources(config, session))
        with self.assertRaisesRegex(adopt.AdoptionError, "incomplete_stage_preserved"):
            adopt.recover(receipt)
        self.assertEqual(before, self.raw_sources(config, session))
        # A new reviewed plan uses a different operation-bound stage; no residue
        # or preimage from the incomplete operation is removed.
        result = adopt.apply(adopt.plan(config, session), self.receipt())
        self.assertEqual(result["status"], "complete")
        self.assertTrue(Path(json.loads((receipt / "operation.json").read_bytes())["stage"]).exists())

    def test_direct_genuine_reader_predecessor_without_accounting_database(self):
        for host, filename in (("codex", "codex-reader-v2.json"), ("claude_code", "claude-reader-v1.json")):
            with self.subTest(host=host):
                root = self.base / ("direct-" + host)
                config = adopt.configuration(root, host)
                session = "background-predecessor-" + host
                path = adopt.paths(config, session)["reader"]
                path.parent.mkdir(parents=True, mode=0o700)
                raw = (FIXTURES / "predecessor" / filename).read_bytes()
                path.write_bytes(raw); path.chmod(0o600)
                self.assertFalse(adopt.paths(config, session)["database"].exists())
                result = adopt.apply(adopt.plan(config, session), self.receipt())
                self.assertEqual(result["status"], "complete")
                legacy = json.loads(raw)
                with state.inspect_session(config, session) as tx:
                    self.assertEqual(json.loads(tx.db.execute("SELECT aggregate FROM meta").fetchone()[0])["input_tokens"], legacy["input_tokens"])
                    rows = tx.db.execute("SELECT id,finality FROM events").fetchall()
                    self.assertEqual(len(rows), 2)
                    self.assertTrue(all(finality == "consumed" and not tx.allowed(event) for event, finality in rows))
                self.assertEqual(adopt.inspect(config, session)["status"], "current")

    def test_codex_v2_before_worker_identity_requires_demonstrable_quiescence(self):
        # e318dd146f0d50286fc0341fd5e95d55d511b71e, reader_worker._write(path, _new())
        # with time.time() = 1720000000.0 and secrets.token_hex(16) = "1" * 32.
        raw = (FIXTURES.parent / "codex-reader-v2-e318dd14.json").read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         "f7fbe1bac08e8ca0482779f05cf9e72516a25f139c81a2cb0e7cc521f406bfba")
        config, session = adopt.configuration(self.base / "old-codex"), "pid-only"
        path = adopt.paths(config, session)["reader"]
        path.parent.mkdir(parents=True, mode=0o700)
        path.write_bytes(raw); path.chmod(0o600)
        data = json.loads(raw)
        self.assertNotIn("worker_identity", data)
        del data["worker_pid"]
        with self.assertRaisesRegex(adopt.AdoptionError, "invalid_reader_state"):
            adopt._reader(adopt.encoded(data), "codex")
        value = adopt.plan(config, session)
        receipt = self.receipt()
        self.assertEqual(adopt.apply(value, receipt)["status"], "complete")
        self.assertEqual((receipt / "before-reader").read_bytes(), raw)
        self.assertEqual(adopt.inspect(config, session)["status"], "current")

        # Missing identity cannot prove PID reuse, even if a current identity
        # could be obtained for the process. Unknown liveness is also busy.
        busy = "pid-only-busy"
        files = adopt.paths(config, busy)
        files["reader"].write_bytes(adopt.encoded({**json.loads(raw), "worker_pid": os.getpid()}))
        files["reader"].chmod(0o600)
        before = self.raw_sources(config, busy)
        value = adopt.plan(config, busy)
        receipt = self.receipt()
        with self.assertRaisesRegex(adopt.AdoptionError, "worker_or_state_busy"):
            adopt.apply(value, receipt)
        with patch.object(adopt.host_process, "process_alive", return_value=None):
            with self.assertRaisesRegex(adopt.AdoptionError, "worker_or_state_busy"):
                adopt.apply(value, receipt)
        self.assertFalse(receipt.exists())
        self.assertEqual(before, self.raw_sources(config, busy))

    def test_out_of_range_pid_is_not_proof_of_quiescence(self):
        for pid in (1 << 31, 1 << 32):
            with self.subTest(pid=pid), self.assertRaisesRegex(adopt.AdoptionError, "invalid_worker_identity"):
                adopt._quiescent({"worker_pid": pid})

    def test_pid_only_exception_does_not_apply_to_claude_predecessor(self):
        raw = (FIXTURES / "predecessor" / "claude-reader-v1.json").read_bytes()
        data = json.loads(raw)
        del data["worker_identity"]
        with self.assertRaisesRegex(adopt.AdoptionError, "invalid_reader_state"):
            adopt._reader(adopt.encoded(data), "claude_code")

    def test_malformed_execution_shape_is_not_reported_migrated(self):
        for field in ("fence", "prior", "emitted", "worker_pid", "worker_identity"):
            config, session = self.fixture()
            path = adopt.paths(config, session)["reader"]
            data = json.loads(path.read_bytes()); data.pop(field)
            path.write_bytes(adopt.encoded(data))
            before = self.raw_sources(config, session)
            with self.assertRaisesRegex(adopt.AdoptionError, "invalid_reader_state"):
                adopt.plan(config, session)
            self.assertEqual(before, self.raw_sources(config, session))

    def test_wal_header_without_sidecars_is_refused_without_creating_them(self):
        config, session = self.fixture()
        path = adopt.paths(config, session)["database"]
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        db.close()
        self.assertFalse(any(Path(str(path) + suffix).exists() for suffix in adopt.SIDECARS))
        before = self.raw_sources(config, session)
        self.assertEqual(adopt.inspect(config, session)["reason"], "unsupported_accounting_journal_mode")
        self.assertFalse(any(Path(str(path) + suffix).exists() for suffix in adopt.SIDECARS))
        self.assertEqual(before, self.raw_sources(config, session))

    def test_main_turn_updates_do_not_strand_recovery_but_workspace_change_does(self):
        for changed_workspace in (False, True):
            config, session = self.fixture()
            main = adopt.paths(config, session)["main"]
            original = {"schema": "mneme.codex-hooks.state.v2", "registry_workspace": "/actual/project", "turns": {}}
            main.write_bytes(adopt.encoded(original))
            value = adopt.plan(config, session)
            receipt = self.receipt()
            def cut(name):
                if name == "after_retire_reader": raise Cut(name)
            with self.assertRaises(Cut):
                adopt.apply(value, receipt, failpoint=cut)
            original["turns"]["new"] = {"observed": True}
            if changed_workspace:
                original["registry_workspace"] = "/different/project"
            current = adopt.encoded(original); main.write_bytes(current)
            if changed_workspace:
                with self.assertRaisesRegex(adopt.AdoptionError, "workspace_changed"):
                    adopt.recover(receipt)
            else:
                self.assertEqual(adopt.recover(receipt)["status"], "complete")
            self.assertEqual(main.read_bytes(), current)

    def test_maximum_sized_legacy_job_keeps_original_fields(self):
        config, session = self.fixture(case="uncertain_write")
        path = adopt.paths(config, session)["recording"]
        data = json.loads(path.read_bytes())
        job = next(row for row in data["jobs"] if row["phase"] == "write_intent")
        job["future_optional"] = ""
        job["future_optional"] = "x" * (32 * 1024 - len(adopt.encoded(job)))
        self.assertEqual(len(adopt.encoded(job)), 32 * 1024)
        path.write_bytes(adopt.encoded(data))
        adopt.apply(adopt.plan(config, session), self.receipt())
        with state.inspect_session(config, session) as tx:
            imported = tx.get_recording_job(job["key"])
            self.assertEqual(imported["future_optional"], job["future_optional"])
            self.assertEqual(imported["payload"], job["payload"])
            self.assertEqual(imported["phase"], "unresolved")

    def test_safe_historical_directory_modes_are_preserved(self):
        config, session = self.fixture()
        folders = [config["state_dir"], adopt.paths(config, session)["reader"].parent,
                   adopt.paths(config, session)["recording"].parent]
        for folder in folders: folder.chmod(0o755)
        adopt.apply(adopt.plan(config, session), self.receipt())
        self.assertTrue(all(folder.stat().st_mode & 0o777 == 0o755 for folder in folders))

    def test_malformed_worker_identity_is_not_pid_reuse_proof(self):
        config, session = self.fixture()
        path = adopt.paths(config, session)["reader"]
        data = json.loads(path.read_bytes()); data["worker_pid"] = os.getpid()
        data["worker_identity"] = {"not": "a process witness"}
        path.write_bytes(adopt.encoded(data))
        receipt = self.receipt()
        with self.assertRaisesRegex(adopt.AdoptionError, "invalid_worker_identity"):
            adopt.apply(adopt.plan(config, session), receipt)
        self.assertFalse(receipt.exists())

    def test_malformed_optional_usage_is_preserved_and_does_not_block_adoption(self):
        config, session = self.fixture()
        path = adopt.paths(config, session)["database"]
        db = sqlite3.connect(path)
        try:
            db.execute("UPDATE meta SET aggregate=?,routing=? WHERE id=1", ("not JSON", "[]"))
            db.commit()
        finally:
            db.close()
        adopt.apply(adopt.plan(config, session), self.receipt())
        with state.inspect_session(config, session) as tx:
            self.assertEqual(tx.db.execute("SELECT aggregate,routing FROM meta WHERE id=1").fetchone(), ("not JSON", "[]"))
            reader = tx.load_reader()
            tx.mirror(reader)
            self.assertTrue(reader["unknown_usage"])
            self.assertTrue(reader["routing_usage"]["unknown_usage"])

    def test_windows_apply_is_explicitly_unsupported_not_a_durability_claim(self):
        config, session = self.fixture()
        value = adopt.plan(config, session)
        with patch.object(adopt.host_files, "WINDOWS", True):
            with self.assertRaisesRegex(adopt.AdoptionError, "unsupported_on_windows"):
                adopt.apply(value, self.receipt())

    def test_cli_inspect_plan_apply_recover_and_current_inspect(self):
        config, session = self.fixture()
        args = ("--state-dir", config["state_dir"], "--session", session)
        self.assertEqual(self.cli("inspect", *args)["status"], "legacy_supported")
        value = self.cli("plan", *args)
        before = self.raw_sources(config, session)
        plan_file = self.base / "reviewed-plan.json"
        plan_file.write_bytes(adopt.encoded(value))
        receipt = self.receipt()
        result = self.cli("apply", "--plan", plan_file, "--receipt-dir", receipt)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(self.cli("recover", "--receipt-dir", receipt)["publication"], "already_published")
        self.assertEqual(self.cli("inspect", *args)["status"], "current")
        self.assertEqual(self.cli("plan", *args, code=1)["reason"], "unsupported_reader_format")
        for kind, raw in before.items():
            if raw is not None:
                self.assertEqual((receipt / ("before-" + kind)).read_bytes(), raw)

    def test_cli_invalid_bounds_and_plan_have_structured_no_mutation_refusal(self):
        config = adopt.configuration(self.base / "not-created")
        result = self.cli("plan", "--state-dir", config["state_dir"], "--session", "safe", "--max-bytes", 1, code=1)
        self.assertEqual(result["reason"], "invalid_byte_limit")
        self.assertFalse(config["state_dir"].exists())
        bad = self.base / "invalid-plan.json"
        bad.write_bytes(adopt.encoded({"schema": adopt.PLAN_SCHEMA, "target_schema": adopt.STORE_SCHEMA}))
        receipt = self.receipt()
        result = self.cli("apply", "--plan", bad, "--receipt-dir", receipt, code=1)
        self.assertEqual(result["reason"], "plan_or_runtime_changed")
        self.assertFalse(receipt.exists())

    def test_cli_missing_plan_and_early_operation_cuts_have_structured_refusal(self):
        receipt = self.receipt()
        result = self.cli("apply", "--plan", self.base / "absent-plan.json", "--receipt-dir", receipt, code=1)
        self.assertEqual(result["reason"], "invalid_operation_plan")
        self.assertFalse(receipt.exists())
        for cut in (1, 2):
            with self.subTest(directory_sync=cut):
                config, session = self.fixture()
                before = self.raw_sources(config, session)
                value = adopt.plan(config, session)
                receipt = self.receipt()
                original_sync = adopt.host_files.sync_directory
                count = 0
                def failing_sync(path):
                    nonlocal count
                    count += 1
                    if count == cut:
                        raise OSError("early operation directory sync failure")
                    return original_sync(path)
                with patch.object(adopt.host_files, "sync_directory", side_effect=failing_sync):
                    with self.assertRaisesRegex(OSError, "early operation"):
                        adopt.apply(value, receipt)
                result = self.cli("recover", "--receipt-dir", receipt, code=1)
                self.assertIn(result["reason"], ("invalid_operation_plan", "invalid_operation_receipt"))
                self.assertEqual(before, self.raw_sources(config, session))
                self.assertEqual(adopt.apply(adopt.plan(config, session), self.receipt())["status"], "complete")

    def test_recovery_refuses_changed_backup_and_changed_stage_without_crossing(self):
        for artifact in ("before-reader", "stage"):
            with self.subTest(artifact=artifact):
                config, session = self.fixture()
                before = self.raw_sources(config, session)
                receipt = self.receipt()
                def cut(name):
                    if name == "after_stage_receipt": raise Cut(name)
                with self.assertRaises(Cut):
                    adopt.apply(adopt.plan(config, session), receipt, failpoint=cut)
                operation = json.loads((receipt / "operation.json").read_bytes())
                path = Path(operation["stage"]) if artifact == "stage" else receipt / artifact
                path.write_bytes(path.read_bytes() + b"changed")
                with self.assertRaisesRegex(adopt.AdoptionError, "prepared_stage_changed|backup_preimage_changed"):
                    adopt.recover(receipt)
                self.assertEqual(before, self.raw_sources(config, session))

    def test_missing_backup_before_stage_receipt_cannot_be_blessed_by_complete_receipt(self):
        config, session = self.fixture()
        before = self.raw_sources(config, session)
        receipt = self.receipt()
        def cut(name):
            if name == "after_stage_commit": raise Cut(name)
        with self.assertRaises(Cut):
            adopt.apply(adopt.plan(config, session), receipt, failpoint=cut)
        (receipt / "before-reader").unlink()
        with self.assertRaisesRegex(adopt.AdoptionError, "backup_preimage_changed"):
            adopt.recover(receipt)
        self.assertEqual(before, self.raw_sources(config, session))

    def test_source_parent_replacement_refuses_before_operation_or_payload_changes(self):
        config, session = self.fixture()
        value = adopt.plan(config, session)
        root = config["state_dir"]
        moved = root.with_name(root.name + "-retained")
        root.rename(moved)
        root.mkdir(mode=0o700)
        receipt = self.receipt()
        with self.assertRaises((adopt.AdoptionError, FileNotFoundError)):
            adopt.apply(value, receipt)
        self.assertFalse(receipt.exists())
        self.assertEqual(list(root.iterdir()), [])
        self.assertTrue(list(moved.rglob("*.sqlite3")))

    def test_recovery_finishes_failed_fence_and_database_directory_barriers(self):
        for boundary in ("reader", "database"):
            with self.subTest(boundary=boundary):
                config, session = self.fixture()
                files = adopt.paths(config, session)
                receipt = self.receipt()
                original_sync = adopt.host_files.sync_directory
                tripped = False
                def failing_sync(path):
                    nonlocal tripped
                    changed = json.loads(files["reader"].read_bytes()).get("schema") == state.REDIRECT_SCHEMA
                    if boundary == "database":
                        changed = False
                        try:
                            state.verify_database(files["database"], "codex", session)
                            changed = True
                        except (ValueError, sqlite3.Error):
                            pass
                    if not tripped and Path(path) == files[boundary].parent and changed:
                        tripped = True
                        raise OSError("injected directory durability failure")
                    return original_sync(path)
                with patch.object(adopt.host_files, "sync_directory", side_effect=failing_sync):
                    with self.assertRaisesRegex(OSError, "injected directory"):
                        adopt.apply(adopt.plan(config, session), receipt)
                self.assertTrue(tripped)
                with patch.object(adopt.host_files, "sync_file", wraps=adopt.host_files.sync_file) as synced_files, \
                        patch.object(adopt.host_files, "sync_directory", wraps=original_sync) as synced_dirs:
                    self.assertEqual(adopt.recover(receipt)["status"], "complete")
                self.assertIn(files[boundary], [call.args[0] for call in synced_files.call_args_list])
                self.assertIn(files[boundary].parent, [call.args[0] for call in synced_dirs.call_args_list])
                for name in ("plan.json", "operation.json", "backups-complete.json", "staged.json", "complete.json"):
                    self.assertIn(receipt / name, [call.args[0] for call in synced_files.call_args_list])


if __name__ == "__main__":
    unittest.main()
