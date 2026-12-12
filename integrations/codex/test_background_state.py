"""Disposable shared-session persistence contracts; no live state or inference."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import background_state as state
import host_files


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def recording(session="session"):
    return {"session_id": session, "watermark": -1, "fresh": False,
            "ended": False, "jobs": [], "receipts": [], "counts": {}}


def job(key, phase="observing", **extra):
    return {"key": key, "turn_id": "turn-" + key, "phase": phase,
            "source_host": "codex", **extra}


class SessionCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.config = {"state_dir": self.root / "state"}
        self.session = "session"

    def paths(self, config=None, session=None):
        return state.paths(config or self.config, session or self.session)

    def transaction(self, *, create=False, config=None, session=None):
        return state.transaction(config or self.config, session or self.session,
                                 create=create)

    def fresh(self):
        with self.transaction(create=True) as store:
            store.save_reader({"active": None, "generation": "a" * 32})

    def snapshot(self):
        """Exact regular-file bytes/mode/mtime; ignore access-time changes on reads."""
        result = {}
        for path in self.root.rglob("*"):
            if path.is_symlink():
                result[str(path.relative_to(self.root))] = ("link", os.readlink(path))
            elif path.is_file():
                info = path.stat()
                result[str(path.relative_to(self.root))] = (
                    path.read_bytes(), info.st_mode & 0o777, info.st_mtime_ns)
        return result

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_bytes(value)
        path.chmod(0o600)


class AdmissionTests(SessionCase):
    def test_existing_only_and_inspection_do_not_create_a_missing_session(self):
        before = self.snapshot()
        with self.assertRaises(FileNotFoundError):
            with self.transaction():
                self.fail("missing session was created")
        with self.assertRaises(FileNotFoundError):
            with state.inspect_session(self.config, self.session):
                self.fail("missing inspection was interpreted as an empty store")
        self.assertEqual(self.snapshot(), before)

    def test_host_namespaces_do_not_fall_back_to_another_hosts_session(self):
        self.fresh()
        claude = {**self.config, "source_host": "claude_code",
                  "schema": "mneme.claude-hooks.config.v1"}
        self.assertNotEqual(self.paths().database, self.paths(claude).database)
        before = self.snapshot()
        with self.assertRaises(FileNotFoundError):
            with state.inspect_session(claude, self.session):
                self.fail("the other host's existing session became a fallback")
        self.assertEqual(self.snapshot(), before)

    def test_configured_directory_alias_resolves_to_the_same_session_and_lock(self):
        self.fresh()
        alias = self.root / "same-state"
        alias.symlink_to(self.config["state_dir"], target_is_directory=True)
        alternate = {"state_dir": alias}
        self.assertEqual(self.paths(alternate), self.paths())
        with self.transaction(config=alternate) as store:
            reader = store.load_reader()
            reader["active"] = {"turn": "same namespace"}
            store.save_reader(reader)
        self.assertEqual(state.read_reader(self.config, self.session)["active"],
                         {"turn": "same namespace"})

    def test_fresh_state_has_both_old_writer_fences_and_one_execution_database(self):
        self.fresh()
        paths = self.paths()
        self.assertTrue(paths.database.is_file())
        reader = json.loads(paths.reader.read_bytes())
        recorder = json.loads(paths.recording.read_bytes())
        for marker in (reader, recorder):
            self.assertEqual(marker["schema"], "mneme.background-state.redirect.v1")
            self.assertEqual(marker["store_schema"], "mneme.background-session.v1")
            self.assertEqual(marker["host"], "codex")
            self.assertEqual(marker["session"], self.session)
            self.assertNotIn("active", marker)
            self.assertNotIn("jobs", marker)
        self.assertEqual(reader["identity"], recorder["identity"])
        with state.inspect_session(self.config, self.session) as store:
            self.assertEqual(store.load_reader()["generation"], "a" * 32)
            self.assertEqual(store.db.execute("SELECT schema,identity FROM meta").fetchone(),
                             ("mneme.background-session.v1", reader["identity"]))

    def test_legacy_reader_or_recorder_is_not_implicitly_adopted(self):
        for lane, schema in (("reader", "mneme.codex-reader.state.v3"),
                             ("recording", "mneme.codex-recording.state.v1")):
            with self.subTest(lane=lane):
                config = {"state_dir": self.root / lane}
                paths = self.paths(config)
                selected = getattr(paths, lane)
                original = json.dumps({"schema": schema, "retained": "evidence"}).encode()
                self.write(selected, original)
                with self.assertRaises(state.StoreError):
                    with self.transaction(create=True, config=config):
                        self.fail("legacy state was silently converted")
                self.assertEqual(selected.read_bytes(), original)
                self.assertFalse(paths.database.exists())

    def test_unknown_database_schema_and_owner_mismatch_are_readonly_refusals(self):
        self.fresh()
        path = self.paths().database
        for column, value in (("schema", "mneme.background-session.v99"),
                              ("host", "other-host"), ("session", "different-session")):
            with self.subTest(column=column):
                with closing(sqlite3.connect(path)) as db, db:
                    original = db.execute(f"SELECT {column} FROM meta").fetchone()[0]
                    db.execute(f"UPDATE meta SET {column}=?", (value,))
                before = self.snapshot()
                for context in (self.transaction(), state.inspect_session(self.config, self.session)):
                    with self.assertRaises(state.StoreError):
                        with context:
                            self.fail("unsupported state was admitted")
                self.assertEqual(self.snapshot(), before)
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute(f"UPDATE meta SET {column}=?", (original,))

    def test_corrupt_database_is_not_replaced_with_empty_state(self):
        self.fresh()
        self.paths().database.write_bytes(b"not a sqlite database; retain this evidence")
        before = self.snapshot()
        with self.assertRaises((state.StoreError, sqlite3.DatabaseError)):
            with self.transaction(create=True):
                self.fail("corrupt store was replaced")
        self.assertEqual(self.snapshot(), before)

    def test_missing_current_fence_does_not_authorize_recreation(self):
        self.fresh()
        self.paths().recording.unlink()
        before = self.snapshot()
        with self.assertRaises(state.StoreError):
            with self.transaction(create=True):
                self.fail("a missing current fence was recreated without evidence")
        self.assertEqual(self.snapshot(), before)

    def test_orphan_sqlite_sidecars_prevent_fresh_creation(self):
        for suffix in ("-journal", "-wal", "-shm"):
            with self.subTest(suffix=suffix):
                config = {"state_dir": self.root / suffix.removeprefix("-")}
                paths = self.paths(config)
                sidecar = Path(str(paths.database) + suffix)
                self.write(sidecar, b"unknown unfinished sqlite state")
                with self.assertRaises(state.StoreError):
                    with self.transaction(create=True, config=config):
                        self.fail("orphan sidecar was ignored")
                self.assertEqual(sidecar.read_bytes(), b"unknown unfinished sqlite state")
                self.assertFalse(paths.database.exists())
                self.assertFalse(paths.reader.exists())
                self.assertFalse(paths.recording.exists())

    def test_closed_wal_header_is_refused_before_sqlite_creates_sidecars(self):
        self.fresh()
        path = self.paths().database
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        # A closed, checkpointed WAL database still advertises WAL in its header.
        self.assertEqual(path.read_bytes()[18:20], b"\x02\x02")
        for suffix in ("-journal", "-wal", "-shm"):
            self.assertFalse(Path(str(path) + suffix).exists())
        before = self.snapshot()
        for context in (state.inspect_session(self.config, self.session), self.transaction()):
            with self.assertRaises(state.StoreError):
                with context:
                    self.fail("WAL header was admitted as rollback-journal state")
            self.assertEqual(self.snapshot(), before)

    def test_database_symlink_and_hardlink_are_not_followed_or_repaired(self):
        paths = self.paths()
        victim = self.root / "victim"
        self.write(victim, b"unrelated retained evidence")
        paths.database.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        paths.database.symlink_to(victim)
        with self.assertRaises((state.StoreError, OSError, ValueError)):
            with self.transaction(create=True):
                self.fail("database symlink was followed")
        self.assertEqual(victim.read_bytes(), b"unrelated retained evidence")
        self.assertTrue(paths.database.is_symlink())
        paths.database.unlink()
        self.fresh()
        os.link(paths.database, self.root / "alias.sqlite3")
        before = self.snapshot()
        with self.assertRaises((state.StoreError, OSError, ValueError)):
            with self.transaction():
                self.fail("multiply-linked database was admitted")
        self.assertEqual(self.snapshot(), before)

    def test_readonly_inspection_never_repairs_or_updates_control(self):
        self.fresh()
        before = self.snapshot()
        with state.inspect_session(self.config, self.session) as store:
            self.assertIsNone(store.load_reader()["active"])
            with self.assertRaises((state.StoreError, sqlite3.OperationalError)):
                store.save_reader({"active": "unexpected mutation"})
            with self.assertRaises(sqlite3.OperationalError):
                store.db.execute("UPDATE meta SET extra='{}'")
        self.assertIsNone(state.read_reader(self.config, self.session)["active"])
        self.assertEqual(self.snapshot(), before)

    def test_inspection_reads_committed_state_without_waiting_for_the_writer_lock(self):
        self.fresh()
        with self.transaction() as writer:
            reader = writer.load_reader()
            reader["active"] = {"turn": "not committed yet"}
            writer.save_reader(reader)
            writer.remember_recording_turn("new-turn", "new-job", 42)
            with state.inspect_session(self.config, self.session) as observer:
                self.assertIsNone(observer.load_reader()["active"])
                self.assertIsNone(observer.recording_turn("new-turn"))
        with state.inspect_session(self.config, self.session) as observer:
            self.assertEqual(observer.load_reader()["active"], {"turn": "not committed yet"})
            self.assertEqual(observer.recording_turn("new-turn"), {"key": "new-job", "start_offset": 42})

    def test_fresh_creation_refuses_old_recorder_lock_contention_without_publication(self):
        paths = self.paths()
        paths.recording_lock.parent.mkdir(parents=True, mode=0o700)
        descriptor = host_files.open_regular(paths.recording_lock, os.O_CREAT | os.O_RDWR)
        try:
            host_files.lock_file(descriptor, blocking=False)
            with self.assertRaises(BlockingIOError):
                with self.transaction(create=True):
                    self.fail("fresh publication crossed an active old recording writer")
            self.assertFalse(paths.database.exists())
            self.assertFalse(paths.reader.exists())
            self.assertFalse(paths.recording.exists())
        finally:
            os.close(descriptor)
        self.fresh()

    def test_existing_session_transaction_does_not_reacquire_its_workers_lease(self):
        self.fresh()
        descriptor = host_files.open_regular(self.paths().worker, os.O_RDWR)
        try:
            host_files.lock_file(descriptor, blocking=False)
            with self.transaction() as store:
                reader = store.load_reader()
                reader["active"] = {"turn": "worker owns lease"}
                store.save_reader(reader)
        finally:
            os.close(descriptor)
        self.assertEqual(state.read_reader(self.config, self.session)["active"],
                         {"turn": "worker owns lease"})

    def test_each_fresh_publication_cut_has_an_exact_reopen_path(self):
        for cut in ("initial_database_durable", "reader_redirect_durable",
                    "recording_redirect_durable", "initial_database_published"):
            with self.subTest(cut=cut):
                config = {"state_dir": self.root / cut}

                def fail_at(name):
                    if name == cut:
                        raise OSError("injected publication cut")

                with patch.object(state, "_checkpoint", side_effect=fail_at):
                    with self.assertRaisesRegex(OSError, "injected publication cut"):
                        with self.transaction(create=True, config=config):
                            self.fail("injected publication cut did not fire")
                paths = self.paths(config)
                selected = paths.database if paths.database.exists() else paths.initializing
                with closing(sqlite3.connect(selected.as_uri() + "?mode=ro", uri=True)) as db:
                    identity = db.execute("SELECT identity FROM meta").fetchone()[0]
                with self.transaction(create=True, config=config) as store:
                    self.assertEqual(store.db.execute("SELECT identity FROM meta").fetchone()[0], identity)
                    store.save_reader({"active": {"turn": "after exact recovery"}})
                self.assertFalse(paths.initializing.exists())
                self.assertEqual(json.loads(paths.reader.read_bytes())["identity"], identity)
                self.assertEqual(json.loads(paths.recording.read_bytes())["identity"], identity)
                self.assertEqual(state.read_reader(config, self.session)["active"],
                                 {"turn": "after exact recovery"})

    @unittest.skipIf(host_files.WINDOWS, "Unix directory-fsync failure boundary")
    def test_initial_stage_directory_failure_retries_barriers_before_any_redirect(self):
        selected = self.paths()
        sync_directory = host_files.sync_directory
        original = None

        def fail_stage_directory(path):
            if Path(path) == selected.initializing.parent and selected.initializing.exists() and not selected.reader.exists():
                raise OSError("initial stage directory cut")
            return sync_directory(path)

        for attempt in range(2):
            with self.subTest(attempt=attempt):
                with patch.object(host_files, "sync_directory", side_effect=fail_stage_directory):
                    with self.assertRaisesRegex(OSError, "initial stage directory cut"):
                        with self.transaction(create=True):
                            self.fail("stage directory failure was ignored")
                self.assertTrue(selected.initializing.is_file())
                self.assertFalse(selected.database.exists())
                self.assertFalse(selected.reader.exists())
                self.assertFalse(selected.recording.exists())
                if original is None:
                    original = selected.initializing.read_bytes()
                else:
                    self.assertEqual(selected.initializing.read_bytes(), original)
        sync_file, publish = host_files.sync_file, state._publish_redirect
        calls = []

        def observed_file(path):
            calls.append(("file", Path(path)))
            return sync_file(path)

        def observed_directory(path):
            calls.append(("directory", Path(path)))
            return sync_directory(path)

        def observed_publish(path, marker):
            calls.append(("publish", Path(path)))
            return publish(path, marker)

        with patch.object(host_files, "sync_file", side_effect=observed_file), \
                patch.object(host_files, "sync_directory", side_effect=observed_directory), \
                patch.object(state, "_publish_redirect", side_effect=observed_publish):
            with self.transaction(create=True):
                pass
        payload = calls.index(("file", selected.initializing))
        directory = calls.index(("directory", selected.initializing.parent))
        redirect = calls.index(("publish", selected.reader))
        self.assertLess(payload, directory)
        self.assertLess(directory, redirect)
        self.assertFalse(selected.initializing.exists())
        # Admission clears exactly the one-time publication flag. Reconstruct
        # that single committed metadata edit independently, then compare bytes.
        expected = self.root / "expected-finalized.sqlite3"
        self.write(expected, original)
        with closing(sqlite3.connect(expected)) as db, db:
            self.assertEqual(json.loads(db.execute("SELECT extra FROM meta").fetchone()[0]),
                             {"fresh_initialization": 1})
            db.execute("UPDATE meta SET extra=? WHERE id=1", ("{}",))
        self.assertEqual(selected.database.read_bytes(), expected.read_bytes())

    @unittest.skipIf(host_files.WINDOWS, "Unix directory-fsync failure boundary")
    def test_final_database_rename_directory_failure_is_finalized_once_before_yield(self):
        selected = self.paths()
        sync_directory, sync_file = host_files.sync_directory, host_files.sync_file

        def fail_published_directory(path):
            if Path(path) == selected.database.parent and selected.database.exists() and not selected.initializing.exists():
                raise OSError("published database directory cut")
            return sync_directory(path)

        original = None
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                with patch.object(host_files, "sync_directory", side_effect=fail_published_directory):
                    with self.assertRaisesRegex(OSError, "published database directory cut"):
                        with self.transaction(create=True):
                            self.fail("work was admitted before the database directory barrier")
                self.assertTrue(selected.database.is_file())
                self.assertTrue(selected.reader.is_file())
                self.assertTrue(selected.recording.is_file())
                self.assertFalse(selected.initializing.exists())
                with closing(sqlite3.connect(selected.database.as_uri() + "?mode=ro", uri=True)) as db:
                    self.assertEqual(json.loads(db.execute("SELECT extra FROM meta").fetchone()[0]),
                                     {"fresh_initialization": 1})
                if original is None:
                    original = self.snapshot()
                else:
                    self.assertEqual(self.snapshot(), original)
        calls = []

        def observed_file(path):
            calls.append(("file", Path(path)))
            return sync_file(path)

        def observed_directory(path):
            calls.append(("directory", Path(path)))
            return sync_directory(path)

        with patch.object(host_files, "sync_file", side_effect=observed_file), \
                patch.object(host_files, "sync_directory", side_effect=observed_directory):
            with self.transaction():
                calls.append(("yield", None))
        self.assertLess(calls.index(("file", selected.database)),
                        calls.index(("directory", selected.database.parent)))
        self.assertLess(calls.index(("directory", selected.database.parent)),
                        calls.index(("yield", None)))
        # No domain edit was made, but finalization must nevertheless commit.
        with state.inspect_session(self.config, self.session) as store:
            self.assertNotIn("fresh_initialization", json.loads(store.db.execute("SELECT extra FROM meta").fetchone()[0]))
        before = self.snapshot()
        with patch.object(host_files, "sync_file", side_effect=AssertionError("ordinary transaction repeated publication fsync")), \
                patch.object(host_files, "sync_directory", side_effect=AssertionError("ordinary transaction repeated directory fsync")):
            with self.transaction():
                pass
        self.assertEqual(self.snapshot(), before)

    def crash_before_first_fence(self, config):
        code = """import os, sys
