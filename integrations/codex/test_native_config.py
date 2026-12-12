"""Native hook wire adapter and durable admission; no providers or live owners."""
from contextlib import closing
import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import background_state
import hooks
import registry_runtime
import store_registry as registry
from target_policy import TargetPolicy, policy_for

DB = "01M3CPEVDTM9PP4HJTMMBZ8HR9"
OTHER = "01M3CV5EZP4HWAK56YJCMZQG2Y"


def snapshot(cwd, *, background=True, core=True, read=True, write=True, recall=True, record=True, maintenance=False, guidance=None):
    eligible = {"read": read, "write": write, "core": read and core,
                "context": read, "recall": background and read and recall,
                "record": background and write and record, "maintenance": background and read and write and maintenance}
    entry = {"name": "named", "store": {"id": DB, "owner": {"url": "http://127.0.0.1:1", "db": "project", "path": None},
             "guidance": guidance or {}, "capture": {"kinds": ["lesson"], "evidence_kinds": ["user_statement"],
             "required_tags": ["collaboration-preference"], "allow_associations": False,
             "max_summary_bytes": 384, "max_body_bytes": 1024}}, "eligible": eligible}
    value = {"schema": "mneme.config-selection.v1", "digest": "a" * 64,
             "cwd": str(cwd), "profile": "default", "sources": [],
             "config": {"background": {"enabled": background, "model": "gpt-6.1-sol", "effort": "medium"}},
             "stores": [{**entry, "active": True}], "active": [entry],
             "project": {"configured": False, "root": None, "overlay": None}, "read_default": "named"}
    return value


class NativeHookConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.path = self.root / "hooks.json"
        self.value = {"schema": registry_runtime.NATIVE_SCHEMA, "state_dir": str(self.root / "state"),
                      "memory_config": str(self.root / "memory.toml"), "native_cli": str(self.root / "mnemed"),
                      "reader_codex": str(Path(sys.executable).resolve()), "reader_codex_sha256": "b" * 64}
        self.write()
        self.raw_snapshot = snapshot(self.root)
        self.selected = registry.NativeSelection(self.raw_snapshot, self.value["memory_config"], self.value["native_cli"], str(self.root))
        self.select_patch = patch("store_registry.native_select", side_effect=lambda *_, **__: self.selected)
        self.select_patch.start()

    def tearDown(self):
        self.select_patch.stop()
        self.temp.cleanup()

    def write(self):
        self.path.write_text(json.dumps(self.value))

    def load(self):
        return hooks._config(self.path, cwd=str(self.root))

    def test_native_metadata_is_only_authoritative_policy(self):
        config = self.load()
        selected = registry_runtime.selection(config)
        self.assertEqual(config["frozen_selection"]["snapshot"], self.raw_snapshot)
        self.assertEqual(selected.digest, self.raw_snapshot["digest"])
        rule = selected.named("named").record
        self.assertEqual((rule.kinds, rule.evidence_kinds, rule.required_tags, rule.allow_associations,
                          rule.max_summary_bytes, rule.max_body_bytes),
                         (("lesson",), ("user_statement",), ("collaboration-preference",), False, 384, 1024))
        self.assertEqual(rule.intent, "ordinary")

    def test_native_capture_intent_is_explicit_and_unknown_policy_fails_before_work(self):
        value = copy.deepcopy(self.raw_snapshot)
        value["active"][0]["store"]["capture"]["intent"] = "collaboration-preferences"
        selected = registry.NativeSelection(value, self.value["memory_config"], self.value["native_cli"])
        self.assertEqual(selected.named("named").record.intent, "collaboration-preferences")
        invalid = [{"intent": value} for value in (None, True, [], "future")]
        invalid += [{"kinds": ["lesson", "episode"]}, {"evidence_kinds": ["user_statement", "tool_result"]},
                    {"allow_associations": True}, {"required_tags": []},
                    {"max_summary_bytes": 385}, {"max_body_bytes": 1025}]
        with patch("store_registry.native_bridge", side_effect=AssertionError("owner contacted")), \
             patch("hooks._reader_worker", side_effect=AssertionError("worker started")):
            for change in invalid:
                changed = copy.deepcopy(value)
                changed["active"][0]["store"]["capture"].update(change)
                with self.subTest(change=change), self.assertRaises(ValueError):
                    registry.NativeSelection(changed, self.value["memory_config"], self.value["native_cli"]).recordable

    def test_native_intent_change_fences_an_existing_recording_job(self):
        import registry_recording
        value = copy.deepcopy(self.raw_snapshot)
        value["active"][0]["store"]["capture"]["intent"] = "collaboration-preferences"
        self.selected = registry.NativeSelection(value, self.value["memory_config"], self.value["native_cli"])
        config = self.load()
        job = {"destination": "named", "proposal_kind": "lesson", "db_id": DB, "phase": "frozen",
               "frozen_selection": copy.deepcopy(config["frozen_selection"]),
               "store_target": TargetPolicy.from_selected(self.selected.named("named"), self.selected).canonical(),
               "tagging_enabled": True, "root_user_ref_json": "{\"ordinal\":0}",
               "payload": {"summary": "User prefers brief answers.",
                           "body": "The user explicitly asked for brief answers across projects.",
                           "tags": ["collaboration-preference"]},
               "citations": [{"kind": "user_statement", "source_ref_json": "{\"ordinal\":0}",
                              "source_field": "content[0].text", "rendering": "exact_text"}]}
        original = copy.deepcopy(job)
        with patch("store_registry.native_bridge", side_effect=AssertionError("owner contacted")):
            self.assertEqual(registry_recording.validate_payload(config, job).record.intent,
                             "collaboration-preferences")
            changed = copy.deepcopy(value)
            changed["active"][0]["store"]["capture"]["intent"] = "ordinary"
            changed["digest"] = "c" * 64
            self.selected = registry.NativeSelection(changed, self.value["memory_config"], self.value["native_cli"])
            with self.assertRaisesRegex(ValueError, "background_configuration_unavailable_or_changed"):
                registry_recording.validate_payload(config, job)
            # Reloading new authority does not silently rebind the frozen job.
            with self.assertRaisesRegex(ValueError, "registry_recording_policy_changed"):
                registry_recording.validate_payload(self.load(), job)
        self.assertEqual(job, original)

    def test_native_cross_workspace_job_fence_does_not_reset_call_history(self):
        import reader_worker
        import registry_recording
        value = copy.deepcopy(self.raw_snapshot)
        value["active"][0]["store"]["capture"] = {"intent": "cross-workspace"}
        self.selected = registry.NativeSelection(value, self.value["memory_config"], self.value["native_cli"])
        config = self.load()
        policy = self.selected.named("named").record
        self.assertEqual((policy.kinds, policy.evidence_kinds, policy.required_tags,
                          policy.allow_associations, policy.max_summary_bytes, policy.max_body_bytes),
                         (registry.KINDS, registry.EVIDENCE_KINDS, (), True, 512, 2048))
        job = {"destination": "named", "proposal_kind": "episode", "db_id": DB, "phase": "frozen",
               "frozen_selection": copy.deepcopy(config["frozen_selection"]), "tagging_enabled": True,
               "store_target": TargetPolicy.from_selected(self.selected.named("named"), self.selected).canonical(),
               "payload": {"summary": "The experiment found a bounded failure.",
                           "body": "The tool reported failure under the tested conditions.", "tags": []},
               "citations": [{"kind": "tool_result", "source_ref_json": '{"ordinal":2}',
                              "source_field": "output", "rendering": "exact_text"}]}
        original = copy.deepcopy(job)
        event = {"cwd": str(self.root), "session_id": "session-1"}
        with patch("store_registry.native_bridge", side_effect=AssertionError("owner contacted")):
            registry_runtime.admit_session(config, event)
            ledger = hooks._state_path(self.root / "state", "session-1")
            old_ledger = ledger.read_bytes()
            def paid_original_intent(data):
                store = data["_store"]
                packet, _ = store.bind("user_message", "original-intent",
                    hashlib.sha256(b"original intent").hexdigest())
                for index in range(3):
                    call = f"fixture-original-intent-{index}"
                    self.assertTrue(store.reserve(packet, call, {"paid": "original-intent"}))
                    if index < 2:
                        self.assertTrue(store.settle(call, {"provider_attempt": index == 0,
                            "usage": {"input_tokens": 21, "output_tokens": 4}}))
                return None, True
            ok, _ = reader_worker._state(config, "session-1", paid_original_intent)
            self.assertTrue(ok)
            self.assertEqual(registry_recording.validate_payload(config, job).record.intent, "cross-workspace")
            changed = copy.deepcopy(value)
            changed["active"][0]["store"]["capture"]["intent"] = "ordinary"
            changed["digest"] = "c" * 64
            self.selected = registry.NativeSelection(changed, self.value["memory_config"], self.value["native_cli"])
            with self.assertRaisesRegex(ValueError, "background_configuration_unavailable_or_changed"):
                registry_recording.validate_payload(config, job)
            fresh = self.load()
            with self.assertRaisesRegex(ValueError, "registry_recording_policy_changed"):
                registry_recording.validate_payload(fresh, job)
            self.assertEqual(registry_runtime.admit_session(fresh, event)["outcome"], "rebound")
            rebound = json.loads(ledger.read_bytes())
            old = json.loads(old_ledger)
            self.assertEqual({k: v for k, v in rebound.items() if k != "registry_binding"},
                             {k: v for k, v in old.items() if k != "registry_binding"})
            # Even the worker's lower-level config refresh retains observed
            # usage and reservation identity; a new intent cannot replay a call.
            self.assertTrue(reader_worker._state(fresh, "session-1", lambda data: (None, False))[0])
            data = background_state.read_reader(fresh, "session-1")
            self.assertEqual((data["attempts"], data["input_tokens"], data["output_tokens"]), (3, 21, 4))
            self.assertEqual(data["reservation"], {"paid": "original-intent"})
        self.assertEqual(job, original)

    def test_logical_config_path_survives_leaf_and_parent_symlinks(self):
        generation = self.root / "generation"
        generation.mkdir()
        target = generation / "memory.toml"
        target.write_text('schema = "mneme.config.v1"\n')
        leaf = self.root / "managed-memory.toml"
        leaf.symlink_to(target)
        directory = self.root / "managed-config"
        directory.symlink_to(generation, target_is_directory=True)
        for logical in (leaf, directory / "memory.toml"):
            with self.subTest(logical=logical):
                self.value["memory_config"] = str(logical)
                self.write()
                self.selected = registry.NativeSelection(self.raw_snapshot, str(logical), self.value["native_cli"], str(self.root))
                with patch("store_registry.native_select", return_value=self.selected) as select:
                    config = self.load()
                self.assertEqual(config["memory_config"], logical)
                self.assertEqual(config["frozen_selection"]["config_path"], str(logical))
                self.assertTrue(all(str(call.args[0]) == str(logical) for call in select.call_args_list))

    def test_symlink_generation_change_rebinds_quiescent_session_but_rejects_old_config(self):
        logical = Path(self.value["memory_config"])
        targets = [self.root / name for name in ("generation-one.toml", "generation-two.toml")]
        for target in targets:
            target.write_text('schema = "mneme.config.v1"\n')
        logical.symlink_to(targets[0])

        def select(path, *_, **__):
            self.assertEqual(str(path), str(logical))
            value = copy.deepcopy(self.raw_snapshot)
            value["sources"] = [{"role": "user", "path": str(logical.resolve(strict=True)),
                                 "sha256": hashlib.sha256(targets[0].read_bytes()).hexdigest()}]
            return registry.NativeSelection(value, str(logical), self.value["native_cli"], str(self.root))

        with patch("store_registry.native_select", side_effect=select):
            config = self.load()
            event = {"cwd": str(self.root), "session_id": "session-1"}
            registry_runtime.admit_session(config, event)
            ledger = hooks._state_path(self.root / "state", "session-1")
            original = ledger.read_bytes()
            logical.unlink()
            logical.symlink_to(targets[1])
            with self.assertRaisesRegex(ValueError, "configuration changed"):
                registry_runtime.selection(config)
            self.raw_snapshot["digest"] = "c" * 64
            self.assertEqual(registry_runtime.admit_session(self.load(), event)["outcome"], "rebound")
            current = ledger.read_bytes()
            self.assertNotEqual(current, original)
            with self.assertRaisesRegex(ValueError, "configuration changed"):
                registry_runtime.admit_session(config, event)
            self.assertEqual(ledger.read_bytes(), current)

    def recovery_fixture(self):
        import reader_worker
        config = self.load()
        event = {"hook_event_name": "SessionStart", "source": "resume",
                 "cwd": str(self.root), "session_id": "recovery-session"}
        registry_runtime.admit_session(config, event)
        path = hooks._state_path(config["state_dir"], event["session_id"])
        state = json.loads(path.read_bytes())
        state["turns"] = {"old-turn": {"at": 0, "checkpoint": {"outcome": "none", "ids": []}}}
        state["context_epoch"] = 9
        path.write_text(json.dumps(state))
        with background_state.transaction(config, event["session_id"], create=True) as store:
            reader = store.load_reader(default=reader_worker._new(config))
            reader["inflight"] = {"old": "request"}
            store.save_reader(reader)
            packet, _ = store.bind("user_message", "old-turn", hashlib.sha256(b"old request").hexdigest())
            for index in range(4):
                call = f"retained-call-{index}"
                self.assertTrue(store.reserve(packet, call, {"old": "paid-intent"}))
                if index < 3:
                    self.assertTrue(store.settle(call, {"provider_attempt": index != 2,
                        "usage": {"input_tokens": 91, "output_tokens": 23} if index == 0 else None}))
        reader = background_state.read_reader(config, event["session_id"])
        self.assertEqual((reader["attempts"], reader["input_tokens"], reader["output_tokens"],
                          reader["unknown_usage"], reader["reservation"]),
                         (4, 91, 23, True, {"old": "paid-intent"}))
        raw = copy.deepcopy(self.raw_snapshot)
        raw["digest"] = "c" * 64
        self.selected = registry.NativeSelection(raw, self.value["memory_config"], self.value["native_cli"], str(self.root))
        return self.load(), event, path, background_state.paths(config, event["session_id"]).database

    def background_bytes(self, config, session):
        selected = background_state.paths(config, session)
        paths = [selected.reader, selected.recording, selected.database, selected.initializing]
        paths += [Path(str(selected.database) + suffix) for suffix in ("-journal", "-wal", "-shm")]
        return {str(path): path.read_bytes() for path in paths if path.exists()}

    def test_native_rebind_changes_only_binding_not_history_usage_or_recording(self):
        import recording_jobs
        config, event, path, database = self.recovery_fixture()
        old_main = json.loads(path.read_bytes())
        with background_state.transaction(config, event["session_id"]) as store:
            recording = store.load_recording(default=recording_jobs._new(event["session_id"]))
            recording.update(watermark=1234, usage_unknown=True)
            store.save_recording(recording)
        background_before = self.background_bytes(config, event["session_id"])
        with patch("reader_worker.host_process.spawn", side_effect=AssertionError("worker launched")):
            result = registry_runtime.admit_session(config, event)
        self.assertEqual(result["outcome"], "rebound")
        current = json.loads(path.read_bytes())
        self.assertEqual(current, {**old_main, "registry_binding": {"selection": self.selected.digest}})
        self.assertEqual(self.background_bytes(config, event["session_id"]), background_before)
        with background_state.inspect_session(config, event["session_id"]) as store:
            self.assertEqual(store.load_recording()["watermark"], 1234)
            self.assertEqual(store.db.execute("SELECT count(*) FROM calls").fetchone()[0], 4)
        self.assertEqual(registry_runtime.admit_session(config, event)["outcome"], "unchanged")

    def test_native_rebind_defers_held_worker_lease_and_retries_without_reset(self):
        import host_files
        import reader_worker
        config, event, path, database = self.recovery_fixture()
        before = path.read_bytes(), self.background_bytes(config, event["session_id"])
        reader_path, _ = reader_worker._paths(config, event["session_id"])
        fd = host_files.open_regular(reader_path.with_suffix(".worker.lock"), os.O_CREAT | os.O_RDWR)
        try:
            host_files.lock_file(fd, blocking=False)
            with self.assertRaisesRegex(registry_runtime.SessionAdmissionError, "previous memory worker"):
                registry_runtime.admit_session(config, event)
        finally:
            os.close(fd)
        self.assertEqual((path.read_bytes(), self.background_bytes(config, event["session_id"])), before)
        self.assertEqual(registry_runtime.admit_session(config, event)["outcome"], "rebound")

    def test_native_rebind_defers_spawned_child_before_worker_lease(self):
        config, event, path, database = self.recovery_fixture()
        with background_state.transaction(config, event["session_id"]) as store:
            reader = store.load_reader()
            reader["worker_pid"] = os.getpid()
            store.save_reader(reader)
        before = path.read_bytes(), self.background_bytes(config, event["session_id"])
        with self.assertRaisesRegex(registry_runtime.SessionAdmissionError, "previous memory worker"):
            registry_runtime.admit_session(config, event)
        self.assertEqual((path.read_bytes(), self.background_bytes(config, event["session_id"])), before)

    def test_native_rebind_refuses_malformed_worker_liveness_without_reset(self):
        config, event, path, database = self.recovery_fixture()
        for malformed in ("oversized_pid", "missing_identity"):
            with self.subTest(malformed=malformed):
                with background_state.transaction(config, event["session_id"]) as store:
                    reader = store.load_reader()
                    reader.update(worker_pid=None, worker_identity=None)
                    if malformed == "oversized_pid":
                        reader["worker_pid"] = 0x1_0000_0000
                    else:
                        reader.pop("worker_identity")
                    store.save_reader(reader)
                before = path.read_bytes(), self.background_bytes(config, event["session_id"])
                with self.assertRaisesRegex(registry_runtime.SessionAdmissionError, "retained session state"):
                    registry_runtime.admit_session(config, event)
                self.assertEqual((path.read_bytes(), self.background_bytes(config, event["session_id"])), before)

    def test_native_background_cannot_rebind_session(self):
        config, event, path, database = self.recovery_fixture()
        before = path.read_bytes(), self.background_bytes(config, event["session_id"])
        with self.assertRaises(registry_runtime.SessionAdmissionError):
            registry_runtime.admit_session(config, event, background=True)
        self.assertEqual((path.read_bytes(), self.background_bytes(config, event["session_id"])), before)

    def test_native_background_cannot_add_missing_workspace_for_matching_binding(self):
        config, event, path, database = self.recovery_fixture()
        main = json.loads(path.read_bytes())
        main["registry_binding"] = {"selection": self.selected.digest}
        main.pop("registry_workspace")
        path.write_text(json.dumps(main))
        before = path.read_bytes(), self.background_bytes(config, event["session_id"])
        with self.assertRaisesRegex(registry_runtime.SessionAdmissionError, "verified workspace binding"):
            registry_runtime.admit_session(config, event, background=True)
        self.assertEqual((path.read_bytes(), self.background_bytes(config, event["session_id"])), before)

    def test_native_adapter_relocation_preserves_matching_binding_and_session_history(self):
        import reader_worker
        config, event, path, database = self.recovery_fixture()
        registry_runtime.admit_session(config, event)
        self.assertTrue(reader_worker._state(config, event["session_id"], lambda data: (None, False))[0])
        original_adapter = self.path
        for retained_path in (False, True):
            with self.subTest(retained_path=retained_path):
                main = json.loads(path.read_bytes())
                if retained_path:
                    main["registry_binding"]["hook_config"] = str(original_adapter)
                    path.write_text(json.dumps(main))
                before = path.read_bytes(), self.background_bytes(config, event["session_id"])
                old_reader = background_state.read_reader(config, event["session_id"])
                self.path = self.root / ("relocated-retained.json" if retained_path else "relocated.json")
                self.write()
                original_adapter.unlink(missing_ok=True)
                relocated = self.load()
                self.assertEqual(registry_runtime.admit_session(relocated, event)["outcome"], "unchanged")
                self.assertTrue(registry_runtime.reader_session_current(relocated, event["session_id"]))
                self.assertTrue(reader_worker._state(relocated, event["session_id"], lambda data: (None, False))[0])
                self.assertEqual(background_state.read_reader(relocated, event["session_id"]), old_reader)
                self.assertEqual((path.read_bytes(), self.background_bytes(relocated, event["session_id"])), before)
                config = relocated

    def test_native_legacy_workspace_recovery_requires_explicit_exact_preimage(self):
        config, event, path, database = self.recovery_fixture()
        main = json.loads(path.read_bytes())
        main.pop("registry_workspace")
        path.write_text(json.dumps(main))
        before = path.read_bytes(), self.background_bytes(config, event["session_id"])
        with self.assertRaisesRegex(registry_runtime.SessionAdmissionError, "verified workspace binding"):
            registry_runtime.admit_session(config, event)
        with self.assertRaisesRegex(registry_runtime.SessionAdmissionError, "changed again"):
            registry_runtime.recover_session(config, event, expected_state_sha256="f" * 64)
        self.assertEqual((path.read_bytes(), self.background_bytes(config, event["session_id"])), before)
        result = registry_runtime.recover_session(config, event,
            expected_state_sha256=hashlib.sha256(before[0]).hexdigest())
        self.assertEqual(result["outcome"], "rebound")
        current = json.loads(path.read_bytes())
        self.assertEqual(current["turns"], main["turns"])
        self.assertEqual(current["context_epoch"], main["context_epoch"])
        self.assertEqual(current["registry_workspace"], str(self.root))
        self.assertEqual(self.background_bytes(config, event["session_id"]), before[1])

    def test_native_existing_matching_binding_gains_workspace_without_pruning(self):
        config = self.load()
        event = {"cwd": str(self.root), "session_id": "legacy-matching"}
        registry_runtime.admit_session(config, event)
        path = hooks._state_path(config["state_dir"], event["session_id"])
        old = json.loads(path.read_bytes())
        old.pop("registry_workspace")
        old["turns"] = {"retained": {"at": 0, "checkpoint": {"outcome": "none", "ids": []}}}
        path.write_text(json.dumps(old))
        self.assertEqual(registry_runtime.admit_session(config, event)["outcome"], "workspace_bound")
        self.assertEqual(json.loads(path.read_bytes()), {**old, "registry_workspace": str(self.root)})

    def test_native_recovery_never_changes_known_workspace_or_corrupt_reader(self):
        config, event, path, database = self.recovery_fixture()
        main = json.loads(path.read_bytes())
        main["registry_workspace"] = str(self.root / "different-workspace")
        path.write_text(json.dumps(main))
        before = path.read_bytes()
        with self.assertRaisesRegex(registry_runtime.SessionAdmissionError, "different workspace"):
            registry_runtime.recover_session(config, event, expected_state_sha256=hashlib.sha256(before).hexdigest())
        self.assertEqual(path.read_bytes(), before)
        main["registry_workspace"] = str(self.root)
        path.write_text(json.dumps(main))
        with background_state.transaction(config, event["session_id"]) as store:
            reader = store.load_reader()
            reader.pop("generation")
            store.save_reader(reader)
        before = path.read_bytes(), self.background_bytes(config, event["session_id"])
        with self.assertRaisesRegex(registry_runtime.SessionAdmissionError, "retained session state"):
            registry_runtime.admit_session(config, event)
        self.assertEqual((path.read_bytes(), self.background_bytes(config, event["session_id"])), before)

    def test_native_rebind_refuses_missing_database_or_torn_markers_without_reset(self):
        config, event, path, database = self.recovery_fixture()
        selected = background_state.paths(config, event["session_id"])
        original = self.background_bytes(config, event["session_id"])
        for missing in (database, selected.reader, selected.recording):
            with self.subTest(missing=missing.name):
                missing.unlink()
                before = path.read_bytes(), self.background_bytes(config, event["session_id"])
                with self.assertRaisesRegex(registry_runtime.SessionAdmissionError, "retained session state"):
                    registry_runtime.admit_session(config, event)
                self.assertEqual((path.read_bytes(), self.background_bytes(config, event["session_id"])), before)
                missing.write_bytes(original[str(missing)])
        changed = json.loads(selected.recording.read_bytes())
        changed["identity"] = "f" * 32
        selected.recording.write_text(json.dumps(changed))
        before = path.read_bytes(), self.background_bytes(config, event["session_id"])
        with self.assertRaisesRegex(registry_runtime.SessionAdmissionError, "retained session state"):
            registry_runtime.admit_session(config, event)
        self.assertEqual((path.read_bytes(), self.background_bytes(config, event["session_id"])), before)

    def test_native_rebind_preserves_future_sqlite_fields_rows_and_tables(self):
        config, event, path, database = self.recovery_fixture()
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("ALTER TABLE control ADD COLUMN future_annotation TEXT")
            connection.execute("UPDATE control SET future_annotation='retained' WHERE kind='reader'")
            connection.execute("INSERT INTO control(kind,payload_version,payload) VALUES('future',42,'{}')")
            connection.execute("CREATE TABLE future_state(key TEXT PRIMARY KEY, payload BLOB)")
            connection.execute("INSERT INTO future_state VALUES('retained',X'0001FF')")
        before = self.background_bytes(config, event["session_id"])
        self.assertEqual(registry_runtime.admit_session(config, event)["outcome"], "rebound")
        self.assertEqual(self.background_bytes(config, event["session_id"]), before)

    def test_native_rebind_refuses_unknown_sqlite_format_without_rewriting_it(self):
        config, event, path, database = self.recovery_fixture()
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("UPDATE meta SET schema='mneme.background-session.future'")
        before = path.read_bytes(), self.background_bytes(config, event["session_id"])
        with self.assertRaisesRegex(registry_runtime.SessionAdmissionError, "retained session state"):
            registry_runtime.admit_session(config, event)
        self.assertEqual((path.read_bytes(), self.background_bytes(config, event["session_id"])), before)

    def test_native_recovery_warning_is_specific_and_never_emitted_on_tool_boundaries(self):
        config, event, path, database = self.recovery_fixture()
        main = json.loads(path.read_bytes())
        main.pop("registry_workspace")
        path.write_text(json.dumps(main))
        with patch("hooks._handle_async") as lifecycle:
            result = hooks.handle_event(event, config)
            self.assertIn("verified workspace binding", result["systemMessage"])
            self.assertEqual(hooks.handle_event({**event, "hook_event_name": "PostToolUse"}, config), {})
            lifecycle.assert_not_called()

    def test_late_old_reader_callback_cannot_spawn_after_main_rebind(self):
        import host_files
        import reader_worker
        from types import SimpleNamespace
        old = self.load()
        event = {"hook_event_name": "UserPromptSubmit", "cwd": str(self.root),
                 "session_id": "late-reader", "turn_id": "turn-one",
                 "prompt": "Inspect the requested implementation and its regressions."}
        registry_runtime.admit_session(old, event)
        self.assertEqual(reader_worker.notice(old, event, True)["outcome"], "queued")
        original_lock = host_files.lock_file_bounded
        rebound = []
        def rebind_before_reader_lock(stream, **kwargs):
            if not rebound:
                rebound.append(None)  # Prevent recursion through recovery's reader lock.
                raw = copy.deepcopy(self.raw_snapshot)
                raw["digest"] = "c" * 64
                self.selected = registry.NativeSelection(raw, self.value["memory_config"], self.value["native_cli"], str(self.root))
                fresh = self.load()
                rebound[0] = fresh
                self.assertEqual(registry_runtime.admit_session(fresh, event)["outcome"], "rebound")
            return original_lock(stream, **kwargs)
        with patch("reader_worker.host_files.lock_file_bounded", side_effect=rebind_before_reader_lock), \
             patch("recording_jobs.has_work", return_value=False), \
             patch("reader_worker.host_process.spawn", return_value=SimpleNamespace(pid=987654)) as spawn:
            self.assertEqual(reader_worker.background(old, event)["outcome"], "busy_or_not_ready")
        spawn.assert_not_called()
        fresh = rebound[0]
        main = json.loads(hooks._state_path(fresh["state_dir"], event["session_id"]).read_bytes())
        self.assertEqual(main["registry_binding"]["selection"], "c" * 64)
        # Old paid results may still settle; ordinary stale callbacks may not.
        self.assertFalse(reader_worker._state(old, event["session_id"], lambda data: (None, False))[0])
        self.assertTrue(reader_worker._state(old, event["session_id"], lambda data: (None, False), allow_stale=True)[0])
        self.assertTrue(reader_worker._state(fresh, event["session_id"], lambda data: (None, False))[0])

    def test_native_target_rejection_precedes_state_admission(self):
        logical = Path(self.value["memory_config"])
        logical.symlink_to(self.root / "absent.toml")
        with patch("store_registry.native_select", side_effect=ValueError("native configuration refused")) as select:
            with self.assertRaisesRegex(hooks.HookError, "Run mnemed config inspect"):
                self.load()
        select.assert_called_once()
        self.assertEqual(select.call_args.args[0], str(logical))
        self.assertFalse((self.root / "state").exists())

    def test_tool_selectors_allow_symlinks_but_state_and_auth_do_not(self):
        target = self.root / "target"
        target.write_text("fixture")
        linked = self.root / "linked"
        linked.symlink_to(target)
        for field in ("state_dir", "reader_auth"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "symlink"):
                registry_runtime.validate_native_static({**self.value, field: str(linked)})
        for field in ("native_cli", "reader_codex"):
            self.assertEqual(registry_runtime.validate_native_static({**self.value, field: str(linked)})[field], str(linked))

    def test_native_memory_path_rejects_nonabsolute_unbounded_and_ambiguous_strings(self):
        for value in (None, True, "relative.toml", "/tmp/../memory.toml", "/tmp//memory.toml",
                      "//host/memory.toml", "/tmp/memory.toml\x00", "/" + "a" * 4096):
            with self.subTest(value=value), self.assertRaises(ValueError):
                registry_runtime.validate_native_static({**self.value, "memory_config": value})

    def test_background_off_keeps_core_and_manual_grants(self):
        self.selected = registry.NativeSelection(snapshot(self.root, background=False), self.value["memory_config"], self.value["native_cli"])
        config = self.load()
        self.assertEqual((config["recall_mode"], config["recording_mode"]), ("off", "off"))
        self.assertEqual([store.name for store in self.selected.core], ["named"])
        self.assertEqual([store.name for store in self.selected.readable], ["named"])
        self.assertTrue(self.selected.snapshot["active"][0]["eligible"]["write"])
        event = {"hook_event_name": "UserPromptSubmit", "cwd": str(self.root), "session_id": "session-1",
                 "turn_id": "turn-1", "prompt": "A substantive request that should not start automatic work"}
        with patch("hooks._reader_worker") as worker:
            self.assertEqual(hooks.handle_event(event, config), {})
            worker.assert_not_called()

    def test_independent_background_read_record_selection(self):
        for recall, record in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(recall=recall, record=record):
                self.selected = registry.NativeSelection(snapshot(self.root, recall=recall, record=record), self.value["memory_config"], self.value["native_cli"])
                config = self.load()
                self.assertEqual(config["recall_mode"] == "automatic", recall)
                self.assertEqual(config["recording_mode"] == "automatic", record)
                self.assertEqual(bool(self.selected.recallable), recall)
                self.assertEqual(bool(self.selected.recordable), record)
                self.assertTrue(self.selected.core)

    def test_worker_argv_preserves_native_cwd_without_legacy_binding(self):
        import reader_worker
        from types import SimpleNamespace
        for recall, record, maintenance in ((True, False, False), (False, True, False), (False, False, True)):
            with self.subTest(recall=recall, record=record, maintenance=maintenance):
                self.selected = registry.NativeSelection(snapshot(self.root, recall=recall, record=record, maintenance=maintenance),
                                                        self.value["memory_config"], self.value["native_cli"])
                self.value["state_dir"] = str(self.root / f"state-{recall}-{record}-{maintenance}")
                self.write()
                config = self.load()
                event = {"hook_event_name": "UserPromptSubmit", "cwd": str(self.root), "session_id": "session-1",
                         "turn_id": "turn-1", "prompt": "Substantive prompt for independently selected native background roles"}
                outcome = reader_worker.notice(config, event, True)
                self.assertEqual(outcome["outcome"], "queued" if recall else "skipped")
                with patch("recording_jobs.has_work", return_value=record), \
                     patch("reader_worker.host_process.spawn", return_value=SimpleNamespace(pid=987654)) as spawn, \
                     patch("reader_worker.host_process.spawned_identity", return_value="synthetic-process"):
                    self.assertEqual(reader_worker.background(config, event)["outcome"], "launched")
                argv = spawn.call_args.args[0]
                self.assertNotIn("--workspace-binding", argv)
                self.assertEqual(argv[argv.index("--selection-cwd")+1], str(self.root))
                self.assertEqual(config["_background_maintenance"], maintenance)

    def test_known_optional_owner_failure_keeps_later_task_recall(self):
        import registry_reader
        from mcp_client import McpProtocolError
        from librarian_policy import LibrarianBudget
        Path(self.value["memory_config"]).write_text("schema='mneme.config.v1'\n")
        value = copy.deepcopy(self.raw_snapshot)
        value["active"] = [copy.deepcopy(value["active"][0]) for _ in range(2)]
        for row, name, owner in zip(value["active"], ("optionaldown", "healthy"), (DB, OTHER)):
            row["name"], row["store"]["id"] = name, owner
        self.selected = registry.NativeSelection(value, self.value["memory_config"], self.value["native_cli"])
        budget = LibrarianBudget()
        for mode in ("known", "unknown", "over_budget"):
            with self.subTest(mode=mode):
                config = self.load()
                calls, failed_cost = [], []
                def bridge(binary, argv, request, **kwargs):
                    name = argv[argv.index("--store")+1]
                    native_limit = int(argv[argv.index("--max-native-bytes")+1])
                    calls.append((name, request["tool"], native_limit + kwargs["limit"]))
                    if name == "optionaldown" and mode == "unknown":
                        raise McpProtocolError("failed response has unknown accounting")
                    envelope = {"schema": "mneme.config-call.v1", "selection_digest": self.selected.digest,
                                "store": name, "work": {"decoded_bytes": 11}}
                    if name == "optionaldown":
                        if mode == "over_budget": envelope["work"]["decoded_bytes"] = budget.native_read_bytes
                        envelope.update(ok=False, error={"kind": "native", "message": "owner unavailable"})
                        failed_cost.append(envelope["work"]["decoded_bytes"] + len(json.dumps(envelope, ensure_ascii=False).encode()))
                        return envelope
                    result = ([{"db": "project", "name": "project", "state": "open", "db_id": OTHER}]
                              if request["tool"] == "databases" else
                              {"schema": "mneme.context.v6", "core": [], "primary": [], "expansions": [], "episodes": [],
                               "observation": {"schema": 1, "learning": "disabled", "cards": []}})
                    return {**envelope, "ok": True, "result": result}
                runtime = MagicMock()
                with patch("store_registry.native_bridge", side_effect=bridge):
                    result = registry_reader.execute(config, "Investigate the requested design evidence", runtime,
                                                     lambda: True, set())
                runtime.select.assert_not_called()
                coverage, work = result["read_coverage"], result["selection"]["native_work"]
                if mode == "known":
                    self.assertEqual(coverage, {"selected": 2, "attempted": 2, "unavailable": 1,
                                                "budget_omitted": 0, "complete": False})
                    self.assertTrue(any(name == "healthy" and tool == "recall_context" for name, tool, _ in calls))
                    healthy_room = next(room for name, tool, room in calls if name == "healthy" and tool == "databases")
                    self.assertEqual(healthy_room, budget.native_read_bytes - failed_cost[0])
                    self.assertIsInstance(work["decoded_bytes"], int)
                    self.assertFalse(work["read_allowance_exhausted"])
                else:
                    self.assertFalse(any(name == "healthy" for name, _, _ in calls))
                    self.assertEqual(coverage["budget_omitted"], 1)
                    self.assertTrue(work["read_allowance_exhausted"])
                    self.assertIsNone(work["decoded_bytes"]) if mode == "unknown" else self.assertGreaterEqual(work["decoded_bytes"], budget.native_read_bytes)

    def test_multiowner_identity_matches_exact_selected_row(self):
        store = self.selected.named("named")
        policy = TargetPolicy.from_selected(store, self.selected)
        selected = {"db": "project", "name": "project", "state": "open", "db_id": DB}
        other = {"db": "user", "name": "user", "state": "open", "db_id": OTHER}
        self.assertEqual(policy.catalog_identity([other, selected]), DB)
        for rows in ([other], [selected, selected], [other, {**selected, "db_id": OTHER}],
                     [other, {**selected, "name": "wrong"}], [other, {**selected, "state": "closed"}]):
            with self.assertRaises(ValueError): policy.catalog_identity(rows)
        _, service = policy_for(Path(store.service_config), self.root, policy)
        self.assertEqual(service.database_name, "project")
        self.assertEqual(service.native_client(operation="core").operation, "core")

    def test_snapshot_change_refuses_without_rebinding_session_ledger(self):
        config = self.load()
        event = {"cwd": str(self.root), "session_id": "session-1"}
        registry_runtime.admit_session(config, event)
        original = hooks._state_path(self.root / "state", "session-1").read_bytes()
        changed = copy.deepcopy(self.raw_snapshot)
        changed["digest"] = "c" * 64
        self.selected = registry.NativeSelection(changed, self.value["memory_config"], self.value["native_cli"])
        with self.assertRaises(ValueError): registry_runtime.selection(config)
        self.assertEqual(hooks._state_path(self.root / "state", "session-1").read_bytes(), original)

    def test_nearest_machine_adapter_keeps_old_ledger_and_reader_pin(self):
        outer = {"root": str(self.root), "state_dir": str(self.root / "old-state"),
                 "reader_codex": str(Path(sys.executable).resolve()), "reader_codex_sha256": "d" * 64}
        self.value["workspace_adapters"] = [outer]
        self.write()
        config = self.load()
        self.assertEqual(config["state_dir"], self.root / "old-state")
        self.assertEqual(config["reader_codex_sha256"], "d" * 64)
        self.assertEqual(config["frozen_selection"]["digest"], self.raw_snapshot["digest"])

    def test_actual_project_keeps_existing_background_instruction_file(self):
        import registry_recording
        from recording_jobs import project_focus_witness
        value = copy.deepcopy(self.raw_snapshot)
        value["project"] = {"configured": True, "root": str(self.root), "overlay": None}
        value["active"][0]["store"]["active"] = {"workspace": "project", "roots": [str(self.root)]}
        self.selected = registry.NativeSelection(value, self.value["memory_config"], self.value["native_cli"])
        store = self.selected.named("named")
        self.assertEqual(store.workspace_root, str(self.root))
        directory = self.root / ".mneme"
        directory.mkdir()
        file = directory / "hippocampus.md"
        original = "# Capture instructions\n\nKeep scoped facts and do not claim cached reads are live.\n"
        file.write_text(original)
        focus, witness = project_focus_witness(store.workspace_root)
        acquisition = registry_recording.Acquisition(self.selected, (store,), [], 0, 10, {}, {},
                                                     {store.name: {"text": focus, **witness}})
        offered = acquisition.scope_options["selected_stores"][0]
        self.assertEqual(offered["project_focus"], focus)
        _, _, frozen = registry_recording.freeze_destination(acquisition, store.name, seconds=10)
        self.assertEqual(frozen["project_focus_witness"], witness)
        self.assertEqual(file.read_text(), original)
        # An ordinary global connection is not made a project instruction role
        # merely because it is active inside the project boundary.
        value["active"][0]["store"]["active"]["workspace"] = "any"
        any_store = registry.NativeSelection(value, self.value["memory_config"], self.value["native_cli"]).named("named")
        self.assertIsNone(any_store.workspace_root)

    def test_startup_core_does_not_fetch_or_render_guidance(self):
        import core_hook
        import time
        value = copy.deepcopy(self.raw_snapshot)
        value["active"][0]["store"]["guidance"] = {"tag_guide": {"id": OTHER, "content": "summary"}}
        self.selected = registry.NativeSelection(value, self.value["memory_config"], self.value["native_cli"])
        calls = []
        class Client:
            timeout = 3
            def connect(self): pass
            def close(self): pass
            def call_tool(self, name, args):
                calls.append((name, args))
                if name == "databases":
                    return [{"db": "project", "name": "project", "db_id": DB, "state": "open"}]
                if name == "core": return {"nodes": [], "total": 0, "truncated": False}
                raise AssertionError("unexpected foreground guide read")
        with patch("store_registry.NativeService.native_client", return_value=Client()), \
             patch("memory._core_response", side_effect=lambda value, **_: value), \
             patch("guidance.collect_guidance") as guide:
            section = core_hook._collect_registry_scope(self.selected, self.selected.named("named"),
                                                        time.monotonic()+3, core_hook.MAX_SCOPE_BYTES,
                                                        shared_work={"bytes": 0, "limit": 128*1024})
        guide.assert_not_called()
        self.assertEqual([name for name, _ in calls], ["databases", "core"])
        self.assertEqual(set(section), {"scope", "db", "outcome", "cards", "total"})
        self.assertNotIn("guidance", json.dumps(core_hook._registry_context(self.selected, [section])))

    def test_generated_adapter_cannot_add_another_human_policy(self):
        for key in ("recording_mode", "read", "store_registry", "purpose", "global_preferences"):
            with self.subTest(key=key):
                with self.assertRaises(ValueError): registry_runtime.validate_native_static({**self.value, key: True})

    def test_duplicate_owner_snapshot_is_invalid(self):
        value = copy.deepcopy(self.raw_snapshot)
        value["active"].append({**value["active"][0], "name": "another"})
        with self.assertRaises(ValueError): registry.NativeSelection(value, self.value["memory_config"], self.value["native_cli"])


class NativeDiscoveryReplayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.config = str(self.root / "memory.toml")
        self.binary = str(self.root / "mnemed")
        Path(self.binary).write_bytes(b"native selection identity witness")
        Path(self.binary).chmod(0o700)
        self.pin = registry.native_binary_identity(self.binary)
        self.value = snapshot(self.root)
        self.value["discovery"] = {
            "binding": {"path": str(self.root / "discovery-receipt.json"), "sha256": "c" * 64},
            "boundary_sha256": "d" * 64,
        }

    def selected(self, value=None):
        return registry.NativeSelection(self.value if value is None else value, self.config,
                                        self.binary, str(self.root), self.pin)

    def select_arguments(self, digest=None):
        arguments = ["select", "--config", self.config, "--cwd", str(self.root)]
        if digest is not None:
            arguments.extend(["--expected-selection-digest", digest])
        return arguments

    def test_discovery_frozen_replay_requests_exact_selection_without_plain_retry(self):
        selected = self.selected()
        frozen = copy.deepcopy(selected.to_dict())
        for route in ("revalidate", "from_dict"):
            with self.subTest(route=route), \
                 patch("store_registry.native_select", wraps=registry.native_select) as select, \
                 patch("store_registry.native_bridge", return_value=copy.deepcopy(self.value)) as bridge:
                current = (selected.revalidate(operation="read", store_name="named")
                           if route == "revalidate" else registry.NativeSelection.from_dict(frozen))
                self.assertEqual(current.to_dict(), frozen)
                select.assert_called_once_with(self.config, self.binary, str(self.root),
                                               expected_selection_digest=selected.digest)
                bridge.assert_called_once()
                self.assertEqual(bridge.call_args.args,
                                 (self.binary, self.select_arguments(selected.digest)))
                self.assertEqual(bridge.call_args.kwargs["timeout"], 3)
        self.assertEqual(selected.to_dict(), frozen)

    def test_native_receipt_refusal_propagates_without_refresh_or_fallback(self):
        selected = self.selected()
        frozen = copy.deepcopy(selected.to_dict())
        for cause in ("missing", "stale", "malformed"):
            for route in ("revalidate", "from_dict"):
                refusal = ValueError(f"native configuration refused: {cause} discovery receipt")
                with self.subTest(cause=cause, route=route), \
                     patch("store_registry.native_bridge", side_effect=[refusal, self.value]) as bridge:
                    with self.assertRaises(ValueError) as caught:
                        if route == "revalidate":
                            selected.revalidate(operation="record", store_name="named")
                        else:
                            registry.NativeSelection.from_dict(frozen)
                    self.assertIs(caught.exception, refusal)
                    bridge.assert_called_once()
                    self.assertEqual(bridge.call_args.args,
                                     (self.binary, self.select_arguments(selected.digest)))
        self.assertEqual(selected.to_dict(), frozen)

    def test_no_discovery_frozen_replay_is_offline_too(self):
        value = copy.deepcopy(self.value)
        del value["discovery"]
        selected = self.selected(value)
        for route in ("revalidate", "from_dict"):
            with self.subTest(route=route), \
                 patch("store_registry.native_select", wraps=registry.native_select) as select, \
                 patch("store_registry.native_bridge", return_value=value) as bridge:
                current = (selected.revalidate() if route == "revalidate"
                           else registry.NativeSelection.from_dict(selected.to_dict()))
                self.assertEqual(current.to_dict(), selected.to_dict())
                select.assert_called_once_with(self.config, self.binary, str(self.root),
                                               expected_selection_digest=selected.digest)
                bridge.assert_called_once_with(self.binary, self.select_arguments(selected.digest), timeout=3)

    def test_frozen_discovery_reply_cannot_change_snapshot_even_with_same_digest(self):
        selected = self.selected()
        changes = [
            {"binding": {**self.value["discovery"]["binding"], "sha256": "e" * 64}},
            {"boundary_sha256": "e" * 64},
        ]
        for change in changes:
            value = copy.deepcopy(self.value)
            value["discovery"].update(change)
            with self.subTest(change=change), \
                 patch("store_registry.native_bridge", return_value=value) as bridge:
                with self.assertRaisesRegex(ValueError, "configuration changed"):
                    selected.revalidate()
                bridge.assert_called_once()
                self.assertEqual(bridge.call_args.args,
                                 (self.binary, self.select_arguments(selected.digest)))

    def test_native_frozen_selection_preserves_explicit_timeout(self):
        with patch("store_registry.native_bridge", return_value=self.value) as bridge:
            selected = registry.native_select(self.config, self.binary, str(self.root),
                                              expected_selection_digest=self.value["digest"], timeout=.25)
        self.assertEqual(selected.snapshot, self.value)
        bridge.assert_called_once_with(self.binary, self.select_arguments(self.value["digest"]), timeout=.25)

    def test_native_acquisition_gets_clipped_process_local_deadline_hint(self):
        import os
        process, pipe = MagicMock(), MagicMock()
        process.returncode = 0
        pipe.read.side_effect = [json.dumps(self.value).encode(), b""]
        with patch.dict(os.environ, {"MNEME_DISCOVERY_TIMEOUT_MS": "30000"}), \
             patch("store_registry.time.monotonic", return_value=100), \
             patch("host_process.spawn", return_value=process) as spawn, \
             patch("host_process.BoundedPipe", return_value=pipe), \
             patch("store_registry._NativeStderrCapture"), \
             patch("host_process.terminate_tree"):
            with registry.native_selection_budget(.5), registry.native_subprocess_group():
                registry.native_bridge(self.binary, self.select_arguments(), timeout=15)
            self.assertEqual(spawn.call_args.kwargs["env"]["MNEME_DISCOVERY_TIMEOUT_MS"], "450")
            self.assertEqual(os.environ["MNEME_DISCOVERY_TIMEOUT_MS"], "30000")
            self.assertFalse(spawn.call_args.kwargs["tree"])
            self.assertEqual(pipe.read.call_args.args[1], 100.5)

    def test_nested_selection_budget_cannot_extend_or_restart_expired_work(self):
        selected = self.selected()
        with patch("store_registry.time.monotonic", return_value=100) as clock, \
             patch("store_registry.native_bridge", return_value=self.value) as bridge:
            with registry.native_selection_budget(5):
                registry.native_select(self.config, self.binary, str(self.root))
                clock.return_value = 101
                with registry.native_selection_budget(15):
                    selected.revalidate()
                    clock.return_value = 104
                    registry.native_select(self.config, self.binary, str(self.root))
                    clock.return_value = 105
                    with self.assertRaisesRegex(ValueError, "deadline exhausted"):
                        selected.revalidate()
                    self.assertEqual(bridge.call_count, 3)
                with self.assertRaisesRegex(ValueError, "deadline exhausted"):
                    registry.native_select(self.config, self.binary, str(self.root))
                self.assertEqual(bridge.call_count, 3)
            # Leaving the owning operation restores the caller's prior context,
            # not the shorter nested budget or an exhausted global deadline.
            registry.native_select(self.config, self.binary, str(self.root))
        self.assertEqual([call.kwargs["timeout"] for call in bridge.call_args_list], [5, 3, 1, 15])

    def test_malformed_optional_discovery_snapshot_is_not_legacy_selection(self):
        discovery = self.value["discovery"]
        invalid = [None, False, [], {},
                   {**discovery, "binding": None},
                   {**discovery, "binding": {**discovery["binding"], "path": "relative.json"}},
                   {**discovery, "binding": {**discovery["binding"], "sha256": "not-a-hash"}},
                   {**discovery, "boundary_sha256": "not-a-hash"},
                   {**discovery, "report": []}]
        for changed in invalid:
            with self.subTest(discovery=changed), patch("store_registry.native_bridge") as bridge:
                with self.assertRaises(ValueError):
                    self.selected({**self.value, "discovery": changed})
                bridge.assert_not_called()


