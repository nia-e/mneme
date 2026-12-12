"""Synthetic recording-job sandbox, clock and assessment fixtures.

The calling test owns cleanup; close() also ends a loop iteration's patches early.
There are deliberately no discoverable tests or TestCase subclasses here.
"""
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

import fixture_source_turn as source
import recording_contract as contract
import recording_jobs as jobs
import capture_source


DB_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
OTHER_DB = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
SESSION = "recording-session"
PROMPT = "no, R5"


class FakeRuntime:
    def __init__(self, owner, *, reason="proposed", kind="lesson", associate=False, routing=False):
        self.owner, self.reason, self.kind, self.associate = owner, reason, kind, associate
        self.routing = routing
        self.calls = []

    def assess(self, observation, overlap, *, timeout):
        self.calls.append((observation, overlap, timeout))
        self.owner.checks.assertEqual(self.owner.state()["jobs"][0]["phase"], "assessing")
        result = {"reason": self.reason, "provider_attempt": True,
                  "usage": {"input_tokens": 20, "output_tokens": 5}}
        if self.reason == "proposed":
            _, context = contract.prepare(observation, overlap)
            self.owner.checks.assertIsInstance(context, contract.ValidationContext)
            binding = context.bindings[0]
            citation = contract.Citation(binding.evidence_id, binding.kind,
                                         binding.source_ref_json, binding.source_field, binding.rendering)
            target = context.association_bindings[0] if self.associate else None
            citations = [citation]
            if target is not None and target.origin == "delivery":
                marker = next(b for b in context.bindings if b.kind == "memory_delivery")
                citations.append(contract.Citation(marker.evidence_id, marker.kind,
                                                   marker.source_ref_json, marker.source_field,
                                                   marker.rendering))
            result["proposal"] = contract.Proposal(self.kind, "User chose R5.",
                                                   "The user corrected the target to R5.", tuple(citations),
                                                   target)
            if self.routing:
                result["proposal"] = contract.validate_answer({"proposal": {
                    "kind": "lesson", "summary": "Use R5 under the chosen compatibility constraint.",
                    "body": "The user explicitly selected R5 rather than the delivered R6 advice.",
                    "evidence_ids": [b.evidence_id for b in context.bindings
                                     if b.kind in ("user_statement", "memory_delivery")],
                    "associate_with": None, "routing_judgment": {
                        "target": "shown001", "sign": "weaken", "conditions": "Compatibility requires R5.",
                        "rationale": "The user's explicit constraint rules out R6.", "corrects": None}}}, context)["proposal"]
        return result