import background_state
def stop(name):
    if name == 'initial_database_durable':
        os._exit(73)
background_state._checkpoint = stop
with background_state.transaction({'state_dir': sys.argv[1]}, sys.argv[2], create=True):
    raise AssertionError('cut not reached')
"""
        completed = subprocess.run(
            [sys.executable, "-c", code, str(config["state_dir"]), self.session],
            capture_output=True, text=True, timeout=10,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
                 "PYTHONPATH": str(Path(__file__).resolve().parent)})
        self.assertEqual(completed.returncode, 73, completed.stderr)
        paths = self.paths(config)
        self.assertTrue(paths.initializing.is_file())
        self.assertFalse(paths.database.exists())
        self.assertFalse(paths.reader.exists())
        self.assertFalse(paths.recording.exists())
        return paths

    def test_abrupt_exit_before_first_fence_retains_a_recoverable_empty_stage(self):
        paths = self.crash_before_first_fence(self.config)
        with closing(sqlite3.connect(paths.initializing.as_uri() + "?mode=ro", uri=True)) as db:
            identity = db.execute("SELECT identity FROM meta").fetchone()[0]
        with self.transaction(create=True) as store:
            self.assertEqual(store.db.execute("SELECT identity FROM meta").fetchone()[0], identity)
            store.save_reader({"active": None})
        self.assertFalse(paths.initializing.exists())

    def test_stage_only_recovery_refuses_nonempty_or_wrong_owner_stages(self):
        for variant in ("nonempty", "wrong_owner"):
            with self.subTest(variant=variant):
                config = {"state_dir": self.root / variant}
                paths = self.crash_before_first_fence(config)
                with closing(sqlite3.connect(paths.initializing)) as db, db:
                    if variant == "nonempty":
                        db.execute("INSERT INTO control(kind,payload_version,payload) VALUES(?,?,?)",
                                   ("reader", 1, '{"retained":"not an empty initial stage"}'))
                    else:
                        db.execute("UPDATE meta SET session='unrelated-session'")
                before = self.snapshot()
                with self.assertRaises(state.StoreError):
                    with self.transaction(create=True, config=config):
                        self.fail("nonempty or unrelated stage was reinterpreted as fresh")
                self.assertEqual(self.snapshot(), before)

    def test_partial_fence_does_not_authorize_a_changed_stage(self):
        def cut(name):
            if name == "reader_redirect_durable":
                raise OSError("stop after first fence")
        with patch.object(state, "_checkpoint", side_effect=cut):
            with self.assertRaisesRegex(OSError, "stop after first fence"):
                with self.transaction(create=True):
                    self.fail("publication cut did not fire")
        paths = self.paths()
        with closing(sqlite3.connect(paths.initializing)) as db, db:
            db.execute("UPDATE meta SET extra=?", ('{"changed_after_fence":true}',))
        before = self.snapshot()
        with self.assertRaises(state.StoreError):
            with self.transaction(create=True):
                self.fail("changed staged bytes were published")
        self.assertEqual(self.snapshot(), before)

    def test_redirect_retry_flushes_a_matching_stage_before_publication(self):
        path = self.paths().reader
        path.parent.mkdir(parents=True, mode=0o700)
        marker = state.redirect_marker("codex", self.session, "d" * 32)
        stage = path.with_name(path.name + ".redirect-" + marker["identity"])
        # This cut is inside the payload barrier, not after a durable checkpoint.
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                with patch.object(state.os, "fsync", side_effect=OSError("payload fsync cut")):
                    with self.assertRaisesRegex(OSError, "payload fsync cut"):
                        state._publish_redirect(path, marker)
                self.assertTrue(stage.is_file())
                self.assertFalse(path.exists())
        state._publish_redirect(path, marker)
        self.assertFalse(stage.exists())
        self.assertEqual(json.loads(path.read_bytes()), marker)

    @unittest.skipIf(host_files.WINDOWS, "Unix directory-fsync failure boundary")
    def test_redirect_retry_finishes_payload_and_directory_barriers_after_rename(self):
        path = self.paths().reader
        path.parent.mkdir(parents=True, mode=0o700)
        marker = state.redirect_marker("codex", self.session, "e" * 32)
        stage = path.with_name(path.name + ".redirect-" + marker["identity"])
        with patch.object(host_files, "sync_directory", side_effect=OSError("directory fsync cut")):
            with self.assertRaisesRegex(OSError, "directory fsync cut"):
                state._publish_redirect(path, marker)
        self.assertTrue(path.is_file())
        self.assertFalse(stage.exists())
        original = path.read_bytes()
        # Exact published bytes are a retry proof, not proof the failed barriers ran.
        with patch.object(state.os, "fsync", side_effect=OSError("retry payload fsync cut")):
            with self.assertRaisesRegex(OSError, "retry payload fsync cut"):
                state._publish_redirect(path, marker)
        with patch.object(host_files, "sync_directory", side_effect=OSError("retry directory fsync cut")):
            with self.assertRaisesRegex(OSError, "retry directory fsync cut"):
                state._publish_redirect(path, marker)
        state._publish_redirect(path, marker)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(stage.exists())

    def crash_uncommitted_write(self, config):
        code = """import json, os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA cache_size=2')
