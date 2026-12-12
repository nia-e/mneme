"""Current semantic effect fences with disposable checked registry selections."""
import copy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import background_policy
import registry_recording as recording
from store_registry import NativeSelection, resolve, project_store

DESTINATION = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
INPUT = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
OTHER = "01ARZ3NDEKTSV4RRFFQ69G5FAX"


def native_store(*, name="destination", identifier=DESTINATION, read=True, record=True, guide=None):
    return {"name": name, "store": {"id": identifier,
        "owner": {"db": "project", "path": None, "url": "http://127.0.0.1:18774"},
        "guidance": {"tag_guide": guide} if guide else {}, "capture": {
            "kinds": ["lesson"], "evidence_kinds": ["user_statement"],
            "required_tags": [], "allow_associations": False,
            "max_summary_bytes": 512, "max_body_bytes": 2048}},
        "eligible": {"read": read, "write": record, "core": read, "context": read,
                     "recall": read, "record": record, "maintenance": False}}


class EffectFenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.registry = self.root / "stores.json"
        self.config = {"project_root": self.root, "selection_cwd": self.root,
            "state_dir": self.root / "state", "memory_scope": "registry",
            "memory_mode": "async", "recording_mode": "automatic",
            "source_host": "codex", "recall_mode": "automatic"}
        self.entries = [self.entry("destination", DESTINATION), self.entry("input", INPUT)]
        self.refresh()

    def entry(self, name, identifier):
        path = self.root / (name + "-service.json")
        self.write_service(path, name)
        return {"name": name, "service_config": str(path), "db_alias": "project",
            "database_path": "/owner/" + name + ".db", "db_id": identifier,
            "purpose": "Project experience", "read": {"enabled": True},
            "record": {"enabled": True, "kinds": ["lesson", "episode"],
                       "evidence_kinds": ["user_statement", "tool_result"],
                       "allow_associations": True}, "maintenance": {"enabled": False}}

    def write_service(self, path, name, url="http://127.0.0.1:18774"):
        path.write_text(json.dumps({"mode": "connect", "database_name": "project",
            "database_path": "/owner/" + name + ".db", "url": url}))

    def refresh(self, project=None):
        self.registry.write_text(json.dumps({"schema": "mneme.stores.v1", "stores": self.entries}))
        self.selected = resolve(self.root, registry_path=self.registry, project_binding=project)
        self.config["frozen_selection"] = self.selected.to_dict()

    def native(self, *rows, digest="a" * 64, name="memory"):
        self.selected = NativeSelection({"schema": "mneme.config-selection.v1", "digest": digest,
            "cwd": str(self.root), "config": {}, "active": list(rows)},
            str(self.root / (name + ".toml")), "mnemed")
        self.config["frozen_selection"] = self.selected.to_dict()
        return self.selected

    def frozen(self, *, inputs=True, name="destination", observed_id=None):
        stores = tuple(replace(store, db_id=observed_id) if store.name == name and observed_id else store
                       for store in self.selected.stores)
        acquired = recording.Acquisition(self.selected, stores, [], 100, 5, {},
            config=dict(self.config), input_stores=(self.selected.named("input"),) if inputs else ())
        store, _policy, fields = recording.freeze_destination(acquired, name, seconds=5)
        return {"phase": "frozen", "frozen_selection": self.selected.to_dict(), **fields,
            "proposal_kind": "lesson", "payload": {"summary": "User chose R5.",
                "body": "The user corrected the destination.", "tags": []},
            "citations": [{"kind": "user_statement"}]}

    def test_locator_format_model_and_logical_name_change_preserves_intent(self):
        job = self.frozen()
        historical = copy.deepcopy(job)
        old = self.entries[0]
        alternate = self.root / "new-service.json"
        self.write_service(alternate, "destination", "http://127.0.0.1:19999")
        old.update(name="renamed", service_config=str(alternate))
        self.config.update(reader_model="a-new-model", librarian_effort="high",
                           reader_codex="/new/installation/codex")
        self.refresh()
        current, store, policy = recording.current_target(self.config, job)
        self.assertEqual(store.name, "renamed")
        self.assertEqual(policy.db_id, DESTINATION)
        self.assertNotEqual(policy.canonical(), job["store_target"])
        self.assertEqual(recording.validate_payload(current, job).name, "renamed")
        self.assertEqual(job, historical)

    def test_input_grant_revocation_or_owner_rebinding_refuses_unchanged_destination(self):
        for changes in ({"read": {"enabled": False}}, {"db_id": OTHER}):
            with self.subTest(changes=changes):
                self.entries[1] = self.entry("input", INPUT)
                self.refresh()
                job = self.frozen()
                self.entries[1].update(changes)
                self.refresh()
                with self.assertRaisesRegex(ValueError, "background_"):
                    recording.current_target(self.config, job)

    def test_unused_owner_change_does_not_invalidate_chosen_effect(self):
        job = self.frozen(inputs=False)
        self.entries[1].update(db_id=OTHER, purpose="A different purpose", read={"enabled": False})
        self.refresh()
        self.assertEqual(recording.current_target(self.config, job)[1].db_id, DESTINATION)

    def test_destination_permission_and_capture_rule_change_refuse(self):
        for key, value in (("db_id", OTHER), ("purpose", "Unrelated private knowledge"),
                           ("record", {"enabled": False}),
                           ("record", {"enabled": True, "required_tags": ["restricted"],
                                       "kinds": ["lesson"], "evidence_kinds": ["user_statement"]})):
            with self.subTest(key=key, value=value):
                self.entries[0] = self.entry("destination", DESTINATION)
                self.refresh()
                job = self.frozen(inputs=False)
                self.entries[0][key] = value
                self.refresh()
                with self.assertRaises(ValueError):
                    recording.current_target(self.config, job)

    def test_uncertain_or_unknown_phase_never_refreshes_any_selection(self):
        job = self.frozen()
        for phase in ("write_intent", "unresolved", "assessing", "future_phase", None):
            with self.subTest(phase=phase), patch("background_config.current_config") as refresh:
                with self.assertRaisesRegex(ValueError, "not_known_unsent"):
                    recording.current_target(self.config, {**job, "phase": phase})
                refresh.assert_not_called()
        for status in ("unresolved", "verified", "deferred", "future_outcome"):
            with self.subTest(status=status), patch("background_config.current_config") as refresh:
                with self.assertRaisesRegex(ValueError, "not_known_unsent"):
                    recording.current_target(self.config, {**job, "save_outcome": {"status": status}})
                refresh.assert_not_called()

    def test_actual_prior_uncertain_intents_are_not_refreshed_or_rewritten(self):
        fixtures = Path(__file__).parent / "fixtures" / "background-state-be3fd124"
        manifest = json.loads((fixtures / "manifest.json").read_bytes())
        paths = sorted((fixtures / "cases").glob("*/uncertain_write/recording.json"))
        self.assertEqual(len(paths), 2)
        for path in paths:
            with self.subTest(host=path.parent.parent.name):
                raw = path.read_bytes()
                self.assertEqual(hashlib.sha256(raw).hexdigest(),
                                 manifest["files"][str(path.relative_to(fixtures))]["sha256"])
                prior = json.loads(raw)
                self.assertEqual({job["phase"] for job in prior["jobs"]}, {"write_intent", "unresolved"})
                for job in prior["jobs"]:
                    frozen = copy.deepcopy(job)
                    with patch("background_config.current_config") as refresh:
                        with self.assertRaisesRegex(ValueError, "not_known_unsent"):
                            recording.current_target(self.config, job)
                        refresh.assert_not_called()
                    self.assertEqual(job, frozen)
                self.assertEqual(path.read_bytes(), raw)

    def test_current_exact_proof_failure_is_not_replaced_by_semantic_match(self):
        job = self.frozen()
        with patch("registry_recording.revalidate", side_effect=ValueError("current_exact_proof_stale")), \
             patch("store_registry.native_bridge", side_effect=AssertionError("fallback acquisition")):
            with self.assertRaisesRegex(ValueError, "current_exact_proof_stale"):
                recording.current_target(self.config, job)

    def test_old_job_keeps_exact_binding_instead_of_inventing_semantic_proof(self):
        job = self.frozen()
        job.pop("job_contract")
        self.assertEqual(recording.current_target(self.config, job)[1].db_id, DESTINATION)
        self.entries[0]["name"] = "renamed"
        self.refresh()
        historical = copy.deepcopy(job)
        with self.assertRaisesRegex(ValueError, "registry_recording_policy_changed"):
            recording.current_target(self.config, job)
        self.assertEqual(job, historical)

    def test_unknown_contract_and_nonfrozen_offered_scope_cannot_authorize_effect(self):
        job = self.frozen()
        for contract in (None, {**job["job_contract"], "schema": "future"},
                         background_policy.freeze_job_contract(self.config, self.selected)):
            with self.subTest(contract=contract):
                with self.assertRaises(ValueError):
                    recording.current_target(self.config, {**job, "job_contract": contract})

    def test_unpinned_project_observation_retains_endpoint_and_target_catalog_requirement(self):
        service = self.root / "project-service.json"
        self.write_service(service, "project")
        def project():
            return project_store(service, self.root, database_path="/owner/project.db",
                purpose="Project experience", read={"enabled": True},
                record={"enabled": True, "kinds": ["lesson"], "evidence_kinds": ["user_statement"]})
        self.refresh(project())
        job = self.frozen(inputs=False, name="project", observed_id=OTHER)
        owner = job["job_contract"]["destination"]["owner"]
        self.assertIsNone(owner["db_id"])
        self.assertEqual(owner["observed_db_id"], OTHER)
        self.assertEqual(owner["unresolved_service"]["url"], "http://127.0.0.1:18774")
        _current, store, policy = recording.current_target(self.config, job)
        self.assertEqual(store.db_id, OTHER)
        self.assertIsNone(policy.db_id)  # The native proof was not rewritten.
        catalog = [{"db": "project", "name": "project", "state": "open",
                    "configured_path": "/owner/project.db", "db_id": DESTINATION}]
        with self.assertRaisesRegex(ValueError, "identity changed"):
            policy.catalog_identity(catalog, job["db_id"])
        self.write_service(service, "project", "http://127.0.0.1:19999")
        self.refresh(project())
        with self.assertRaisesRegex(ValueError, "background_owner_changed"):
            recording.current_target(self.config, job)

    def test_native_semantics_reuse_current_exact_proof_and_guide_content_stays_exact(self):
        import guidance
        from target_policy import TargetPolicy
        guide = {"id": OTHER, "content": "summary"}
        old = self.native(native_store(guide=guide), name="old-memory")
        replayed = []
        current_selection = old
        def replay(_path, _cli, _cwd, *, expected_selection_digest=None):
            self.assertEqual(expected_selection_digest, current_selection.digest)
            replayed.append(expected_selection_digest)
            return current_selection
        node = {"db": "project", "db_id": DESTINATION, "id": OTHER,
            "memory_kind": {"kind": "semantic"}, "summary": "Use topic tags only.",
            "summary_truncated": False, "content_fingerprint_codec": guidance.CODEC,
            "content_fingerprint": "b" * 64, "provenance": None}
        with patch("store_registry.native_select", side_effect=replay):
            original_policy = TargetPolicy.from_selected(old.named("destination"), old)
            owner = SimpleNamespace(db_id=DESTINATION, policy=original_policy, call=lambda *_: node)
            snapshot = guidance.collect_guidance(owner, {"tag_guide": guide},
                owner_binding=background_policy.owner_contract(old.named("destination"))).to_dict()
            job = self.frozen(inputs=False)
            job["guidance_snapshot"] = snapshot
            old_job = copy.deepcopy(job)
            replacement = copy.deepcopy(old.snapshot)
            replacement["digest"] = "c" * 64
            replacement["active"][0]["name"] = "renamed"
            replacement["active"][0]["store"]["owner"]["url"] = "http://127.0.0.1:19999"
            current_selection = NativeSelection(replacement, str(self.root / "new-memory.toml"), "mnemed")
            self.config["frozen_selection"] = current_selection.to_dict()
            _config, store, policy = recording.current_target(self.config, job)
            self.assertEqual(store.name, "renamed")
            self.assertEqual(policy.canonical()["registry_binding"]["selection"]["digest"], "c" * 64)
            owner.policy = policy
            guidance.revalidate_guidance(snapshot, owner, store.guidance,
                owner_binding=recording.guidance_binding(store, job, policy=policy))
            self.assertEqual(job, old_job)
            node["summary"] = "Different instructions."
            with self.assertRaisesRegex(ValueError, "guidance_stale"):
                guidance.revalidate_guidance(snapshot, owner, store.guidance,
                    owner_binding=recording.guidance_binding(store, job, policy=policy))
        self.assertIn("a" * 64, replayed)
        self.assertIn("c" * 64, replayed)

    def test_record_only_guide_uses_its_exact_operation_grant_not_ordinary_read(self):
        import guidance
        from librarian_policy import LibrarianBudget
        selector = {"id": OTHER, "content": "summary"}
        destination = native_store()
        guide_store = native_store(name="guide-owner", identifier=INPUT, read=False, guide=selector)
        self.native(destination, guide_store)
        node = {"db": "project", "db_id": INPUT, "id": OTHER,
            "memory_kind": {"kind": "semantic"}, "summary": "Use topic tags only.",
            "summary_truncated": False, "content_fingerprint_codec": guidance.CODEC,
            "content_fingerprint": "b" * 64, "provenance": None}
        operations = []
        class Owner:
            def __init__(owner, policy, _service, db_id, deadline, remaining_bytes, *, operation):
                owner.policy, owner.db_id = policy, db_id
                owner.deadline, owner.remaining_bytes = deadline, remaining_bytes
                operations.append(operation)
            def __enter__(owner): return owner
            def __exit__(owner, *_): pass
            def call(owner, _name, _args):
                owner.remaining_bytes -= len(json.dumps(node).encode())
                return node
        def identity(_service, _root, *, store_target, spent_native_bytes, **_):
            return {"outcome": "ok", "db_id": store_target.db_id,
                    "native_work": {"decoded_bytes": spent_native_bytes + 100}}
        def replay(_path, _cli, _cwd, *, expected_selection_digest=None):
            self.assertEqual(expected_selection_digest, self.selected.digest)
            return self.selected
        with patch("store_registry.native_select", side_effect=replay), \
             patch("guidance.GuidanceOwner", Owner), \
             patch("hook_recall.resolve_project_identity", side_effect=identity), \
             patch("hook_recall.collect_overlap") as overlap, \
             patch("recording_contract.overlap_plan", return_value=({}, None)):
            acquired = recording.collect(self.config, {"evidence": [{"content": [{"text": "Task"}]}]},
                                         budget=LibrarianBudget(), seconds=5)
            self.assertEqual(acquired.input_stores, ())
            self.assertEqual([store.name for store in acquired.guidance_stores], ["guide-owner"])
            self.assertTrue(operations)
            self.assertEqual(set(operations), {"record"})
            overlap.assert_not_called()
            _store, _policy, fields = recording.freeze_destination(acquired, "destination", seconds=5)
            job = {"phase": "frozen", "frozen_selection": self.selected.to_dict(), **fields}
            self.assertEqual(recording.current_target(self.config, job)[1].db_id, DESTINATION)
            # Guide authority is not ambient read authority for overlap cards.
            with self.assertRaisesRegex(ValueError, "input_not_readable"):
                recording.freeze_destination(replace(acquired, input_stores=(acquired.stores[1],)),
                                             "destination", seconds=5)
            for change in ("record", "selector"):
                changed = copy.deepcopy(guide_store)
                if change == "record":
                    changed["eligible"].update(record=False, write=False)
                else:
                    changed["store"]["guidance"]["tag_guide"]["id"] = DESTINATION
                self.native(destination, changed, digest="d" * 64)
                with self.assertRaisesRegex(ValueError, "background_"):
                    recording.current_target(self.config, job)


if __name__ == "__main__":
    unittest.main()