class RecordingFixture:
    def __init__(self, checks):
        self.checks = checks
        self._cleanup = ExitStack()
        checks.addCleanup(self.close)
        temporary = tempfile.TemporaryDirectory()
        self._cleanup.callback(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "codex-home"
        self.sessions = self.home / "sessions"
        self.sessions.mkdir(parents=True)
        self.service = self.root / "synthetic-service.json"
        self.service.write_text(json.dumps({"mode": "connect", "url": "http://127.0.0.1:18766/",
            "database_name": "project", "database_path": str(self.root / "synthetic.db")}))
        self.config = {"state_dir": self.root / "state", "service_config": self.service,
                       "project_root": self.root, "memory_scope": "project",
                       "recording_mode": "automatic", "recall_mode": "async",
                       "reader_model": "gpt-6.1-sol", "librarian_effort": "medium"}
        self.now = 1000.0
        self.monotonic = 100.0
        self.boot = "synthetic-boot-witness"
        environment = patch.dict(os.environ, {"CODEX_HOME": str(self.home)})
        environment.start(); self._cleanup.callback(environment.stop)
        clock = patch("recording_jobs.time.time", side_effect=lambda: self.now)
        clock.start(); self._cleanup.callback(clock.stop)
        monotonic = patch("recording_jobs.time.monotonic", side_effect=lambda: self.monotonic)
        monotonic.start(); self._cleanup.callback(monotonic.stop)
        boot = patch("recording_jobs._boot_id", side_effect=lambda: self.boot)
        boot.start(); self._cleanup.callback(boot.stop)
        identity = patch("hook_recall.resolve_project_identity",
                         return_value={"outcome": "ok", "db_id": DB_ID, "native_work": {"decoded_bytes": 100}})
        self.identity = identity.start(); self._cleanup.callback(identity.stop)
        overlap = patch("hook_recall.collect_overlap",
                        return_value={"outcome": "empty", "cards": [], "db_id": DB_ID})
        self.overlap = overlap.start(); self._cleanup.callback(overlap.stop)
        self.reservations, self.accounts, self.writes = [], [], []
        self._real_claim = jobs._claim_assessment
        self._real_settle = jobs._settle_assessment
        self._cleanup.enter_context(patch.object(jobs, "_claim_assessment", side_effect=self.claim))
        self._cleanup.enter_context(patch.object(jobs, "_settle_assessment", side_effect=self.settle))

    def write_hook_config(self, path=None, **overrides):
        """Write/load a complete disposable Codex project or misc recipe."""
        import hooks
        from tag_config import FIELDS as tag_fields
        scope = self.config.get("memory_scope", "project")
        if capture_source.source_host(self.config) != "codex" or scope not in ("project", "misc"):
            raise ValueError("fixture hook writer supports Codex project and misc recipes")
        value = {"schema": hooks.CONFIG_SCHEMA_V11 if scope == "misc" else hooks.CONFIG_SCHEMA_V8,
                 "state_dir": str(Path(self.config["state_dir"]).resolve()),
                 "service_config": str(Path(self.config["service_config"]).resolve()),
                 "memory_scope": scope, "memory_mode": "async",
                 "reader_model": self.config["reader_model"],
                 "reader_codex": str(self.config.get("reader_codex", "codex")),
                 "librarian_effort": self.config["librarian_effort"],
                 "recording_mode": self.config["recording_mode"]}
        if scope == "misc":
            value.update(store_target=self.config["store_target"],
                         excluded_roots=self.config.get("excluded_roots", []))
        else:
            value["project_root"] = str(self.config["project_root"])
        for field in tag_fields | {"reader_auth", "reader_codex_sha256"}:
            if field in self.config:
                value[field] = self.config[field]
        value.update(overrides)
        path = Path(path) if path is not None else self.root / "synthetic-hook-config.json"
        path.write_text(json.dumps(value, default=str))
        self.config = hooks._config(path, cwd=self.config["project_root"],
                                    workspace_binding=self.config.get("workspace_binding"),
                                    seed_background=False)
        return self.config

    def close(self):
        self._cleanup.close()

    def path(self, session=SESSION):
        return self.sessions / (session + ".jsonl")

    def append(self, rows, session=SESSION):
        with self.path(session).open("ab") as stream:
            stream.write(source.encoded(rows))

    def event(self, turn="turn-1", *, session=SESSION, prompt=PROMPT):
        return {"session_id": session, "turn_id": turn, "prompt": prompt,
                "transcript_path": str(self.path(session))}

    def startup(self, session=SESSION, *, source_name="startup"):
        jobs.session_start(self.config, {"session_id": session, "source": source_name})

    def source_start(self, turn="turn-1", *, session=SESSION, prompt=PROMPT):
        if not self.path(session).exists():
            self.append([source.header(session)], session)
        self.append([source.start(turn), source.context(turn),
                     source.user(prompt, identifier="prompt-" + turn, turn=turn)], session)

    def source_complete(self, turn="turn-1", *, session=SESSION):
        self.append([source.assistant("R5, corrected.", identifier="answer-" + turn, turn=turn),
                     source.event("task_complete", turn)], session)

    def begin(self, turn="turn-1", *, session=SESSION):
        self.startup(session)
        self.source_start(turn, session=session)
        result = jobs.notice(self.config, self.event(turn, session=session))
        self.checks.assertEqual(result["outcome"], "admitted", result)
        return self.state(session)["jobs"][-1]

    def delivery_packet(self, *, turn="turn-1", text="Exact Mneme hook output"):
        return source.refresh_delivery_packet({"schema": "mneme.codex-memory-delivery.v4", "session_id": SESSION,
                "turn_id": turn, "rendered_text": text,
                "rendered_sha256": hashlib.sha256(text.encode()).hexdigest(),
                "displayed": [{"db_id": DB_ID, "node_id": OTHER_DB, "kind": "semantic",
                               "shown_summary": "Earlier mechanism.",
                               "full_get_fingerprint": "a" * 64}], "concerns": []})

    def closed(self):
        job = self.begin()
        self.source_complete()
        jobs.close_turn(self.config, SESSION, "turn-1")
        return job

    def state(self, session=SESSION):
        return jobs.inspect_state(self.config, session)

    def state_bytes(self, session=SESSION):
        return jobs.encoded(self.state(session))

    def state_exists(self, session=SESSION):
        try:
            self.state(session)
            return True
        except FileNotFoundError:
            return False

    def execution_path(self, session=SESSION):
        return capture_source.directory(self.config, "reader") / (
            hashlib.sha256(session.encode()).hexdigest() + ".accounting.sqlite3")

    def discard_session(self, session=SESSION):
        """Reset only this disposable fixture's exact synthetic session files."""
        state_dir = Path(self.config["state_dir"]).resolve()
        self.checks.assertTrue(state_dir.is_relative_to(self.root.resolve()))
        database = self.execution_path(session)
        reader_json = database.with_suffix("").with_suffix(".json")
        for path in (database, Path(str(database) + "-journal"), Path(str(database) + "-wal"),
                     Path(str(database) + "-shm"), reader_json, jobs._path(self.config, session),
                     jobs._cancel_path(self.config, session)):
            path.unlink(missing_ok=True)
        prefix = hashlib.sha256(session.encode()).hexdigest() + "-"
        if jobs._directory(self.config).is_dir():
            for path in jobs._directory(self.config).glob(prefix + "*.cancel"):
                path.unlink()

    def write_state(self, value, session=SESSION):
        from background_state import Snapshot, transaction
        with transaction(self.config, session, create=True) as store:
            data = store.load_recording(default=jobs._new(session, config=self.config), include_unsettled=True)
            prior = {job["key"]: job for job in data["jobs"]}
            replacements = []
            for job in value["jobs"]:
                replacement = Snapshot(job)
                previous = prior.get(job.get("key"))
                if previous is not None:
                    replacement._loaded_fields = frozenset(previous)
                replacements.append(replacement)
            data.clear()
            data.update(value)
            data["jobs"] = replacements
            jobs._persist(store, data)

    def mutate(self, mutation, session=SESSION):
        from background_state import transaction
        with transaction(self.config, session) as store:
            data = store.load_recording(include_unsettled=True)
            self.checks.assertIsNotNone(data)
            mutation(data)
            jobs._persist(store, data)

    def claim(self, config, session, key, fields):
        result = self._real_claim(config, session, key, fields)
        if result:
            self.checks.assertEqual(self.state(session)["jobs"][0]["phase"], "assessing")
            self.reservations.append(key)
        return result

    def settle(self, config, session, key, result):
        self.accounts.append((key, result))
        return self._real_settle(config, session, key, result)

    @contextmanager
    def assessment_hooks(self, *, after_claim=None, before_settle=None):
        """Inject a boundary failure around real durable claim/settlement work."""
        def claimed(config, session, key, fields):
            granted = self.claim(config, session, key, fields)
            if granted and after_claim is not None:
                after_claim(key)
            return granted

        def settled(config, session, key, result):
            if before_settle is not None and before_settle(key, result) is False:
                self.accounts.append((key, result))
                return False
            return self.settle(config, session, key, result)

        with patch.object(jobs, "_claim_assessment", side_effect=claimed), \
                patch.object(jobs, "_settle_assessment", side_effect=settled):
            yield

    def native_write(self, config, job, timeout):
        self.checks.assertEqual(self.state()["jobs"][0]["phase"], "write_intent")
        self.writes.append((config, dict(job), timeout))
        return {"db": "project", "db_id": DB_ID, "id": OTHER_DB,
                "readback_status": "verified", "replayed": False}

    def step(self, runtime=None, *, native_write=None, native_maintenance=None):
        runtime = runtime or FakeRuntime(self)
        worked = jobs.step(self.config, SESSION, runtime,
                           native_write=native_write or self.native_write,
                           native_maintenance=native_maintenance)
        return worked, runtime
