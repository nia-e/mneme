"""Semantic background compatibility; synthetic checked owners, no owner I/O."""
import copy
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import background_policy as policy
from service import ConnectConfig, ServiceConfig
from store_registry import (Applicability, MaintenancePolicy, NativeSelection,
                            ReadPolicy, RecordPolicy, SelectedStore, Selection)
from target_policy import TargetPolicy

DB = "01M3CPEVDTM9PP4HJTMMBZ8HR9"
OTHER = "01M3CV5EZP4HWAK56YJCMZQG2Y"
THIRD = "01M5T57AK8FYWHZZ019KWT05KG"
GUIDE = "01M5ARNC4EJYX434QQJ046W4MZ"


def config(**changes):
    return {"source_host": "codex", "project_root": Path("/work/project"),
            "selection_cwd": Path("/work/project"), "state_dir": Path("/state/agent"),
            "memory_scope": "registry", "memory_mode": "async",
            "recall_mode": "automatic", "recording_mode": "automatic",
            "reader_model": "gpt-6.1-sol", "librarian_effort": "medium", **changes}


def native_store(name="project", identifier=DB, *, read=True, record=True, recall=True,
                 maintenance=False, purpose=None, guidance=None):
    row = {"name": name,
           "store": {"id": identifier, "owner": {"url": "http://127.0.0.1:18774", "db": "project", "path": None},
                     "guidance": guidance or {},
                     "capture": {"kinds": ["lesson", "episode"],
                                 "evidence_kinds": ["user_statement", "tool_result"],
                                 "required_tags": [], "allow_associations": True,
                                 "max_summary_bytes": 512, "max_body_bytes": 2048}},
           "eligible": {"read": read, "write": record or maintenance, "core": read,
                        "context": read, "recall": read and recall, "record": record,
                        "maintenance": read and maintenance}}
    if purpose is not None:
        row["store"]["purpose"] = purpose
    return row


def native(*rows, digest="a" * 64, cli="mnemed", path="/config/memory.toml"):
    rows = list(rows or [native_store()])
    return NativeSelection({"schema": "mneme.config-selection.v1", "digest": digest,
        "cwd": "/work/project", "profile": "default", "sources": [],
        "config": {"background": {"enabled": True, "model": "gpt-6.1-sol", "effort": "medium"}},
        "stores": [{**row, "active": True} for row in rows], "active": rows,
        "project": {"configured": False, "root": None, "overlay": None}}, path, cli)


def legacy_store(name="project", identifier=DB, *, purpose="Project experience", read=True, record=True):
    return SelectedStore(name, "/config/service.json", "project", "/owner/project.db", identifier,
        purpose, Applicability(), ReadPolicy(read, False, "useful experience"),
        RecordPolicy(record, ("lesson", "episode"), ("user_statement", "tool_result"), (), True, 512, 2048),
        MaintenancePolicy(), workspace_root="/work/project", service_digest="b" * 64)


def legacy(*stores, mode="async"):
    return Selection("/config/stores.json", "c" * 64, "/work/project", mode, (),
                     tuple(stores or [legacy_store()]), canonical_cwd="/work/project")