db.execute('PRAGMA cache_spill=ON')
db.execute('PRAGMA synchronous=FULL')
db.execute('BEGIN IMMEDIATE')
db.execute('UPDATE control SET payload=? WHERE kind=?',
           (json.dumps({'active': {'turn': 'uncommitted'}}), 'reader'))
for i in range(64):
    db.execute('INSERT INTO recording_jobs(key,payload_version,phase,payload) VALUES(?,1,?,?)',
               ('j-%03d' % i, 'observing', json.dumps({'body': 'x' * 8192})))
os._exit(74)
"""
        completed = subprocess.run(
            [sys.executable, "-c", code, str(self.paths(config).database)],
            capture_output=True, text=True, timeout=10,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(completed.returncode, 74, completed.stderr)
        journal = Path(str(self.paths(config).database) + "-journal")
        self.assertTrue(journal.is_file())
        self.assertGreater(journal.stat().st_size, 512)
        return journal

    def test_hot_journal_inspection_is_readonly_and_writer_recovers_committed_state(self):
        self.fresh()
        journal = self.crash_uncommitted_write(self.config)
        before = self.snapshot()
        with self.assertRaisesRegex(state.StoreError, "recovery_required"):
            with state.inspect_session(self.config, self.session):
                self.fail("inspection observed an uncommitted or silently recovered value")
        self.assertEqual(self.snapshot(), before)
        with self.transaction() as store:
            self.assertIsNone(store.load_reader()["active"])
            self.assertEqual(store.recording_counts()["active"], 0)
        self.assertFalse(journal.exists())

    def test_hot_journal_owner_and_format_refusals_do_not_recover_original_files(self):
        for column, value in (("schema", "mneme.background-session.v99"),
                              ("host", "claude_code"), ("session", "other-session"),
                              ("identity", "f" * 32)):
            with self.subTest(column=column):
                config = {"state_dir": self.root / column}
                with self.transaction(create=True, config=config) as store:
                    store.save_reader({"active": None})
                with closing(sqlite3.connect(self.paths(config).database)) as db, db:
                    db.execute(f"UPDATE meta SET {column}=?", (value,))
                self.crash_uncommitted_write(config)
                before = self.snapshot()
                for context in (state.inspect_session(config, self.session),
                                self.transaction(config=config)):
                    with self.assertRaises(state.StoreError):
                        with context:
                            self.fail("unsupported owner or format was admitted")
                    after = self.snapshot()
                    changed = sorted(path for path in before.keys() | after.keys()
                                     if before.get(path) != after.get(path))
                    self.assertFalse(changed, "refused hot-journal admission changed " + ", ".join(changed))

    def test_inventory_is_readonly_body_free_and_explicit_about_unknown_state(self):
        secret = "private memory body must not be in an inventory"
        self.fresh()
        with self.transaction() as store:
            reader = store.load_reader()
            reader.update(active={"cue": secret}, ready={"cards": [{"body": secret}]}, worker_pid=None)
            store.save_reader(reader)
        unknown = self.paths(session="unknown")
        self.write(unknown.reader, b"not parseable background state")
        legacy = self.paths(session="legacy")
        self.write(legacy.reader, b'{"schema":"mneme.codex-reader.state.v2"}')
        before = self.snapshot()
        result = state.inventory(self.config)
        self.assertTrue(result["complete"])
        self.assertEqual(len(result["sessions"]), 3)
        self.assertEqual({row["state"] for row in result["sessions"]}, {"current", "unknown", "legacy"})
        self.assertNotIn(secret, json.dumps(result))
        self.assertEqual(self.snapshot(), before)

    def test_inventory_reports_partial_coverage_instead_of_empty_or_quiescent(self):
        for index in range(3):
            with self.transaction(create=True, session=f"s-{index}") as store:
                store.save_reader({"active": None})
        before = self.snapshot()
        result = state.inventory(self.config, limit=2)
        self.assertFalse(result["complete"])
        self.assertEqual(len(result["sessions"]), 2)
        self.assertEqual(self.snapshot(), before)

    def test_inventory_does_not_miss_a_recording_only_legacy_session(self):
        paths = self.paths()
        self.write(paths.recording, b'{"schema":"mneme.codex-recording.state.v1","session_id":"session"}')
        before = self.snapshot()
        result = state.inventory(self.config)
        self.assertTrue(result["complete"])
        self.assertEqual(len(result["sessions"]), 1)
        self.assertEqual(result["sessions"][0]["state"], "legacy")
        self.assertEqual(self.snapshot(), before)

    def test_inventory_recognizes_only_explicit_host_and_lane_legacy_schemas(self):
        schemas = {
            "codex": {"reader": ("mneme.codex-reader.state.v2", "mneme.codex-reader.state.v3"),
                      "recording": ("mneme.codex-recording.state.v1",)},
            "claude_code": {"reader": ("mneme.claude-reader.state.v1", "mneme.claude-reader.state.v2"),
                            "recording": ("mneme.claude-recording.state.v2",)},
        }
        secret = "inventory is not a private body endpoint"
        for host, lanes in schemas.items():
            other_host = "claude_code" if host == "codex" else "codex"
            for lane, known in lanes.items():
                other_lane = "recording" if lane == "reader" else "reader"
                variants = [("legacy", {"schema": schema, "body": secret}) for schema in known]
                variants += [("unknown", value) for value in (
                    {"schema": known[-1].rsplit("v", 1)[0] + "v99", "body": secret},
                    {"unrelated": secret}, [secret], None,
                    {"schema": schemas[other_host][lane][-1], "body": secret},
                    {"schema": lanes[other_lane][-1], "body": secret},
                )]
                for index, (expected, value) in enumerate(variants):
                    with self.subTest(host=host, lane=lane, variant=index):
                        config = {"state_dir": self.root / host / lane / str(index)}
                        if host == "claude_code":
                            config.update(source_host=host, schema="mneme.claude-hooks.config.v1")
                        self.write(getattr(self.paths(config), lane), json.dumps(value).encode())
                        before = self.snapshot()
                        result = state.inventory(config)
                        self.assertTrue(result["complete"])
                        self.assertEqual(len(result["sessions"]), 1)
                        self.assertEqual(result["sessions"][0]["state"], expected)
                        self.assertNotIn(secret, json.dumps(result))
                        self.assertEqual(self.snapshot(), before)

    def test_inventory_reports_noncanonical_candidate_names_as_unknown_evidence(self):
        names = ("session.json", digest(self.session).upper() + ".json",
                 "session.accounting.sqlite3", "session.accounting.sqlite3.initializing")
        for lane in ("reader", "recording"):
            for index, name in enumerate(names):
                with self.subTest(lane=lane, name=name):
                    config = {"state_dir": self.root / lane / str(index)}
                    directory = getattr(self.paths(config), lane).parent
                    self.write(directory / name, b"unrecognized retained state")
                    before = self.snapshot()
                    result = state.inventory(config)
                    self.assertTrue(result["complete"])
                    self.assertEqual(len(result["sessions"]), 1)
                    self.assertEqual(result["sessions"][0]["state"], "unknown")
                    self.assertEqual(self.snapshot(), before)

    def test_inventory_deduplicates_legacy_lanes_without_hiding_unknown_siblings(self):
        for name, recording_schema, expected in (
                ("both_legacy", "mneme.codex-recording.state.v1", "legacy"),
                ("future_recording", "mneme.codex-recording.state.v99", "unknown"),
                ("wrong_lane", "mneme.codex-reader.state.v3", "unknown")):
            with self.subTest(name=name):
                config = {"state_dir": self.root / name}
                selected = self.paths(config)
                self.write(selected.reader, b'{"schema":"mneme.codex-reader.state.v3"}')
                self.write(selected.recording, json.dumps({"schema": recording_schema}).encode())
                before = self.snapshot()
                result = state.inventory(config)
                self.assertTrue(result["complete"])
                self.assertEqual(len(result["sessions"]), 1)
                self.assertEqual(result["sessions"][0]["state"], expected)
                self.assertEqual(self.snapshot(), before)

    def test_inventory_future_current_markers_are_unknown_not_legacy(self):
        for lane in ("reader", "recording"):
            for field, value in (("schema", "mneme.background-state.redirect.v99"),
                                 ("store_schema", "mneme.background-session.v99")):
                with self.subTest(lane=lane, field=field):
                    config = {"state_dir": self.root / lane / field}
                    with self.transaction(create=True, config=config) as store:
                        store.save_reader({"active": None})
                    path = getattr(self.paths(config), lane)
                    marker = json.loads(path.read_bytes())
                    marker[field] = value
                    self.write(path, json.dumps(marker).encode())
                    before = self.snapshot()
                    result = state.inventory(config)
                    self.assertTrue(result["complete"])
                    self.assertEqual(len(result["sessions"]), 1)
                    self.assertEqual(result["sessions"][0]["state"], "unknown")
                    self.assertEqual(self.snapshot(), before)

    def test_inventory_preserves_missing_worker_fields_in_legacy_and_current_controls(self):
        for kind in ("legacy", "current"):
            for absent in ("worker_pid", "worker_identity"):
                with self.subTest(kind=kind, absent=absent):
                    config = {"state_dir": self.root / kind / absent}
                    control = {"schema": "mneme.codex-reader.state.v2",
                               "worker_pid": None, "worker_identity": None}
                    del control[absent]
                    if kind == "legacy":
                        self.write(self.paths(config).reader, json.dumps(control).encode())
                    else:
                        with self.transaction(create=True, config=config) as store:
                            store.save_reader(control)
                    before = self.snapshot()
                    result = state.inventory(config)
                    self.assertTrue(result["complete"])
                    self.assertEqual(len(result["sessions"]), 1)
                    row = result["sessions"][0]
                    self.assertEqual(row["state"], kind)
                    self.assertNotIn(absent, row["reader"])
                    if kind == "legacy":
                        self.assertFalse(row["legacy_admissible"])
                    self.assertEqual(self.snapshot(), before)

    def test_recording_only_inventory_requires_a_valid_legacy_envelope(self):
        valid = dict(recording(), schema="mneme.codex-recording.state.v1")
        variants = [("valid", valid, True),
                    ("schema_only", {"schema": valid["schema"]}, False),
                    ("no_jobs", {key: value for key, value in valid.items() if key != "jobs"}, False),
                    ("unknown_jobs", dict(valid, jobs={}), False),
                    ("invalid_watermark", dict(valid, watermark=False), False)]
        for name, document, admissible in variants:
            with self.subTest(name=name):
                config = {"state_dir": self.root / name}
                self.write(self.paths(config).recording, json.dumps(document).encode())
                before = self.snapshot()
                result = state.inventory(config)
                self.assertTrue(result["complete"])
                self.assertEqual(len(result["sessions"]), 1)
                row = result["sessions"][0]
                self.assertEqual(row["state"], "legacy")
                self.assertIsNone(row["reader"])
                self.assertEqual(row["legacy_admissible"], admissible)
                self.assertEqual(self.snapshot(), before)

    def test_paired_legacy_reader_inventory_requires_its_actual_accounting_database(self):
        capsule = Path(__file__).parent / "fixtures" / "background-state-be3fd124" / "cases"
        for host in ("codex", "claude_code"):
            case = capsule / host / "idle"
            session = json.loads((case / "case.json").read_bytes())["session"]
            for paired in (False, True):
                with self.subTest(host=host, paired=paired):
                    config = {"state_dir": self.root / host / str(paired)}
                    if host == "claude_code":
                        config.update(source_host=host, schema="mneme.claude-hooks.config.v1")
                    selected = self.paths(config, session)
                    self.write(selected.reader, (case / "reader.json").read_bytes())
                    if paired:
                        self.write(selected.database, (case / "reader.accounting.sqlite3").read_bytes())
                    before = self.snapshot()
                    result = state.inventory(config)
                    self.assertTrue(result["complete"])
                    self.assertEqual(len(result["sessions"]), 1)
                    row = result["sessions"][0]
                    self.assertEqual(row["state"], "legacy")
                    self.assertEqual(row["legacy_admissible"], paired)
                    self.assertEqual(self.snapshot(), before)

    @unittest.skipIf(sys.version_info < (3, 10), "genuine prior librarian uses Python 3.10 dataclass slots")
    def test_genuine_previous_writers_refuse_fresh_state_for_both_hosts(self):
        capsule = Path(__file__).parent / "fixtures" / "background-state-be3fd124"
        for host in ("codex", "claude_code"):
            with self.subTest(host=host):
                config = {"state_dir": self.root / host}
                if host == "claude_code":
                    config.update(source_host=host, schema="mneme.claude-hooks.config.v1")
                with self.transaction(create=True, config=config) as store:
                    store.save_reader({"active": None})
                    store.save_recording(store.load_recording(recording(self.session)))
                marker = {"schema": "mneme.synthetic-background-root.v1",
                          "host": host, "session": self.session}
                self.write(Path(config["state_dir"]) / ".synthetic-background-root.json",
                           json.dumps(marker).encode())
                before = self.snapshot()
                completed = subprocess.run(
                    [sys.executable, str(capsule / "probe.py"), "--root", str(config["state_dir"])],
                    capture_output=True, text=True, timeout=10,
                    env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
                self.assertEqual(completed.returncode, 0, completed.stderr)
                result = json.loads(completed.stdout)
                for lane in ("reader", "recording"):
                    self.assertFalse(result[lane]["success"], result)
                    self.assertFalse(result[lane]["callback_invoked"], result)
                self.assertEqual(self.snapshot(), before)


class EventAndControlTests(SessionCase):
    def event(self, store, turn="turn", kind="user_message"):
        return store.bind(kind, turn, digest(turn))[0]

    def test_additive_usage_fields_survive_reservation_and_settlement(self):
        self.fresh()
        event_extra = {"future_event_metric": {"value": [1, 2], "format": "future"}}
        aggregate_extra = {"future_aggregate_metric": {"value": 5, "unit": "opaque"}}
        with self.transaction() as store:
            event = self.event(store)
            event_usage = json.loads(store.db.execute("SELECT usage FROM events WHERE id=?", (event,)).fetchone()[0])
            aggregate = json.loads(store.db.execute("SELECT aggregate FROM meta").fetchone()[0])
            event_usage.update(event_extra)
            aggregate.update(aggregate_extra)
            store.db.execute("UPDATE events SET usage=? WHERE id=?", (json.dumps(event_usage), event))
            store.db.execute("UPDATE meta SET aggregate=?", (json.dumps(aggregate),))
        for action in ("reserve", "settle"):
            with self.subTest(action=action), self.transaction() as store:
                if action == "reserve":
                    self.assertTrue(store.reserve(event, "call", {"job": "future-compatible"}))
                else:
                    self.assertTrue(store.settle("call", {"provider_attempt": True,
                                                         "usage": {"input_tokens": 13, "output_tokens": 7}}))
                usage = json.loads(store.db.execute("SELECT usage FROM events WHERE id=?", (event,)).fetchone()[0])
                aggregate = json.loads(store.db.execute("SELECT aggregate FROM meta").fetchone()[0])
                self.assertEqual(usage["future_event_metric"], event_extra["future_event_metric"])
                self.assertEqual(aggregate["future_aggregate_metric"], aggregate_extra["future_aggregate_metric"])
                self.assertEqual(usage["attempts"], 1)
                self.assertEqual(aggregate["attempts"], 1)
                if action == "settle":
                    self.assertEqual(usage["input_tokens"], 13)
                    self.assertEqual(aggregate["output_tokens"], 7)

    def test_reader_control_and_external_claim_commit_or_roll_back_together(self):
        self.fresh()
        with self.assertRaisesRegex(RuntimeError, "injected cut"):
            with self.transaction() as store:
                reader = store.load_reader()
                reader["active"] = {"turn": "new"}
                store.save_reader(reader)
                event = self.event(store, "new")
                self.assertTrue(store.reserve(event, "new-claim", {}))
                raise RuntimeError("injected cut")
        with state.inspect_session(self.config, self.session) as store:
            self.assertIsNone(store.load_reader()["active"])
            self.assertIsNone(store.lookup("user_message", "new", digest("new")))
            self.assertEqual(store.db.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 0)

    def test_optional_reader_fields_survive_old_writer_updates_without_mirror_duplication(self):
        with self.transaction(create=True) as store:
            store.save_reader({"active": None, "future_optional": {"edition": "newer"},
                               "attempts": 123, "unknown_usage": True,
                               "reservation": {"fake": "derived"}, "reservation_call_id": "fake"})
        with self.transaction() as store:
            store.save_reader({"active": {"turn": "updated"}})
        with state.inspect_session(self.config, self.session) as store:
            reader = store.load_reader()
            self.assertEqual(reader["future_optional"], {"edition": "newer"})
            self.assertEqual(reader["active"], {"turn": "updated"})
            payload = json.loads(store.db.execute(
                "SELECT payload FROM control WHERE kind='reader'").fetchone()[0])
            for derived in ("attempts", "input_tokens", "output_tokens", "cached_input_tokens",
                            "reasoning_output_tokens", "unknown_usage", "routing_usage",
                            "reservation", "reservation_call_id"):
                self.assertNotIn(derived, payload)

    def test_loaded_reader_can_remove_an_obsolete_field_without_losing_future_fields(self):
        with self.transaction(create=True) as store:
            store.save_reader({"active": None, "last_selection": {"stale": True},
                               "future_optional": {"edition": 2}})
        with self.transaction() as store:
            reader = store.load_reader()
            reader.pop("last_selection")
            store.save_reader(reader)
        with state.inspect_session(self.config, self.session) as store:
            self.assertNotIn("last_selection", store.load_reader())
            self.assertEqual(store.load_reader()["future_optional"], {"edition": 2})

    def test_additive_sql_columns_with_defaults_do_not_break_named_writes(self):
        self.fresh()
        with closing(sqlite3.connect(self.paths().database)) as db, db:
            db.execute("ALTER TABLE control ADD COLUMN future_marker TEXT NOT NULL DEFAULT 'retained'")
            db.execute("ALTER TABLE events ADD COLUMN future_marker TEXT NOT NULL DEFAULT 'retained'")
        with self.transaction() as store:
            reader = store.load_reader(); reader["active"] = "updated"
            store.save_reader(reader)
            self.event(store)
        with state.inspect_session(self.config, self.session) as store:
            self.assertEqual(store.db.execute("SELECT future_marker FROM control").fetchone(), ("retained",))
            self.assertEqual(store.db.execute("SELECT future_marker FROM events").fetchone(), ("retained",))


class RecordingTests(SessionCase):
    def test_unknown_reader_control_version_does_not_disable_independent_recording(self):
        self.fresh()
        with self.transaction() as store:
            store.db.execute("UPDATE control SET payload_version=99 WHERE kind='reader'")
            original = store.db.execute("SELECT payload FROM control WHERE kind='reader'").fetchone()[0]
        with self.transaction() as store:
            with self.assertRaises(state.StoreError):
                store.load_reader()
            view = store.load_recording(recording())
            view["jobs"] = [job("independent")]
            store.save_recording(view)
        with state.inspect_session(self.config, self.session) as store:
            self.assertEqual(store.recording_counts()["active"], 1)
            self.assertEqual(store.db.execute(
                "SELECT payload_version,payload FROM control WHERE kind='reader'").fetchone(),
                (99, original))

    def test_projection_updates_do_not_erase_unknown_or_unloaded_jobs(self):
        with self.transaction(create=True) as store:
            view = store.load_recording(recording())
            view["future_metadata"] = {"keep": True}
            view["jobs"] = [job("active"), job("uncertain", "unresolved", intent={"request": "exact"})]
            store.save_recording(view)
            for key, version, phase in (("future-version", 2, "observing"),
                                        ("future-phase", 1, "new-stage")):
                store.db.execute(
                    "INSERT INTO recording_jobs(key,payload_version,phase,payload) VALUES(?,?,?,?)",
                    (key, version, phase, json.dumps(job(key, phase, unknown={"preserve": True}))))
        with self.transaction() as store:
            view = store.load_recording()
            self.assertEqual([item["key"] for item in view["jobs"]], ["active"])
            view.activity = ["private caller metadata"]
            view["jobs"][0]["polls"] = 1
            store.save_recording(view)
        with state.inspect_session(self.config, self.session) as store:
            self.assertEqual(store.recording_counts(), {"active": 1, "unsettled": 1, "unsupported": 2})
            self.assertEqual(store.get_recording_job("uncertain")["intent"], {"request": "exact"})
            self.assertEqual(store.load_recording()["future_metadata"], {"keep": True})
            for key in ("future-version", "future-phase"):
                raw = store.db.execute("SELECT payload FROM recording_jobs WHERE key=?", (key,)).fetchone()[0]
                self.assertEqual(json.loads(raw)["unknown"], {"preserve": True})

    def test_projection_cannot_overwrite_an_unloaded_unresolved_job(self):
        with self.transaction(create=True) as store:
            view = store.load_recording(recording())
            view["jobs"] = [job("held", "unresolved", intent={"must": "survive"})]
            store.save_recording(view)
        with self.assertRaises(state.StoreError):
            with self.transaction() as store:
                view = store.load_recording()
                self.assertEqual(view["jobs"], [])
                view["jobs"] = [job("held")]
                store.save_recording(view)
        with state.inspect_session(self.config, self.session) as store:
            self.assertEqual(store.get_recording_job("held")["intent"], {"must": "survive"})

    def test_direct_key_update_can_retain_uncertain_evidence_without_loading_other_jobs(self):
        with self.transaction(create=True) as store:
            view = store.load_recording(recording())
            view["jobs"] = [job("one"), job("two", "unresolved", intent={"operation": "saved-maybe"})]
            store.save_recording(view)
        with self.transaction() as store:
            view = store.load_recording(key="two")
            self.assertEqual([item["key"] for item in view["jobs"]], ["two"])
            view["jobs"][0]["diagnostic"] = "inspection retained uncertainty"
            store.save_recording(view)
        with state.inspect_session(self.config, self.session) as store:
            self.assertEqual(store.recording_counts()["active"], 1)
            held = store.get_recording_job("two")
            self.assertEqual(held["phase"], "unresolved")
            self.assertEqual(held["intent"], {"operation": "saved-maybe"})

    def test_loaded_job_can_remove_finished_stage_data_and_preserve_unknown_fields(self):
        with self.transaction(create=True) as store:
            view = store.load_recording(recording())
            view["jobs"] = [job("work", stale_stage={"remove": True}, future_optional={"keep": True})]
            store.save_recording(view)
        with self.transaction() as store:
            view = store.load_recording(key="work")
            view["jobs"][0].pop("stale_stage")
            view["jobs"][0]["polls"] = 2
            store.save_recording(view)
        with state.inspect_session(self.config, self.session) as store:
            retained = store.get_recording_job("work")
            self.assertNotIn("stale_stage", retained)
            self.assertEqual(retained["future_optional"], {"keep": True})
            self.assertEqual(retained["polls"], 2)

    def test_unsettled_history_does_not_consume_runnable_capacity_and_is_paged(self):
        with self.transaction(create=True) as store:
            for index in range(80):
                view = store.load_recording(recording())
                view["jobs"].append(job(f"held-{index:03}", "unresolved"))
                store.save_recording(view)
            view = store.load_recording()
            self.assertEqual(view["jobs"], [])
            view["jobs"] = [job(f"active-{index:03}") for index in range(64)]
            store.save_recording(view)
        with state.inspect_session(self.config, self.session) as store:
            self.assertEqual(store.recording_counts(), {"active": 64, "unsettled": 80, "unsupported": 0})
            self.assertEqual(len(store.load_recording()["jobs"]), 64)
            cursor = None
            seen = []
            for _ in range(6):
                page = store.recording_unsettled(limit=16, after=cursor)
                self.assertLessEqual(len(page["jobs"]), 16)
                seen.extend(item["key"] for item in page["jobs"])
                cursor = page["next_cursor"]
                if cursor is None:
                    break
            self.assertIsNone(cursor)
            self.assertEqual(seen, [f"held-{index:03}" for index in range(80)])

    def test_finality_tombstones_outlive_bounded_receipt_history(self):
        with self.transaction(create=True) as store:
            view = store.load_recording(recording())
            for index in range(40):
                turn, key = f"turn-{index}", f"job-{index}"
                store.remember_recording_turn(turn, key, index * 100)
                view["receipts"] = (view["receipts"] + [{"turn_id": turn, "outcome": "saved"}])[-16:]
                store.save_recording(view)
            with self.assertRaises(state.StoreError):
                store.remember_recording_turn("turn-0", "different-job", 0)
        with state.inspect_session(self.config, self.session) as store:
            self.assertEqual(store.recording_turn("turn-0"), {"key": "job-0", "start_offset": 0})
            self.assertEqual(len(store.recording_receipts()), 16)
            self.assertNotIn("turn-0", {item["turn_id"] for item in store.recording_receipts()})

    def test_unknown_source_coordinate_can_be_enriched_but_never_reassigned(self):
        with self.transaction(create=True) as store:
            self.assertTrue(store.remember_recording_turn("turn", "job"))
            self.assertEqual(store.recording_turn("turn"), {"key": "job", "start_offset": None})
            self.assertFalse(store.remember_recording_turn("turn", "job", 123))
            self.assertFalse(store.remember_recording_turn("turn", "job"))
            self.assertEqual(store.recording_turn("turn"), {"key": "job", "start_offset": 123})
            with self.assertRaises(state.StoreError):
                store.remember_recording_turn("turn", "job", 124)
            with self.assertRaises(state.StoreError):
                store.remember_recording_turn("turn", "another-job", 123)
        with state.inspect_session(self.config, self.session) as store:
            self.assertEqual(store.recording_turn("turn"), {"key": "job", "start_offset": 123})

    def test_recording_phase_and_provider_claim_are_atomic(self):
        with self.transaction(create=True) as store:
            view = store.load_recording(recording())
            view["jobs"] = [job("work")]
            store.save_recording(view)
            event = store.bind("turn_end", "turn-work", digest("source"))[0]
        with self.assertRaisesRegex(RuntimeError, "claim cut"):
            with self.transaction() as store:
                view = store.load_recording(key="work")
                view["jobs"][0]["phase"] = "assessing"
                self.assertTrue(store.reserve(event, "assessment", {"recording": "work"}, stage="recording"))
                store.save_recording(view)
                raise RuntimeError("claim cut")
        with state.inspect_session(self.config, self.session) as store:
            self.assertEqual(store.get_recording_job("work")["phase"], "observing")
            self.assertEqual(store.db.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 0)
        with self.transaction() as store:
            view = store.load_recording(key="work")
            view["jobs"][0]["phase"] = "assessing"
            self.assertTrue(store.reserve(event, "assessment", {"recording": "work"}, stage="recording"))
            store.save_recording(view)
        with state.inspect_session(self.config, self.session) as store:
            self.assertEqual(store.get_recording_job("work")["phase"], "assessing")
            self.assertEqual(store.db.execute("SELECT status FROM calls WHERE id='assessment'").fetchone(), ("reserved",))

    def test_job_and_receipt_byte_limits_refuse_without_partial_publication(self):
        self.fresh()
        for field, value in (("jobs", [job("large", body="x" * (32 * 1024))]),
                             ("receipts", [{"body": "x" * 8192}])):
            with self.subTest(field=field):
                before = self.snapshot()
                with self.assertRaises(state.StoreError):
                    with self.transaction() as store:
                        view = store.load_recording(recording())
                        view[field] = value
                        store.save_recording(view)
                self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
