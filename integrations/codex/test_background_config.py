"""Current semantic configuration and exact native replay; no live owner calls."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import background_config
import claude_config
import hooks
import store_registry


class BackgroundConfigTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.path = self.root / "hooks.json"
        self.service = self.root / "service.json"
        self.service_value = {"mode": "connect", "url": "http://127.0.0.1:18774",
                              "database_name": "project", "database_path": "/owner/project.db"}
        self.service.write_text(json.dumps(self.service_value))
        self.value = {"schema": hooks.CONFIG_SCHEMA_V8, "project_root": str(self.root),
            "state_dir": str(self.root / "state"), "service_config": str(self.service),
            "memory_mode": "async", "reader_model": "gpt-6.1-sol", "librarian_effort": "medium",
            "recording_mode": "automatic", "reader_codex": "codex"}

    def legacy(self):
        self.path.write_text(json.dumps(self.value))
        return hooks._config(self.path)

    def test_recheck_uses_current_meaning_not_config_bytes_or_runtime_settings(self):
        config = self.legacy()
        before = copy.deepcopy(config)
        recall, capture = background_config.recall_pin(config), background_config.capture_pin(config)
        self.value.update(reader_model="gpt-6.2-sol", librarian_effort="high", reader_codex="/new/runtime/codex")
        self.path.write_text(json.dumps(self.value, indent=4) + "\n")
        self.service.write_text(json.dumps(self.service_value, indent=4) + "\n")
        current = background_config.current_config(config)
        self.assertEqual(current["reader_model"], "gpt-6.2-sol")
        self.assertEqual(current["librarian_effort"], "high")
        self.assertEqual(str(current["reader_codex"]), "/new/runtime/codex")
        self.assertEqual(background_config.recall_pin(config), recall)
        self.assertEqual(background_config.capture_pin(config), capture)
        self.assertEqual(config, before)
        self.assertFalse((self.root / "state").exists())

    def test_full_reload_rejects_invalid_config_and_service(self):
        config = self.legacy()
        self.path.write_text("{}")
        with self.assertRaisesRegex(ValueError, "configuration_unavailable"):
            background_config.current_config(config)
        self.path.write_text(json.dumps(self.value))
        self.service.write_text("{}")
        with self.assertRaises(ValueError):
            background_config.recall_pin(config)

    def test_owner_endpoint_drift_changes_unpinned_semantic_grant(self):
        config = self.legacy()
        before = background_config.recall_pin(config)
        self.service.write_text(json.dumps({**self.service_value, "url": "http://127.0.0.1:18775"}))
        self.assertNotEqual(background_config.recall_pin(config), before)

    def test_recording_switch_does_not_change_independent_recall_pin(self):
        config = self.legacy()
        recall, capture = background_config.recall_pin(config), background_config.capture_pin(config)
        self.path.write_text(json.dumps({**self.value, "recording_mode": "off"}))
        self.assertEqual(background_config.recall_pin(config), recall)
        self.assertNotEqual(background_config.capture_pin(config), capture)

    def test_state_namespace_cannot_move_during_refresh(self):
        config = self.legacy()
        self.path.write_text(json.dumps({**self.value, "state_dir": str(self.root / "new-state")}))
        with self.assertRaisesRegex(ValueError, "session_changed"):
            background_config.current_config(config)

    def test_reload_does_not_reenter_pin_initialization(self):
        config = self.legacy()
        with patch("background_config.recall_pin", side_effect=AssertionError("recursive pin")), \
             patch("background_config.capture_pin", side_effect=AssertionError("recursive pin")):
            current = background_config.current_config(config)
        self.assertNotIn("_reader_config_pin", current)

    def test_inspection_can_describe_missing_managed_store_but_operations_require_it(self):
        from target_policy import policy_for
        database = self.root / ".mneme" / "codex-memory.db"
        managed = {"binary": "mneme-mcp", "database_name": "project", "database_path": str(database),
                   "port": 18774, "state_dir": str(self.root / "owner-state"),
                   "working_directory": str(self.root)}
        self.service.write_text(json.dumps(managed))
        config = self.legacy()
        self.assertIsInstance(background_config.capture_pin(config), str)
        self.assertFalse(database.exists())
        self.assertFalse((self.root / "owner-state").exists())
        with self.assertRaisesRegex(ValueError, "store is unavailable"):
            policy_for(self.service, self.root)
        for changed in ({"database_name": "user"}, {"database_path": str(self.root / "other.db")},
                        {"database_path": "relative"}):
            with self.subTest(changed=changed):
                self.service.write_text(json.dumps({**managed, **changed}))
                with self.assertRaises(ValueError):
                    policy_for(self.service, self.root, require_available=False)
                with self.assertRaises(ValueError):
                    background_config.capture_pin(config)

    def native(self, host):
        binary = self.root / "synthetic-native"
        binary.write_text("#!/bin/sh\nexit 99\n")
        binary.chmod(0o700)
        snapshot = {"schema": "mneme.config-selection.v1", "digest": "a" * 64,
            "cwd": str(self.root), "profile": "default", "sources": [],
            "config": {"background": {"enabled": False}}, "stores": [], "active": [],
            "read_default": None,
            "project": {"configured": True, "root": str(self.root), "overlay": None},
            "discovery": {"binding": {"path": str(self.root / "receipt.json"), "sha256": "b" * 64},
                          "boundary_sha256": "c" * 64}}
        if host == "codex":
            value = {"schema": hooks.CONFIG_SCHEMA_V13, "state_dir": str(self.root / "state"),
                     "memory_config": str(self.root / "memory.toml"), "native_cli": str(binary),
                     "reader_codex": "codex"}
            self.path.write_text(json.dumps(value))
            with patch("store_registry.native_bridge", return_value=snapshot):
                config = hooks._config(self.path, cwd=self.root)
        else:
            value = claude_config.prepare(memory_config=self.root / "memory.toml", native_cli=binary,
                state_dir=self.root / "state", reader_claude=binary, reader_model="claude-sonnet-4-20250514",
                librarian_effort="medium", transcripts_root=self.root,
                hooks_program=Path(claude_config.__file__).with_name("claude_hooks.py"),
                hook_config_path=self.path)["hook_config"]
            self.path.write_text(json.dumps(value))
            with patch("store_registry.native_bridge", return_value=snapshot):
                config = claude_config.load_config(self.path, cwd=self.root)
        return config, snapshot

    def test_both_native_hosts_only_replay_captured_proof(self):
        for host in ("codex", "claude_code"):
            with self.subTest(host=host):
                config, snapshot = self.native(host)
                before = copy.deepcopy(config)
                with patch("store_registry.native_bridge", return_value=snapshot) as bridge:
                    current = background_config.current_config(config)
                self.assertGreater(bridge.call_count, 0)
                for call in bridge.call_args_list:
                    command = call.args[1]
                    self.assertEqual(command[command.index("--expected-selection-digest") + 1], snapshot["digest"])
                self.assertEqual(config, before)
                self.assertEqual(current["frozen_selection"]["digest"], config["frozen_selection"]["digest"])
                self.assertEqual(current["reader_model"],
                                 "gpt-6.2-sol" if host == "codex" else "claude-sonnet-4-20250514")

    def test_both_native_hosts_refuse_without_reacquisition_after_stale_proof(self):
        for host in ("codex", "claude_code"):
            with self.subTest(host=host):
                config, _snapshot = self.native(host)
                with patch("store_registry.native_bridge", side_effect=ValueError("stale proof")) as bridge:
                    with self.assertRaises(ValueError):
                        background_config.current_config(config)
                bridge.assert_called_once()
                self.assertIn("--expected-selection-digest", bridge.call_args.args[1])

    def test_missing_native_proof_never_becomes_fresh_selection(self):
        for host in ("codex", "claude_code"):
            with self.subTest(host=host):
                config, _snapshot = self.native(host)
                config.pop("frozen_selection")
                with patch("store_registry.native_bridge", side_effect=AssertionError("fresh acquisition")):
                    with self.assertRaisesRegex(ValueError, "native_proof_missing"):
                        background_config.current_config(config)

    def test_legacy_config_cannot_acquire_native_proof_after_background_schema_change(self):
        config = self.legacy()
        native = {"schema": hooks.CONFIG_SCHEMA_V13, "state_dir": str(self.root / "state"),
                  "memory_config": str(self.root / "memory.toml"), "native_cli": "mnemed",
                  "reader_codex": "codex"}
        self.path.write_text(json.dumps(native))
        with patch("store_registry.native_select", side_effect=AssertionError("background acquisition")), \
             patch("store_registry.native_bridge", side_effect=AssertionError("background bridge")):
            with self.assertRaisesRegex(ValueError, "configuration_unavailable"):
                background_config.current_config(config)


if __name__ == "__main__":
    unittest.main()