class SemanticContractTests(unittest.TestCase):
    def test_native_installation_and_snapshot_editions_do_not_change_contract(self):
        first = native()
        second = native(digest="f" * 64, cli="/different/runtime/bin/mnemed", path="/different/config/memory.toml")
        second.snapshot["sources"] = [{"path": "/nix/store/new/memory.toml", "sha256": "e" * 64, "bytes": 500}]
        second.snapshot["config"]["background"].update(model="next-model", effort="high")
        changed = config(reader_codex="/updated/codex", _config_path="/elsewhere/hooks.json",
                         _registry_config_sha256="d" * 64, reader_model="next-model", librarian_effort="high")
        self.assertEqual(policy.recall_contract(config(), first), policy.recall_contract(changed, second))
        self.assertEqual(policy.capture_contract(config(), first), policy.capture_contract(changed, second))

    def test_helpers_are_pure_even_when_native_proof_would_need_refresh(self):
        selected = native()
        with patch("store_registry.native_bridge", side_effect=AssertionError("native work")), \
             patch("store_registry.revalidate", side_effect=AssertionError("proof replay")), \
             patch("pathlib.Path.resolve", side_effect=AssertionError("filesystem resolution")), \
             patch("builtins.open", side_effect=AssertionError("filesystem read")):
            value = policy.freeze_job_contract(config(), selected,
                input_stores=(selected.named("project"),), destination=selected.named("project"))
            self.assertTrue(policy.check_job_contract(value, config(), selected))

    def test_session_namespace_and_workspace_are_not_disposable_locators(self):
        first = policy.session_identity(config(), selection=native())
        for changed in (config(state_dir="/other/state"), config(source_host="claude_code")):
            self.assertNotEqual(first, policy.session_identity(changed, selection=native()))
        selected = native()
        selected.snapshot["cwd"] = "/other/workspace"
        self.assertNotEqual(first, policy.session_identity(config(project_root="/other/workspace",
                            selection_cwd="/other/workspace"), selection=selected))
        with self.assertRaisesRegex(ValueError, "source_host"):
            policy.session_identity(config(), "claude_code")

    def test_native_canonical_workspace_wins_over_same_checked_alias(self):
        selected = replace(native(), requested_cwd="/workspace-alias")
        aliased = config(project_root="/workspace-alias", selection_cwd="/workspace-alias")
        self.assertEqual(policy.session_identity(config(), selection=native()),
                         policy.session_identity(aliased, selection=selected))

    def test_capture_changes_do_not_invalidate_recall(self):
        first = native()
        row = native_store()
        row["store"]["capture"].update(kinds=["episode"], required_tags=["topic"], max_body_bytes=1024)
        row["store"]["background"] = {"core_cleanup": False}
        second = native(row, digest="e" * 64)
        self.assertEqual(policy.recall_contract(config(), first), policy.recall_contract(config(), second))
        self.assertNotEqual(policy.capture_contract(config(), first), policy.capture_contract(config(), second))

    def test_purpose_and_read_cue_affect_legacy_recall(self):
        first = legacy()
        for store in (replace(first.stores[0], purpose="Different meaning"),
                      replace(first.stores[0], read=ReadPolicy(True, False, "another cue"))):
            self.assertNotEqual(policy.recall_contract(config(), first),
                                policy.recall_contract(config(), legacy(store)))

    def test_irrelevant_owner_changes_do_not_invalidate_frozen_job(self):
        first = native(native_store(), native_store("unrelated", OTHER))
        frozen = policy.freeze_job_contract(config(), first,
            input_stores=(first.named("project"),), destination=first.named("project"))
        second = native(native_store(), native_store("different", THIRD, read=False), digest="e" * 64)
        self.assertTrue(policy.check_job_contract(frozen, config(), second))
        self.assertNotEqual(policy.capture_contract(config(), first), policy.capture_contract(config(), second))

    def test_offered_scope_is_rechecked_until_a_destination_is_chosen(self):
        first = native()
        frozen = policy.freeze_job_contract(config(), first)
        second = native(native_store(), native_store("additional", OTHER))
        with self.assertRaisesRegex(ValueError, "policy_changed"):
            policy.check_job_contract(frozen, config(), second)

    def test_changed_actual_input_grant_refuses_even_if_destination_unchanged(self):
        first = native(native_store(), native_store("source", OTHER))
        frozen = policy.freeze_job_contract(config(), first,
            input_stores=(first.named("source"),), destination=first.named("project"))
        second = native(native_store(), native_store("source", OTHER, read=False))
        with self.assertRaisesRegex(ValueError, "input_not_readable"):
            policy.check_job_contract(frozen, config(), second)

    def test_changed_destination_id_alias_path_or_capture_policy_refuses(self):
        first = native()
        frozen = policy.freeze_job_contract(config(), first, destination=first.named("project"))
        changes = [lambda row: row["store"].update(id=OTHER),
                   lambda row: row["store"]["owner"].update(db="different"),
                   lambda row: row["store"]["owner"].update(path="/different/db"),
                   lambda row: row["store"]["capture"].update(max_summary_bytes=100),
                   lambda row: row["eligible"].update(record=False)]
        for change in changes:
            row = native_store(); change(row)
            with self.subTest(row=row), self.assertRaises(ValueError):
                policy.check_job_contract(frozen, config(), native(row))

    def test_logical_rename_uses_same_owner_but_never_rewrites_historical_contract(self):
        first = native()
        frozen = policy.freeze_job_contract(config(), first, destination=first.named("project"))
        before = copy.deepcopy(frozen)
        current = native(native_store("renamed"), digest="b" * 64)
        self.assertTrue(policy.check_job_contract(frozen, config(), current))
        self.assertEqual(policy.matching_owner(current, frozen["destination"]["owner"]).name, "renamed")
        self.assertEqual(frozen, before)

    def test_guidance_role_id_and_content_remain_bound(self):
        first = native(native_store(guidance={"tag_guide": {"id": GUIDE, "content": "summary"}}))
        frozen = policy.freeze_job_contract(config(), first, destination=first.named("project"))
        for guide in ({}, {"tag_guide": {"id": OTHER, "content": "summary"}}):
            with self.subTest(guide=guide), self.assertRaisesRegex(ValueError, "policy_changed"):
                policy.check_job_contract(frozen, config(), native(native_store(guidance=guide)))

    def test_legacy_read_only_mode_does_not_regain_capture(self):
        first = legacy()
        frozen = policy.freeze_job_contract(config(), first, destination=first.stores[0])
        self.assertTrue(first.stores[0].record.enabled)
        with self.assertRaisesRegex(ValueError, "operation_disabled"):
            policy.check_job_contract(frozen, config(), replace(first, mode="read"))

    def test_legacy_recording_off_does_not_erase_independent_recall_grants(self):
        current = config(recording_mode="off")
        selected = legacy(mode="read")
        contract = policy.recall_contract(current, selected)
        self.assertTrue(contract["enabled"])
        self.assertEqual(len(contract["owners"]), 1)
        denied = legacy(replace(selected.stores[0], read=ReadPolicy(False)), mode="read")
        self.assertNotEqual(contract, policy.recall_contract(current, denied))

    def test_owner_work_is_bounded_and_unknown_modes_are_not_silently_disabled(self):
        selected = native()
        with self.assertRaisesRegex(ValueError, "owner_limit"):
            policy.freeze_job_contract(config(), selected, input_stores=(selected.named("project"),) * 65)
        with self.assertRaisesRegex(ValueError, "selection_mode"):
            policy.capture_contract(config(), legacy(mode="future"))

    def test_semantic_lists_are_sets_not_serialization_order(self):
        first = legacy()
        store = first.stores[0]
        changed = replace(store, record=replace(store.record, kinds=tuple(reversed(store.record.kinds)),
                                               evidence_kinds=tuple(reversed(store.record.evidence_kinds))))
        self.assertEqual(policy.capture_contract(config(), first), policy.capture_contract(config(), legacy(changed)))

    def test_native_unknown_permissions_or_capture_intent_fail_closed(self):
        for change in (lambda row: row["eligible"].update(future=True),
                       lambda row: row["store"]["capture"].update(intent="future")):
            row = native_store(); change(row)
            with self.assertRaises(ValueError):
                policy.capture_contract(config(), native(row))

    def test_unknown_contract_version_and_fields_cannot_be_mistaken_for_current(self):
        selected = native()
        frozen = policy.freeze_job_contract(config(), selected, destination=selected.named("project"))
        for changed in ({**frozen, "schema": "mneme.background-policy.v2"}, {**frozen, "new_required_grant": True}):
            before = copy.deepcopy(changed)
            with self.assertRaises(ValueError):
                policy.check_job_contract(changed, config(), selected)
            self.assertEqual(changed, before)

    def test_actual_maintenance_permission_not_record_switch_controls_maintenance(self):
        selected = native(native_store(record=False, maintenance=True))
        current = config(recording_mode="off", _background_maintenance=True)
        frozen = policy.freeze_job_contract(current, selected, destination=selected.named("project"), operation="maintenance")
        self.assertTrue(policy.check_job_contract(frozen, current, selected))
        with self.assertRaisesRegex(ValueError, "operation_disabled"):
            policy.check_job_contract(frozen, {**current, "_background_maintenance": False}, selected)

    def test_input_and_destination_must_belong_to_checked_current_selection(self):
        selected = native()
        foreign = native(native_store("foreign", OTHER)).named("foreign")
        for options in ({"input_stores": (foreign,)}, {"destination": foreign}):
            with self.assertRaisesRegex(ValueError, "owner_changed"):
                policy.freeze_job_contract(config(), selected, **options)

    def test_observed_legacy_owner_uses_current_permissions_without_editing_selection(self):
        original = replace(legacy_store(identifier=None),
            _service=ConnectConfig("http://127.0.0.1:18774", "project", "/owner/project.db"))
        selected = legacy(original)
        observed = policy.ObservedOwner(original, DB)
        overlays = (observed,)
        frozen = policy.freeze_job_contract(config(), selected, input_stores=(observed,),
                                            destination=observed, observed_owners=overlays)
        self.assertIsNone(selected.stores[0].db_id)
        self.assertIsNone(frozen["destination"]["owner"]["db_id"])
        self.assertEqual(frozen["destination"]["owner"]["observed_db_id"], DB)
        self.assertEqual(frozen["destination"]["owner"]["unresolved_service"],
                         {"url": "http://127.0.0.1:18774"})
        self.assertTrue(policy.check_job_contract(frozen, config(), selected, observed_owners=overlays))
        with self.assertRaisesRegex(ValueError, "owner_changed"):
            policy.check_job_contract(frozen, config(), selected)
        revoked = legacy(replace(original, record=replace(original.record, enabled=False)))
        with self.assertRaisesRegex(ValueError, "destination_not_permitted"):
            policy.check_job_contract(frozen, config(), revoked, observed_owners=overlays)

    def test_observation_never_retargets_or_replaces_a_native_proof(self):
        selected = native()
        before = copy.deepcopy(selected.snapshot)
        overlay = policy.ObservedOwner(selected.named("project"), DB)
        owner = policy.owner_contract(selected.named("project"))
        self.assertEqual(policy.matching_owner(selected, owner, observed_owners=(overlay,)), selected.named("project"))
        self.assertEqual(selected.snapshot, before)
        with self.assertRaisesRegex(ValueError, "observed_owner_changed"):
            policy.ObservedOwner(selected.named("project"), OTHER)
        foreign = policy.ObservedOwner(native(native_store("foreign", OTHER)).named("foreign"), OTHER)
        with self.assertRaisesRegex(ValueError, "observed_owner_changed"):
            policy.matching_owner(selected, owner, observed_owners=(foreign,))
        with self.assertRaisesRegex(ValueError, "observed_owner_changed"):
            policy.matching_owner(selected, owner, observed_owners=(overlay, overlay))

    def test_record_only_configured_guidance_is_a_narrow_assessment_input(self):
        guide = {"tag_guide": {"id": GUIDE, "content": "summary"}}
        selected = native(native_store(read=False, record=True, guidance=guide))
        store = selected.named("project")
        frozen = policy.freeze_job_contract(config(), selected,
            input_stores=(policy.InputGrant(store, operation="record", guidance=guide),), destination=store)
        self.assertEqual(frozen["inputs"][0]["policy"], {"guidance": guide})
        self.assertTrue(policy.check_job_contract(frozen, config(), selected))
        with self.assertRaisesRegex(ValueError, "input_not_readable"):
            policy.freeze_job_contract(config(), selected, input_stores=(store,), destination=store)
        for changed in (native(native_store(read=False, record=False, guidance=guide)),
                        native(native_store(read=False, guidance={"tag_guide": {"id": OTHER, "content": "summary"}}))):
            with self.assertRaises(ValueError):
                policy.check_job_contract(frozen, config(), changed)

    def test_one_owner_can_supply_both_overlap_and_guidance_with_distinct_grants(self):
        guide = {"tag_guide": {"id": GUIDE, "content": "summary"}}
        selected = native(native_store(guidance=guide))
        store = selected.named("project")
        frozen = policy.freeze_job_contract(config(), selected,
            input_stores=(store, policy.InputGrant(store, operation="record", guidance=guide)), destination=store)
        self.assertEqual({row["operation"] for row in frozen["inputs"]}, {"read", "record"})
        self.assertTrue(policy.check_job_contract(frozen, config(), selected))
        with self.assertRaisesRegex(ValueError, "input_not_readable"):
            policy.check_job_contract(frozen, config(), native(native_store(read=False, guidance=guide)))

    def test_guidance_inputs_do_not_inherit_foreign_or_unspecified_selectors(self):
        guide = {"tag_guide": {"id": GUIDE, "content": "summary"}}
        selected = native(native_store(read=False, guidance=guide))
        store = selected.named("project")
        for operation, selectors in (("write", guide), ("read", guide), ("record", {}),
                                     ("record", {"tag_guide": {"id": OTHER, "content": "summary"}})):
            with self.subTest(operation=operation, selectors=selectors), self.assertRaises(ValueError):
                policy.freeze_job_contract(config(), selected,
                    input_stores=(policy.InputGrant(store, operation=operation, guidance=selectors),), destination=store)