class NativeCoreWireTests(unittest.TestCase):
    def discovered(self, *, empty=False):
        value = snapshot(Path("/tmp"))
        value["discovery"] = {"binding": {"path": "/tmp/discovery-receipt.json", "sha256": "b" * 64},
                              "boundary_sha256": "c" * 64}
        if empty:
            value.update(active=[], stores=[], read_default=None)
        return registry.NativeSelection(value, "/tmp/memory.toml", "/tmp/mnemed")

    def test_core_invalid_deadline_refuses_before_initial_selection(self):
        import core_hook
        import io
        from types import SimpleNamespace
        event = {"hook_event_name": "SessionStart", "source": "startup", "cwd": "/tmp"}
        with patch("core_hook.sys.stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(event).encode()))), \
             patch("core_hook._hook_config") as load, patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(core_hook.main(["--hook-config", "/tmp/hooks.json", "--timeout", "13"]), 0)
        load.assert_not_called()

    def test_discovery_core_child_receives_only_compact_offline_witness(self):
        import core_hook
        import io
        from types import SimpleNamespace
        selected = self.discovered()
        calls = []
        section = {"scope": "named", "db": "project", "outcome": "empty", "cards": [], "total": 0}

        def child(command, input, timeout):
            self.assertEqual(command[-1:], ["--collect-registry"])
            witness = json.loads(input)["selection"]
            self.assertEqual(set(witness), {"schema", "config_path", "native_cli", "cwd", "digest", "binary_pin"})
            self.assertNotIn(b"discovery-receipt", input)
            with patch("core_hook.sys.stdin", SimpleNamespace(buffer=io.BytesIO(input))), \
                 patch("store_registry.native_select", return_value=selected) as replay, \
                 patch("core_hook._collect_registry_scope", return_value=section), \
                 patch("builtins.print", side_effect=lambda line, **_: calls.append(line)):
                self.assertEqual(core_hook.main(command[-1:]), 0)
                replay.assert_called_once_with(Path(selected.registry_path), selected.native_cli, Path(selected.cwd),
                                              expected_selection_digest=selected.digest)
            return ("\n".join(calls) + "\n").encode()

        with patch("core_hook._run_registry_collector", side_effect=child):
            self.assertEqual(core_hook.collect_registry_core(selected), [section])

    def test_discovery_child_refusal_has_no_plain_retry_or_owner_read(self):
        import core_hook
        import io
        from types import SimpleNamespace
        selected = self.discovered()
        witness = {"schema": "mneme.native-core-selection.v1", "config_path": selected.registry_path,
                   "native_cli": selected.native_cli, "cwd": selected.cwd,
                   "digest": selected.digest, "binary_pin": selected.binary_pin}
        for cause in ("missing", "malformed", "stale"):
            request = json.dumps({"selection": witness, "timeout": 2}).encode()
            with self.subTest(cause=cause), \
                 patch("core_hook.sys.stdin", SimpleNamespace(buffer=io.BytesIO(request))), \
                 patch("store_registry.native_select", side_effect=ValueError(cause)) as replay, \
                 patch("core_hook._collect_registry_scope") as read:
                self.assertEqual(core_hook._registry_child_main(), 1)
                replay.assert_called_once_with(Path(selected.registry_path), selected.native_cli, Path(selected.cwd),
                                              expected_selection_digest=selected.digest)
                read.assert_not_called()
        with patch("core_hook._run_registry_collector", return_value=b""):
            section, = core_hook.collect_registry_core(selected)
        self.assertEqual((section["outcome"], section["total"]), ("unavailable", None))

    def test_discovery_child_cannot_accept_a_full_snapshot(self):
        import core_hook
        import io
        from types import SimpleNamespace
        request = json.dumps({"selection": self.discovered().to_dict(), "timeout": 2}).encode()
        with patch("core_hook.sys.stdin", SimpleNamespace(buffer=io.BytesIO(request))), \
             patch("store_registry.native_select") as replay, \
             patch("core_hook._collect_registry_scope") as read:
            self.assertEqual(core_hook._registry_child_main(), 1)
            replay.assert_not_called()
            read.assert_not_called()

    def test_discovery_without_default_or_active_store_is_not_empty_memory(self):
        import core_hook
        selected = self.discovered(empty=True)
        text = core_hook._registry_context(selected, [])["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Missing or unavailable publishers do not mean empty memory", text)
        self.assertIn("no memory content was read", text)
        self.assertNotIn("no memory service was contacted", text)

    def test_core_collection_uses_only_remaining_selection_deadline(self):
        import core_hook
        from types import SimpleNamespace
        selected = self.discovered()
        clock = [0.0]
        def revalidate(*args, **kwargs):
            clock[0] += .4
            return selected
        with patch("store_registry.time.monotonic", side_effect=lambda: clock[0]), \
             patch("store_registry.revalidate", side_effect=revalidate), \
             patch("core_hook._run_registry_collector", return_value=b"") as run:
            core_hook.handle_selection({"hook_event_name": "SessionStart", "source": "startup", "cwd": "/tmp"},
                                       selected, timeout=1)
        self.assertAlmostEqual(run.call_args.args[2], .6)
        self.assertAlmostEqual(json.loads(run.call_args.args[1])["timeout"], .6)

    def test_large_native_snapshot_uses_small_frozen_core_reference(self):
        import core_hook
        from types import SimpleNamespace
        value = snapshot(Path("/tmp"))
        value["config"]["padding"] = "x" * (core_hook.MAX_REGISTRY_REQUEST + 1)
        selected = registry.NativeSelection(value, "/tmp/memory.toml", "/tmp/mnemed")
        section = {"scope": "named", "db": "project", "outcome": "empty", "cards": [], "total": 0}
        with patch("core_hook._run_registry_collector", return_value=(json.dumps(section)+"\n").encode()) as run:
            self.assertEqual(core_hook.collect_registry_core(selected), [section])
        payload = run.call_args.args[1]
        self.assertLess(len(payload), core_hook.MAX_REGISTRY_REQUEST)
        witness = json.loads(payload)["selection"]
        self.assertEqual(witness["digest"], selected.digest)
        self.assertNotIn("snapshot", witness)
        self.assertNotIn("--frozen-discovery", run.call_args.args[0])

    def test_native_core_one_cooldown_revalidates_charges_and_keeps_owner_deadline(self):
        import core_hook
        value = snapshot(Path("/tmp"))
        value["active"][0]["store"]["delivery"] = {"contradiction_notice": True}
        selected = registry.NativeSelection(value, "/tmp/memory.toml", "/tmp/mnemed")
        refusal = 'remote MCP tool failed: cold work is rate limited; retry "core" in 799 ms'
        for case in ("once", "twice", "revoked", "rebound", "unknown", "exhausted", "deadline",
                     "busy", "text only", "boolean", "zero", "out of range", "catalog", "wrong kind"):
            with self.subTest(case=case):
                clock, calls, sleeps = [0.0], [], []
                shared = {"bytes": 0, "limit": 128 * 1024}
                used = 0
                deadline = .8 if case == "deadline" else 3.0
                def sleep(delay):
                    sleeps.append(delay)
                    clock[0] += delay
                def reselect(*args, **kwargs):
                    if sleeps and case == "revoked":
                        raise ValueError("selection revoked")
                    return selected
                def bridge(binary, argv, request, *, timeout, limit):
                    nonlocal used
                    self.assertLessEqual(timeout, deadline - clock[0])
                    native_limit = int(argv[argv.index("--max-native-bytes")+1])
                    self.assertEqual(native_limit + limit, shared["limit"] - used)
                    self.assertLessEqual(native_limit, limit)
                    self.assertEqual(argv[argv.index("--expected-selection-digest")+1], selected.digest)
                    self.assertEqual(argv[argv.index("--operation")+1], "core")
                    self.assertIn("--canonical-only", argv)
                    calls.append(request["tool"])
                    env = {"schema": "mneme.config-call.v1", "selection_digest": selected.digest,
                           "store": "named", "work": {"decoded_bytes": 100}}
                    if case == "catalog" or (request["tool"] == "core" and (not sleeps or case == "twice")):
                        message = refusal if case == "text only" else "owner declined core"
                        error = {"kind": "tool" if case == "wrong kind" else "native", "message": message}
                        if case not in ("busy", "text only"):
                            error["core_retry_after_ms"] = {"boolean": True, "zero": 0, "out of range": 1001}.get(case, 800)
                        env.update(ok=False, error=error)
                        if case == "unknown":
                            env.pop("work")
                            return env
                        if case == "exhausted":
                            env["work"]["decoded_bytes"] = shared["limit"]
                    elif request["tool"] == "databases":
                        owner = OTHER if sleeps and case == "rebound" else DB
                        env.update(ok=True, result=[{"db": "project", "name": "project", "db_id": owner, "state": "open"}])
                    else:
                        self.assertEqual(request["arguments"], {"db": "project", "max_body_bytes": 8192, "expected_db_id": DB})
                        env.update(ok=True, result={"nodes": [], "total": 0, "truncated": False, "nodes_truncated": False,
                                                    "bodies_truncated": False, "body_bytes_limit": 131072})
                    used += env["work"]["decoded_bytes"] + len(json.dumps(env, ensure_ascii=False).encode())
                    return env
                with patch("store_registry.native_select", side_effect=reselect), \
                     patch("store_registry.native_bridge", side_effect=bridge), \
                     patch("core_hook.time.monotonic", side_effect=lambda: clock[0]), \
                     patch("core_hook.time.sleep", side_effect=sleep), \
                     patch("hooks.claim_contradiction_notice", return_value=True) as notice:
                    try:
                        section = core_hook._collect_registry_scope(selected, selected.core[0], deadline,
                            core_hook.MAX_SCOPE_BYTES, shared_work=shared, notice_state={"state_dir": "/tmp", "session_id": "s"})
                    except ValueError:
                        self.assertIn(case, ("revoked", "rebound", "unknown", "exhausted"))
                        section = core_hook._unavailable(core_hook._registry_target(selected.core[0]))
                self.assertEqual(section["outcome"], "empty" if case == "once" else "unavailable")
                self.assertEqual(sleeps, [.8] if case in ("once", "twice", "revoked", "rebound") else [])
                self.assertEqual(calls, ["databases"] if case == "catalog" else ["databases", "core"] +
                                 (["databases", "core"] if case in ("once", "twice") else ["databases"] if case == "rebound" else []))
                self.assertEqual(notice.call_count, int(case != "catalog"))
                self.assertEqual(shared["bytes"], used)
                self.assertEqual(bool(shared.get("unknown")), case == "unknown")

    def test_known_optional_owner_failure_does_not_poison_later_core(self):
        import core_hook
        import time
        from mcp_client import McpProtocolError
        value = snapshot(Path("/tmp"))
        value["active"] = [copy.deepcopy(value["active"][0]) for _ in range(3)]
        ids = [DB, "00000000000000000000000001", OTHER]
        for row, name, owner in zip(value["active"], ("first", "optionaldown", "second"), ids):
            row["name"], row["store"]["id"] = name, owner
        selected = registry.NativeSelection(value, "/tmp/memory.toml", "/tmp/mnemed")
        for mode in ("known", "unknown", "over_budget"):
            with self.subTest(mode=mode):
                clients, called = [], []
                shared = {"bytes": 0, "limit": 128*1024}
                def client_for(service, timeout=3, **kwargs):
                    client = registry.NativeClient(service.store, timeout=timeout, operation="core")
                    clients.append(client)
                    return client
                def bridge(binary, argv, request, **kwargs):
                    name = argv[argv.index("--store")+1]
                    native_limit = int(argv[argv.index("--max-native-bytes")+1])
                    called.append((name, request["tool"], native_limit + kwargs["limit"]))
                    if name == "optionaldown" and mode == "unknown":
                        raise McpProtocolError("native response accounting unavailable")
                    envelope = {"schema": "mneme.config-call.v1", "selection_digest": selected.digest,
                                "store": name, "work": {"decoded_bytes": 11}}
                    if name == "optionaldown":
                        if mode == "over_budget": envelope["work"]["decoded_bytes"] = shared["limit"]
                        return {**envelope, "ok": False, "error": {"kind": "native", "message": "owner unavailable"}}
                    store = selected.named(name)
                    result = ([{"db": "project", "name": "project", "state": "open", "db_id": store.db_id}]
                              if request["tool"] == "databases" else
                              {"nodes": [], "total": 0, "truncated": False, "nodes_truncated": False,
                               "bodies_truncated": False, "body_bytes_limit": 131072})
                    return {**envelope, "ok": True, "result": result}
                sections = []
                with patch("store_registry.native_select", return_value=selected), \
                     patch("store_registry.NativeService.native_client", autospec=True, side_effect=client_for), \
                     patch("store_registry.native_bridge", side_effect=bridge):
                    for store in selected.core:
                        try:
                            section = core_hook._collect_registry_scope(selected, store, time.monotonic()+3,
                                                                        core_hook.MAX_SCOPE_BYTES, shared_work=shared)
                        except ValueError:
                            section = core_hook._unavailable(core_hook._registry_target(store))
                        sections.append(section)
                if mode == "known":
                    self.assertEqual([section["outcome"] for section in sections], ["empty", "unavailable", "empty"])
                    self.assertFalse(shared.get("unknown", False))
                    self.assertEqual(shared["bytes"], sum(client.work_bytes for client in clients))
                    later = next(allowance for name, tool, allowance in called if name == "second" and tool == "databases")
                    self.assertEqual(later, shared["limit"] - sum(client.work_bytes for client in clients[:2]))
                else:
                    self.assertFalse(any(name == "second" for name, _, _ in called))
                    self.assertEqual(sections[-1]["outcome"], "unavailable")
                    self.assertTrue(shared.get("unknown") if mode == "unknown" else shared["bytes"] >= shared["limit"])

    def test_stale_compact_core_reference_makes_no_owner_contact(self):
        import core_hook
        import io
        from types import SimpleNamespace
        selected = registry.NativeSelection(snapshot(Path("/tmp")), "/tmp/memory.toml", "/tmp/mnemed")
        witness = {"schema": "mneme.native-core-selection.v1", "config_path": selected.registry_path,
                   "native_cli": selected.native_cli, "cwd": selected.cwd, "digest": "f"*64, "binary_pin": selected.binary_pin}
        request = {"selection": witness, "timeout": 2}
        with patch("core_hook.sys.stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(request).encode()))), \
             patch("store_registry.native_select", return_value=selected), \
             patch("core_hook._collect_registry_scope") as read:
            self.assertEqual(core_hook._registry_child_main(), 1)
            read.assert_not_called()


class NativeCallTests(unittest.TestCase):
    def setUp(self):
        self.selection = registry.NativeSelection(snapshot(Path("/tmp")), "/tmp/memory.toml", "/tmp/mnemed")
        self.client = self.selection.named("named").service().native_client(operation="record")

    def envelope(self, **fields):
        return {"schema": "mneme.config-call.v1", "selection_digest": self.selection.digest,
                "store": "named", "work": {"decoded_bytes": 19}, **fields}

    def test_bounded_native_budget_and_operation_are_forwarded(self):
        self.client.max_native_bytes = 1024
        response = self.envelope(ok=True, result={"answer": 1})
        with patch("store_registry.native_bridge", return_value=response) as bridge:
            self.assertEqual(self.client.call_tool("get", {"id": DB}), {"answer": 1})
        args = bridge.call_args.args[1]
        self.assertEqual(args[args.index("--operation")+1], "record")
        self.assertEqual(args[args.index("--max-native-bytes")+1], "1024")
        self.assertNotIn("limit", bridge.call_args.kwargs)
        measured = self.client.measured_size({})
        self.assertEqual(measured, 19 + len(json.dumps(response, ensure_ascii=False).encode()))
        self.assertEqual(self.client.measured_size({}), 0)

    def test_total_allowance_splits_native_and_bridge_room_before_work(self):
        self.client.max_total_bytes = 4097
        response = self.envelope(ok=True, result={"answer": "é"})
        with patch("store_registry.native_bridge", return_value=response) as bridge:
            self.assertEqual(self.client.call_tool("get", {}), response["result"])
        args = bridge.call_args.args[1]
        native_limit = int(args[args.index("--max-native-bytes")+1])
        bridge_limit = bridge.call_args.kwargs["limit"]
        self.assertEqual((native_limit, bridge_limit), (2048, 2049))
        self.assertEqual(self.client.measured_size(None), 19 + len(json.dumps(response, ensure_ascii=False).encode()))
        self.assertEqual(self.client.measured_size(None), 0)

    def test_total_allowance_respects_separate_native_and_bridge_ceilings(self):
        self.client.max_native_bytes = 1024
        self.client.max_total_bytes = 2 * registry.MAX_NATIVE_SNAPSHOT_BYTES
        with patch("store_registry.native_bridge", return_value=self.envelope(ok=True, result={})) as bridge:
            self.client.call_tool("get", {})
        args = bridge.call_args.args[1]
        self.assertEqual(args[args.index("--max-native-bytes")+1], "1024")
        self.assertEqual(bridge.call_args.kwargs["limit"], registry.MAX_NATIVE_SNAPSHOT_BYTES)

    def test_asymmetric_read_reserves_split_room_not_just_its_actual_charge(self):
        response = self.envelope(ok=True, result={"data": ""})
        response["work"]["decoded_bytes"] = 1019
        response["result"]["data"] = "x" * (489 - len(json.dumps(response, ensure_ascii=False).encode()))
        self.assertEqual(len(json.dumps(response, ensure_ascii=False).encode()), 489)
        # Even an initially unbounded caller can use this estimate to reserve
        # enough room for both halves of a later bounded final read.
        with patch("store_registry.native_bridge", return_value=response) as bridge:
            self.client.call_tool("databases", {})
            self.assertEqual(self.client.measured_size(None), 1508)
            self.assertEqual(self.client.last_read_allowance_bytes, 2038)
            self.client.max_total_bytes = self.client.last_read_allowance_bytes
            self.client.call_tool("databases", {})
        args = bridge.call_args.args[1]
        self.assertEqual(args[args.index("--max-native-bytes")+1], "1019")
        self.assertEqual(bridge.call_args.kwargs["limit"], 1019)
        self.assertEqual(self.client.measured_size(None), 1508)
        self.assertEqual(self.client.work_bytes, 3016)

    def test_native_bridge_preserves_raw_whitespace_size_for_split_reserve(self):
        value = self.envelope(ok=True, result={"answer": "é"})
        raw = (json.dumps(value, indent=16, ensure_ascii=False) + "\n").encode()
        serialized_bytes = len(json.dumps(value, ensure_ascii=False).encode())
        self.assertGreater(len(raw), serialized_bytes)
        process, pipe = MagicMock(), MagicMock()
        process.returncode = 0
        pipe.read.side_effect = [raw, b""]
        with patch("store_registry.resolve_command", return_value="/tmp/mnemed"), \
             patch("host_process.spawn", return_value=process), \
             patch("host_process.BoundedPipe", return_value=pipe), \
             patch("store_registry._NativeStderrCapture"), \
             patch("host_process.terminate_tree"):
            response = registry.native_bridge("/tmp/mnemed", ["call"], limit=len(raw))
        self.assertIsInstance(response, dict)
        self.assertEqual(response, value)
        self.assertEqual(json.dumps(response), json.dumps(value))
        with patch("store_registry.native_bridge", return_value=response) as bridge:
            self.client.call_tool("databases", {})
            self.assertEqual(self.client.last_read_allowance_bytes, 2 * len(raw))
            self.assertEqual(self.client.measured_size(None), 19 + serialized_bytes)
            self.client.max_total_bytes = self.client.last_read_allowance_bytes
            self.client.call_tool("databases", {})
        self.assertEqual(bridge.call_args.kwargs["limit"], len(raw))
        self.assertEqual(self.client.measured_size(None), 19 + serialized_bytes)

    def test_total_allowance_validation_precedes_native_work(self):
        for allowance in (-1, True, "1024", 1.5):
            with self.subTest(allowance=allowance), patch("store_registry.native_bridge") as bridge:
                self.client.max_total_bytes = allowance
                with self.assertRaises(ValueError) as caught:
                    self.client.call_tool("get", {})
                self.assertNotIsInstance(caught.exception, registry.NativeReadBudgetExhausted)
                bridge.assert_not_called()
        for allowance in (0, 1):
            with self.subTest(allowance=allowance), patch("store_registry.native_bridge") as bridge:
                self.client.max_total_bytes = allowance
                with self.assertRaises(registry.NativeReadBudgetExhausted) as caught:
                    self.client.call_tool("get", {})
                self.assertEqual(caught.exception.known_work_bytes, 0)
                self.assertEqual(self.client.work_bytes, 0)
                bridge.assert_not_called()

    def test_native_receive_overshoot_is_typed_and_charged_once(self):
        self.client.max_total_bytes = 4096
        response = self.envelope(ok=False, error={"kind": "native", "message": "opaque receive failure"})
        response["work"]["decoded_bytes"] = 2050
        with patch("store_registry.native_bridge", return_value=response):
            with self.assertRaises(registry.NativeReadBudgetExhausted) as caught:
                self.client.call_tool("get", {})
        charge = 2050 + len(json.dumps(response, ensure_ascii=False).encode())
        self.assertEqual(caught.exception.known_work_bytes, charge)
        self.assertEqual(self.client.work_bytes, charge)
        self.assertEqual(self.client.measured_size(None), charge)
        self.assertEqual(self.client.measured_size(None), 0)

    def test_measured_success_over_total_room_is_typed_after_exact_charge(self):
        self.client.max_total_bytes = 512
        response = self.envelope(ok=True, result=list(range(20)))
        response["work"]["decoded_bytes"] = 256
        # Compact native JSON fits its bridge half, but Python's charged
        # reserialization adds spaces. Never silently admit that full-call cost.
        self.assertLessEqual(len(json.dumps(response, separators=(",", ":")).encode()) + 1, 256)
        with patch("store_registry.native_bridge", return_value=response):
            with self.assertRaises(registry.NativeReadBudgetExhausted) as caught:
                self.client.call_tool("get", {})
        charge = 256 + len(json.dumps(response, ensure_ascii=False).encode())
        self.assertEqual(caught.exception.known_work_bytes, charge)
        self.assertEqual(self.client.measured_size(None), charge)
        self.assertEqual(self.client.measured_size(None), 0)

    def test_budget_text_or_exact_native_limit_does_not_reclassify_failure(self):
        from mcp_client import McpProtocolError, McpToolError, McpTransportError
        self.client.max_total_bytes = 4096
        for kind, native_bytes, error_type in (("native", 2048, McpProtocolError),
                                              ("native", 19, McpProtocolError),
                                              ("input", 2050, McpProtocolError),
                                              ("protocol", 2050, McpProtocolError),
                                              ("tool", 2050, McpToolError),
                                              ("transport", 2050, McpTransportError)):
            response = self.envelope(ok=False, error={"kind": kind, "message": "shared MCP receive budget exhausted"})
            response["work"]["decoded_bytes"] = native_bytes
            with self.subTest(kind=kind, native_bytes=native_bytes), patch("store_registry.native_bridge", return_value=response):
                with self.assertRaises(error_type) as caught:
                    self.client.call_tool("get", {})
                self.assertNotIsInstance(caught.exception, registry.NativeReadBudgetExhausted)
                self.assertEqual(self.client.measured_size(None), native_bytes + len(json.dumps(response).encode()))
                self.assertEqual(self.client.measured_size(None), 0)

    def test_missing_or_untrusted_work_remains_unknown_not_budget_exhaustion(self):
        self.client.max_total_bytes = 4096
        base = self.envelope(ok=False, error={"kind": "native", "message": "receive budget exhausted"})
        base["work"]["decoded_bytes"] = 2050
        for changed in ({"work": {}}, {"work": {"decoded_bytes": None}},
                        {"work": {"decoded_bytes": True}}, {"selection_digest": "f" * 64},
                        {"store": "different"}, {"schema": "unknown"}):
            with self.subTest(changed=changed), patch("store_registry.native_bridge", return_value={**base, **changed}):
                with self.assertRaises(ValueError) as caught:
                    self.client.call_tool("get", {})
                self.assertNotIsInstance(caught.exception, registry.NativeReadBudgetExhausted)
                self.assertEqual(self.client.work_bytes, 0)
        with patch("store_registry.native_bridge", side_effect=ValueError("native config response exceeds byte limit")):
            with self.assertRaises(ValueError) as caught:
                self.client.call_tool("get", {})
            self.assertNotIsInstance(caught.exception, registry.NativeReadBudgetExhausted)
            self.assertEqual(self.client.work_bytes, 0)

    def test_uncertain_verified_save_error_keeps_native_details(self):
        from mcp_client import McpToolError
        details = {"kind": "tool", "message": "readback unavailable", "attempted": True, "accepted": True}
        with patch("store_registry.native_bridge", return_value=self.envelope(ok=False, error=details)):
            with self.assertRaises(McpToolError) as caught:
                self.client.save_verified("project", {"kind": "note"}, expected_db_id=DB)
        self.assertEqual(caught.exception.details, details)
        self.assertGreater(self.client.work_bytes, 19)

    def test_cached_read_cannot_turn_into_live_hook_evidence(self):
        result = {"id": DB, "_mneme_source": {"generation": "frozen"}}
        with patch("store_registry.native_bridge", return_value=self.envelope(ok=True, result=result)):
            with self.assertRaises(ValueError): self.client.call_tool("get", {})
        self.assertGreater(self.client.work_bytes, 19)

    def test_changed_native_executable_is_fenced_before_contact(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory).resolve() / "mnemed"
            binary.write_bytes(b"original executable witness")
            selected = registry.NativeSelection(snapshot(Path("/tmp")), "/tmp/memory.toml", str(binary),
                                                binary_pin=registry.native_binary_identity(binary))
            client = selected.named("named").service().native_client(operation="record")
            binary.write_bytes(b"replacement binary")
            with patch("store_registry.native_bridge") as bridge:
                with self.assertRaisesRegex(ValueError, "native binary changed"):
                    client.call_tool("get", {})
                bridge.assert_not_called()

    def test_unknown_or_exhausted_allowance_does_not_start_bridge(self):
        self.client.max_native_bytes = 0
        with patch("store_registry.native_bridge") as bridge:
            with self.assertRaises(ValueError): self.client.call_tool("get", {})
            bridge.assert_not_called()

    def test_wrong_selection_reply_refuses(self):
        with patch("store_registry.native_bridge", return_value={**self.envelope(ok=True, result={}), "selection_digest": "f"*64}):
            with self.assertRaises(ValueError): self.client.call_tool("get", {})


if __name__ == "__main__": unittest.main()