class StandaloneContractTests(unittest.TestCase):
    def target(self, *, identifier=DB, scope="project", service_path="/config/service.json"):
        return TargetPolicy(scope, "project", "/owner/project.db", identifier,
                            "/work/project", service_path)

    def config(self, **changes):
        return config(memory_scope="project", **changes)

    def test_known_owner_service_and_executable_relocation_preserves_contract(self):
        one, two = self.target(), self.target(service_path="/other/service.json")
        changed = self.config(service_config="/other/service.json", reader_codex="/other/codex",
                              _project_focus="Useful project guidance")
        original = self.config(service_config="/config/service.json", _project_focus="Useful project guidance")
        self.assertEqual(policy.capture_contract(original, one), policy.capture_contract(changed, two))

    def test_unresolved_owner_requires_parsed_service_and_never_freezes_effect(self):
        target = self.target(identifier=None)
        with self.assertRaisesRegex(ValueError, "checked_service"):
            policy.owner_contract(target)
        checked = policy.LegacyTarget(target, ConnectConfig("http://127.0.0.1:18774", "project", "/owner/project.db"))
        other = policy.LegacyTarget(target, ConnectConfig("http://127.0.0.1:18775", "project", "/owner/project.db"))
        self.assertNotEqual(policy.recall_contract(self.config(), checked), policy.recall_contract(self.config(), other))
        for options in ({"input_stores": (checked,)}, {"destination": checked}):
            with self.assertRaisesRegex(ValueError, "owner_not_observed"):
                policy.freeze_job_contract(self.config(), checked, **options)

    def test_unresolved_managed_binary_update_is_not_owner_change(self):
        target = self.target(identifier=None)
        one = ServiceConfig("/runtime/old/mneme-mcp", database_name="project", database_path=Path("/owner/project.db"),
                            port=18774, state_dir=Path("/owner/state"), working_directory=Path("/work/project"))
        two = replace(one, binary=Path("/runtime/new/mneme-mcp"))
        self.assertEqual(policy.owner_contract(policy.LegacyTarget(target, one)),
                         policy.owner_contract(policy.LegacyTarget(target, two)))

    def test_standalone_observation_remains_bound_to_its_checked_service(self):
        checked = policy.LegacyTarget(self.target(identifier=None),
                    ConnectConfig("http://127.0.0.1:18774", "project", "/owner/project.db"))
        resolved = policy.ObservedOwner(checked, DB)
        observations = (resolved,)
        frozen = policy.freeze_job_contract(self.config(), checked, destination=resolved,
                                            observed_owners=observations)
        self.assertTrue(policy.check_job_contract(frozen, self.config(), checked, observed_owners=observations))
        moved = replace(checked, service=replace(checked.service, url="http://127.0.0.1:18775"))
        with self.assertRaisesRegex(ValueError, "observed_owner_changed"):
            policy.check_job_contract(frozen, self.config(), moved, observed_owners=observations)
        # Pairing the same historical ID with the new endpoint is still a
        # changed grant, not proof that this is the same live owner.
        with self.assertRaisesRegex(ValueError, "owner_changed"):
            policy.check_job_contract(frozen, self.config(), moved,
                                       observed_owners=(policy.ObservedOwner(moved, DB),))

    def test_legacy_maintenance_does_not_inherit_the_project_preference_target(self):
        primary = self.target()
        preference = TargetPolicy("global_preference", "user", "/owner/preferences.db", OTHER,
                                  "/work/project", "/config/preferences.json")
        contract = policy.maintenance_contract(self.config(tag_stewardship=True), (primary, preference))
        self.assertEqual(len(contract["owners"]), 1)
        self.assertEqual(contract["owners"][0]["owner"], policy.owner_contract(primary))
        with self.assertRaisesRegex(ValueError, "destination_not_permitted"):
            policy.freeze_job_contract(self.config(tag_stewardship=True), (primary, preference),
                                       destination=preference, operation="maintenance")

    def test_legacy_policy_not_service_bytes_is_relevant(self):
        target = self.target()
        first = self.config(tag_stewardship=True, tag_guide_id=GUIDE, _project_focus="First instructions")
        frozen = policy.freeze_job_contract(first, target, destination=target)
        for changed in ({**first, "tag_stewardship": False}, {**first, "tag_guide_id": OTHER},
                        {**first, "_project_focus": "Other instructions"}):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, "policy_changed"):
                policy.check_job_contract(frozen, changed, target)

    def test_misc_origin_and_target_scope_do_not_disappear(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = str(Path(temporary).resolve())
            cfg = config(memory_scope="misc", project_root=root,
                         workspace_binding={"workspace_root": root, "workspace_origin": root})
            target = TargetPolicy("misc", "project", "/owner/project.db", DB, root, "/config/service.json", root, ())
            first = policy.capture_contract(cfg, target)
            changed = {**cfg, "workspace_binding": {"workspace_root": root, "workspace_origin": root + "/alias"}}
            self.assertNotEqual(first, policy.capture_contract(changed, target))
            project = TargetPolicy("project", "project", "/owner/project.db", DB, root, "/config/service.json")
            self.assertNotEqual(policy.destination_contract(target, "record"), policy.destination_contract(project, "record"))


if __name__ == "__main__":
    unittest.main()
