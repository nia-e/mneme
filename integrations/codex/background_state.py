"""The durable job journal for one background session.

SQLite is the execution authority. The two tiny JSON files at historical reader
and recording paths are immutable old-writer fences, not mirrors. Optional usage
is diagnostic data: it never admits or refuses a job. This format changes only
when serialized meaning changes, not when Mneme or an executable is upgraded.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3

import capture_source
import host_files
from rollout_primitives import decode_json, encoded

SCHEMA = "mneme.background-session.v1"
REDIRECT_SCHEMA = "mneme.background-state.redirect.v1"
PAYLOAD_VERSION = 1
ID = re.compile(r"^[A-Za-z0-9_:.-]{1,256}$")
DIGEST = re.compile(r"^[0-9a-f]{64}$")
NONCE = re.compile(r"^[0-9a-f]{32}$")
MAX_READER_BYTES = 64 * 1024
MAX_CONTROL_BYTES = 256 * 1024
MAX_JOB_BYTES = 32 * 1024
MAX_JOBS = 64
MAX_RECEIPTS = 16
MAX_RECEIPT_BYTES = 8192
MAX_CALL_BYTES = 8192
MAX_MARKER_BYTES = 2048
MAX_INITIAL_BYTES = 1024 * 1024
# Crash qualification copies at most this aggregate database+journal envelope.
# Larger stores remain intact and require explicit operator recovery instead of
# an unbounded foreground copy. Ordinary opens do not copy the database.
MAX_RECOVERY_BYTES = 64 * 1024 * 1024
ACTIVE_PHASES = frozenset({"admitted", "observing", "assessing", "frozen",
                           "write_intent", "nomination_frozen"})
KNOWN_PHASES = ACTIVE_PHASES | {"unresolved"}
FIELDS = ("attempts", "input_tokens", "output_tokens", "cached_input_tokens",
          "reasoning_output_tokens", "unknown_usage")
DERIVED_READER_FIELDS = frozenset((*FIELDS, "routing_usage", "reservation", "reservation_call_id"))


class StoreError(ValueError):
    """An explicit missing/unsupported/inconsistent execution-state boundary."""


@dataclass(frozen=True)
class Paths:
    reader: Path
    lock: Path
    worker: Path
    database: Path
    recording: Path
    recording_lock: Path
    initializing: Path


def paths(config, session):
    _identity(capture_source.source_host(config), session)
    root = Path(config["state_dir"])
    if not root.is_absolute():
        raise StoreError("background_state_path_must_be_absolute")
    # Configured aliases of one root must share one lock, not become extra writers.
    selected = dict(config, state_dir=str(root.resolve()))
    name = hashlib.sha256(session.encode()).hexdigest()
    reader = capture_source.directory(selected, "reader") / (name + ".json")
    recording = capture_source.directory(selected, "recording") / (name + ".json")
    database = reader.with_suffix(".accounting.sqlite3")
    return Paths(reader, reader.with_suffix(".lock"), reader.with_suffix(".worker.lock"),
                 database, recording, recording.parent / ".lock",
                 database.with_name(database.name + ".initializing"))


def _identity(host, session):
    if host not in capture_source.HOSTS or not isinstance(session, str) or not ID.fullmatch(session):
        raise StoreError("invalid_background_session_identity")


def _document(value, maximum, reason):
    if not isinstance(value, dict):
        raise StoreError(reason)
    raw = encoded(dict(value))
    if len(raw) > maximum:
        raise StoreError(reason)
    return raw.decode()


def _decode(raw, maximum, reason):
    if not isinstance(raw, str) or len(raw.encode()) > maximum:
        raise StoreError(reason)
    value = decode_json(raw.encode())
    if not isinstance(value, dict):
        raise StoreError(reason)
    return value


def empty_usage():
    return dict(attempts=0, input_tokens=0, output_tokens=0, cached_input_tokens=0,
                reasoning_output_tokens=0, unknown_usage=False)


def usage_result(result):
    value = result.get("usage") if isinstance(result, dict) else None
    if not isinstance(value, dict) or not all(type(value.get(k)) is int and 0 <= value[k] <= 1_000_000
                                             for k in ("input_tokens", "output_tokens")):
        return None
    projected = {name: value[name] for name in ("input_tokens", "output_tokens")}
    for name, total in (("cached_input_tokens", "input_tokens"), ("reasoning_output_tokens", "output_tokens")):
        amount = value.get(name)
        projected[name] = amount if type(amount) is int and 0 <= amount <= projected[total] else None
    return projected


def _add_usage(usage, result):
    if not result.get("provider_attempt"):
        return
    value = usage_result(result)
    if value is None:
        usage.update(unknown_usage=True, cached_input_tokens=None, reasoning_output_tokens=None)
        return
    for name in ("input_tokens", "output_tokens"):
        usage[name] += value[name]
    for name in ("cached_input_tokens", "reasoning_output_tokens"):
        old, amount = usage.get(name), value.get(name)
        usage[name] = old + amount if type(old) is int and type(amount) is int else None


def _usage(raw):
    """Malformed optional telemetry is unknown, never a reason to stop work."""
    try:
        value = _decode(raw, MAX_CALL_BYTES, "invalid_usage")
        if (any(type(value.get(k)) is not int or value[k] < 0 for k in ("attempts", "input_tokens", "output_tokens"))
                or type(value.get("unknown_usage")) is not bool
                or any(value.get(k) is not None and (type(value[k]) is not int or value[k] < 0)
                       for k in ("cached_input_tokens", "reasoning_output_tokens"))):
            raise ValueError("invalid_usage")
        return value  # Named counter updates preserve additive telemetry fields.
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return dict(empty_usage(), unknown_usage=True, cached_input_tokens=None, reasoning_output_tokens=None)


def initialize_schema(db, host, session, identity, workspace=None):
    """Create an empty schema in the caller's uncommitted, private new database.

    Adoption uses this on a detached stage; this function neither migrates nor
    publishes anything. Explicit column lists permit additive future columns.
    """
    _identity(host, session)
    if not isinstance(identity, str) or not NONCE.fullmatch(identity):
        raise StoreError("invalid_background_store_identity")
    statements = (
        "CREATE TABLE meta (id INTEGER PRIMARY KEY CHECK(id=1), schema TEXT NOT NULL, host TEXT NOT NULL, session TEXT NOT NULL, identity TEXT NOT NULL, workspace TEXT, extra TEXT NOT NULL, latest_end TEXT, latest_user TEXT, aggregate TEXT NOT NULL, routing TEXT)",
        "CREATE TABLE control (kind TEXT PRIMARY KEY, payload_version INTEGER NOT NULL, payload TEXT NOT NULL)",
        "CREATE TABLE events (id TEXT PRIMARY KEY, kind TEXT NOT NULL, turn TEXT NOT NULL, digest TEXT NOT NULL, finality TEXT NOT NULL, usage TEXT NOT NULL, UNIQUE(kind,turn))",
        "CREATE TABLE calls (id TEXT PRIMARY KEY, event TEXT NOT NULL REFERENCES events(id), stage TEXT NOT NULL, payload_version INTEGER NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL, receipt TEXT)",
        "CREATE UNIQUE INDEX single_reservation ON calls(status) WHERE status='reserved'",
        "CREATE INDEX call_events ON calls(event)",
        "CREATE TABLE recording_jobs (key TEXT PRIMARY KEY, payload_version INTEGER NOT NULL, phase TEXT NOT NULL, payload TEXT NOT NULL)",
        "CREATE INDEX recording_phases ON recording_jobs(payload_version,phase,key)",
        "CREATE TABLE recording_turns (turn TEXT PRIMARY KEY, key TEXT NOT NULL, start_offset INTEGER NOT NULL, payload TEXT NOT NULL)",
    )
    for statement in statements:
        db.execute(statement)
    db.execute("INSERT INTO meta(id,schema,host,session,identity,workspace,extra,aggregate) VALUES(1,?,?,?,?,?,?,?)",
               (SCHEMA, host, session, identity, encoded(workspace).decode() if workspace is not None else None,
                "{}", encoded(empty_usage()).decode()))


class Snapshot(dict):
    """A loaded control snapshot: omission deletes only keys this caller loaded."""
    def __init__(self, value=(), *, loaded=False):
        super().__init__(value)
        self._loaded_fields = frozenset(self) if loaded else frozenset()


class RecordingView(Snapshot):
    def __init__(self, value=(), *, loaded=False, keys=(), has_more=False, unsupported=0):
        super().__init__(value, loaded=loaded)
        self._loaded_keys = frozenset(keys)
        self.has_more = has_more
        self.unsupported = unsupported


class SessionStore:
    """One caller-owned SQLite transaction, with explicit domain operations."""
    def __init__(self, db, host, session, *, identity=None, readonly=False):
        _identity(host, session)
        row = db.execute("SELECT schema,host,session,identity FROM meta WHERE id=1").fetchone()
        if row is None or row[:3] != (SCHEMA, host, session):
            raise StoreError("background_owner_or_format_changed")
        if not isinstance(row[3], str) or not NONCE.fullmatch(row[3]) or identity is not None and row[3] != identity:
            raise StoreError("background_store_identity_changed")
        self.db, self.owner, self.identity = db, (host, session), row[3]
        self.readonly, self.dirty = readonly, False

    @classmethod
    def from_connection(cls, db, host, session, identity=None, readonly=False):
        return cls(db, host, session, identity=identity, readonly=readonly)

    def _change(self):
        if self.readonly:
            raise StoreError("background_state_is_read_only")
        self.dirty = True

    def _control(self, kind, maximum):
        row = self.db.execute("SELECT payload_version,payload FROM control WHERE kind=?", (kind,)).fetchone()
        if row is None:
            return None
        if row[0] != PAYLOAD_VERSION:
            raise StoreError("unsupported_background_control_payload")
        return _decode(row[1], maximum, "invalid_background_control_payload")

    def _save_control(self, kind, value, maximum, *, omit=()):
        old = self._control(kind, maximum) or {}
        if isinstance(value, Snapshot):
            for key in value._loaded_fields - value.keys():
                old.pop(key, None)
        old.update(value)
        for key in omit:
            old.pop(key, None)
        payload = _document(old, maximum, "background_control_byte_limit")
        self._change()
        self.db.execute("INSERT INTO control(kind,payload_version,payload) VALUES(?,?,?) ON CONFLICT(kind) DO UPDATE SET payload=excluded.payload",
                        (kind, PAYLOAD_VERSION, payload))

    def load_reader(self, default=None):
        value = self._control("reader", MAX_READER_BYTES)
        return Snapshot(value, loaded=True) if value is not None else Snapshot(default) if default is not None else None

    def save_reader(self, data):
        self._save_control("reader", data, MAX_READER_BYTES, omit=DERIVED_READER_FIELDS)

    def bind(self, kind, turn, digest, *, publish_end=True):
        if (kind not in ("user_message", "turn_end") or not isinstance(turn, str) or not ID.fullmatch(turn)
                or not isinstance(digest, str) or not DIGEST.fullmatch(digest)):
            raise StoreError("invalid_event_identity")
        row = self.db.execute("SELECT id,digest FROM events WHERE kind=? AND turn=?", (kind, turn)).fetchone()
        if row:
            if row[1] != digest:
                raise StoreError("event_input_changed")
            return row[0], False
        identifier = hashlib.sha256(encoded([*self.owner, kind, turn])).hexdigest()
        self._change()
        self.db.execute("INSERT INTO events(id,kind,turn,digest,finality,usage) VALUES(?,?,?,?,?,?)",
                        (identifier, kind, turn, digest, "open", encoded(empty_usage()).decode()))
        if kind == "turn_end" and publish_end:
            self.db.execute("UPDATE meta SET latest_end=? WHERE id=1", (identifier,))
        elif kind == "user_message":
            self.db.execute("UPDATE meta SET latest_user=? WHERE id=1", (identifier,))
        return identifier, True

    def lookup(self, kind, turn, digest):
        row = self.db.execute("SELECT id,digest FROM events WHERE kind=? AND turn=?", (kind, turn)).fetchone()
        return row[0] if row and row[1] == digest else None

    def latest_user(self, turn):
        return self.db.execute("SELECT e.id,e.digest FROM events e JOIN meta m ON e.id=m.latest_user WHERE e.turn=?", (turn,)).fetchone()

    def latest_end(self):
        return self.db.execute("SELECT latest_end FROM meta WHERE id=1").fetchone()[0]

    def publish_end(self, event):
        if self.db.execute("SELECT kind FROM events WHERE id=?", (event,)).fetchone() != ("turn_end",):
            raise StoreError("invalid_end_event")
        if self.latest_end() != event:
            self._change()
            self.db.execute("UPDATE meta SET latest_end=? WHERE id=1", (event,))

    def allowed(self, event):
        # A consumed legacy identity is replay protection, not unknown spend.
        row = self.db.execute("SELECT finality FROM events WHERE id=?", (event,)).fetchone()
        return bool(row and row[0] == "open")

    def has_call(self, event):
        """Whether any external attempt was claimed for this event, in any state."""
        return self.db.execute("SELECT 1 FROM calls WHERE event=? LIMIT 1", (event,)).fetchone() is not None

    def usage(self, event):
        row = self.db.execute("SELECT usage FROM events WHERE id=?", (event,)).fetchone()
        return _usage(row[0]) if row else None

    def _totals(self):
        row = self.db.execute("SELECT aggregate,routing FROM meta WHERE id=1").fetchone()
        return _usage(row[0]), _usage(row[1]) if row[1] is not None else None

    def _save_totals(self, aggregate, routing):
        self._change()
        self.db.execute("UPDATE meta SET aggregate=?,routing=? WHERE id=1",
                        (encoded(aggregate).decode(), encoded(routing).decode() if routing is not None else None))

    def reserve(self, event, call_id, payload, *, stage="selector"):
        if not all(isinstance(value, str) and ID.fullmatch(value) for value in (call_id, stage)):
            raise StoreError("invalid_call_identity")
        raw = _document(payload, MAX_CALL_BYTES, "call_payload_byte_limit")
        if (not self.allowed(event) or self.db.execute("SELECT 1 FROM calls WHERE status='reserved' OR id=? LIMIT 1", (call_id,)).fetchone()):
            return False
        self._change()
        self.db.execute("INSERT INTO calls(id,event,stage,payload_version,payload,status) VALUES(?,?,?,?,?,'reserved')",
                        (call_id, event, stage, PAYLOAD_VERSION, raw))
        usage = self.usage(event)
        usage["attempts"] += 1
        self.db.execute("UPDATE events SET usage=? WHERE id=?", (encoded(usage).decode(), event))
        aggregate, routing = self._totals()
        aggregate["attempts"] += 1
        if stage == "routing":
            routing = routing or empty_usage()
            routing["attempts"] += 1
        self._save_totals(aggregate, routing)
        return True

    def settle(self, call_id, result):
        # payload_version versions opaque request details, not this format's
        # execution envelope. Retirement preserves those bytes; an unknown
        # status, unlike an unknown payload edition, cannot be transitioned.
        row = self.db.execute("SELECT event,stage,status,receipt FROM calls WHERE id=?", (call_id,)).fetchone()
        if row is None:
            return not result.get("provider_attempt")
        receipt = encoded({"provider_attempt": bool(result.get("provider_attempt")), "usage": usage_result(result)}).decode()
        if row[2] == "settled":
            previous = _decode(row[3], MAX_CALL_BYTES, "invalid_call_receipt")
            if previous.get("provider_attempt") is not bool(result.get("provider_attempt")):
                # This is an execution-fact contradiction for this exact call,
                # not a token observation. Other calls remain independently usable.
                return False
            if row[3] != receipt:
                # The job/claim identity has already settled. A changed token
                # observation is neither permission to replay nor reason to
                # discard a useful result. Retain the first receipt and mark
                # aggregate telemetry incomplete, without charging it twice.
                aggregate, routing = self._totals()
                aggregate["unknown_usage"] = True
                self._save_totals(aggregate, routing)
            return True
        if row[2] not in ("reserved", "abandoned"):
            return False
        usage = self.usage(row[0])
        aggregate, routing = self._totals()
        for target in (usage, aggregate):
            _add_usage(target, result)
        if row[1] == "routing":
            routing = routing or empty_usage()
            _add_usage(routing, result)
        self._change()
        self.db.execute("UPDATE events SET usage=? WHERE id=?", (encoded(usage).decode(), row[0]))
        self.db.execute("UPDATE calls SET status='settled',receipt=? WHERE id=?", (receipt, call_id))
        self._save_totals(aggregate, routing)
        return True

    def abandon(self):
        """The caller must own the worker lease before retiring its old claim."""
        row = self.db.execute("SELECT id,event,stage FROM calls WHERE status='reserved'").fetchone()
        if row is None:
            return False
        usage = self.usage(row[1])
        aggregate, routing = self._totals()
        for target in (usage, aggregate):
            _add_usage(target, {"provider_attempt": True, "usage": None})
        if row[2] == "routing":
            routing = routing or empty_usage()
            _add_usage(routing, {"provider_attempt": True, "usage": None})
        self._change()
        self.db.execute("UPDATE events SET usage=? WHERE id=?", (encoded(usage).decode(), row[1]))
        self.db.execute("UPDATE calls SET status='abandoned' WHERE id=?", (row[0],))
        self._save_totals(aggregate, routing)
        return True

    def mirror(self, data):
        aggregate, routing = self._totals()
        data.update({key: aggregate.get(key) for key in FIELDS})
        if routing is not None:
            data["routing_usage"] = routing
        else:
            data.pop("routing_usage", None)
        row = self.db.execute("SELECT id,payload_version,payload FROM calls WHERE status='reserved'").fetchone()
        data["reservation"] = _decode(row[2], MAX_CALL_BYTES, "invalid_call_payload") if row and row[1] == PAYLOAD_VERSION else None
        data["reservation_call_id"] = row[0] if row else None

    def load_recording(self, default=None, *, key=None, include_unsettled=False):
        metadata = self._control("recording", MAX_CONTROL_BYTES)
        if metadata is None and default is None:
            return None
        metadata = dict(metadata if metadata is not None else default)
        phases = sorted(KNOWN_PHASES if include_unsettled or key is not None else ACTIVE_PHASES)
        parameters = [PAYLOAD_VERSION, *phases]
        query = "SELECT key,phase,payload FROM recording_jobs WHERE payload_version=? AND phase IN (" + ",".join("?" for _ in phases) + ")"
        if key is not None:
            query += " AND key=?"
            parameters.append(key)
        query += " ORDER BY key LIMIT ?"
        parameters.append(MAX_JOBS + 1)
        rows = self.db.execute(query, parameters).fetchall()
        selected = rows[:MAX_JOBS]
        jobs = [self._job(row) for row in selected]
        metadata["jobs"] = jobs
        metadata.setdefault("receipts", [])
        view = RecordingView(metadata, loaded=True, keys=[row[0] for row in selected],
                             has_more=len(rows) > MAX_JOBS, unsupported=self.recording_counts()["unsupported"])
        return view

    @staticmethod
    def _job(row):
        value = _decode(row[2], MAX_JOB_BYTES, "invalid_recording_job_payload")
        if value.get("key") != row[0] or value.get("phase") != row[1]:
            raise StoreError("recording_job_identity_changed")
        return Snapshot(value, loaded=True)

    def save_recording(self, view):
        if not isinstance(view, RecordingView):
            raise StoreError("recording_snapshot_required")
        jobs = view.get("jobs")
        receipts = view.get("receipts", [])
        if (not isinstance(jobs, list) or len(jobs) > MAX_JOBS or not isinstance(receipts, list)
                or len(receipts) > MAX_RECEIPTS):
            raise StoreError("recording_projection_limit")
        for receipt in receipts:
            _document(receipt, MAX_RECEIPT_BYTES, "recording_receipt_byte_limit")
        keys = set()
        for job in jobs:
            key = job.get("key") if isinstance(job, dict) else None
            if not isinstance(key, str) or key in keys:
                raise StoreError("duplicate_recording_job")
            if job.get("phase") not in KNOWN_PHASES:
                raise StoreError("unsupported_recording_job_phase")
            keys.add(key)
            self._put_job(job, replacing=key in view._loaded_keys)
        for key in view._loaded_keys - keys:
            self._change()
            self.db.execute("DELETE FROM recording_jobs WHERE key=? AND payload_version=?", (key, PAYLOAD_VERSION))
        metadata = Snapshot(view, loaded=True)
        metadata._loaded_fields = view._loaded_fields
        metadata.pop("jobs", None)
        self._save_control("recording", metadata, MAX_CONTROL_BYTES, omit=("jobs",))

    def _put_job(self, job, *, replacing=False, payload_version=PAYLOAD_VERSION):
        if (not isinstance(job, dict) or not isinstance(job.get("key"), str) or not ID.fullmatch(job["key"])
                or not isinstance(job.get("phase"), str) or not ID.fullmatch(job["phase"])
                or type(payload_version) is not int or payload_version < 1):
            raise StoreError("invalid_recording_job_identity")
        old = self.db.execute("SELECT payload_version,phase,payload FROM recording_jobs WHERE key=?", (job["key"],)).fetchone()
        value = dict(job)
        if old:
            if not replacing or old[0] != PAYLOAD_VERSION or old[1] not in KNOWN_PHASES:
                raise StoreError("recording_job_not_loaded")
            # Callers update fields; omitted future fields are not deleted.
            existing = _decode(old[2], MAX_JOB_BYTES, "invalid_recording_job_payload")
            if isinstance(job, Snapshot):
                for field in job._loaded_fields - job.keys():
                    existing.pop(field, None)
            existing.update(value)
            value = existing
        raw = _document(value, MAX_JOB_BYTES, "recording_job_byte_limit")
        self._change()
        self.db.execute("INSERT INTO recording_jobs(key,payload_version,phase,payload) VALUES(?,?,?,?) ON CONFLICT(key) DO UPDATE SET phase=excluded.phase,payload=excluded.payload",
                        (value["key"], payload_version, value["phase"], raw))

    def put_recording_job(self, job, *, payload_version=PAYLOAD_VERSION):
        """Insert one new/imported row; never overwrite an unobserved old job."""
        self._put_job(job, payload_version=payload_version)

    def get_recording_job(self, key, *, include_unsettled=True):
        row = self.db.execute("SELECT key,phase,payload,payload_version FROM recording_jobs WHERE key=?", (key,)).fetchone()
        if row is None or row[3] != PAYLOAD_VERSION or row[1] not in (KNOWN_PHASES if include_unsettled else ACTIVE_PHASES):
            return None
        return self._job(row)

    def recording_counts(self):
        counts = dict(active=0, unsettled=0, unsupported=0)
        for version, phase, count in self.db.execute("SELECT payload_version,phase,COUNT(*) FROM recording_jobs GROUP BY payload_version,phase"):
            kind = "active" if version == PAYLOAD_VERSION and phase in ACTIVE_PHASES else "unsettled" if version == PAYLOAD_VERSION and phase == "unresolved" else "unsupported"
            counts[kind] += count
        return counts

    def recording_unsettled(self, *, limit=16, after=None):
        if type(limit) is not int or not 1 <= limit <= MAX_JOBS or after is not None and (not isinstance(after, str) or not ID.fullmatch(after)):
            raise StoreError("invalid_recording_page")
        rows = self.db.execute("SELECT key,phase,payload FROM recording_jobs WHERE payload_version=? AND phase='unresolved' AND key>? ORDER BY key LIMIT ?",
                               (PAYLOAD_VERSION, after or "", limit + 1)).fetchall()
        selected = rows[:limit]
        return {"jobs": [self._job(row) for row in selected],
                "next_cursor": selected[-1][0] if len(rows) > limit else None}

    def recording_receipts(self, *, limit=16):
        if type(limit) is not int or not 0 <= limit <= MAX_RECEIPTS:
            raise StoreError("invalid_receipt_limit")
        value = self._control("recording", MAX_CONTROL_BYTES)
        return [] if value is None or not limit else value.get("receipts", [])[-limit:]

    def recording_turn(self, turn_id):
        row = self.db.execute("SELECT key,start_offset FROM recording_turns WHERE turn=?", (turn_id,)).fetchone()
        return {"key": row[0], "start_offset": None if row[1] == -1 else row[1]} if row else None

    def remember_recording_turn(self, turn_id, key, start_offset=None):
        if (not all(isinstance(value, str) and ID.fullmatch(value) for value in (turn_id, key))
                or start_offset is not None and (type(start_offset) is not int or start_offset < 0)):
            raise StoreError("invalid_recording_turn_identity")
        row = self.recording_turn(turn_id)
        if row is not None:
            if row["key"] != key or (row["start_offset"] is not None and start_offset is not None
                                      and row["start_offset"] != start_offset):
                raise StoreError("recording_turn_identity_changed")
            if row["start_offset"] is None and start_offset is not None:
                self._change()
                self.db.execute("UPDATE recording_turns SET start_offset=? WHERE turn=?", (start_offset, turn_id))
            return False
        self._change()
        # -1 is an explicit unknown legacy coordinate, never a fabricated offset.
        self.db.execute("INSERT INTO recording_turns(turn,key,start_offset,payload) VALUES(?,?,?,?)",
                        (turn_id, key, -1 if start_offset is None else start_offset, "{}"))
        return True


def redirect_marker(host, session, identity, *, initial_stage=None):
    _identity(host, session)
    if not isinstance(identity, str) or not NONCE.fullmatch(identity):
        raise StoreError("invalid_background_store_identity")
    value = {"schema": REDIRECT_SCHEMA, "store_schema": SCHEMA, "host": host,
             "session": session, "identity": identity}
    if initial_stage is not None:
        value["initial_stage"] = dict(initial_stage)
    return value


def _read_file(path, maximum):
    fd = host_files.open_regular(path)
    try:
        host_files.check_private_fd(fd)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            value = stream.read(maximum + 1)
        if len(value) > maximum:
            raise StoreError("background_file_byte_limit")
        return value
    finally:
        os.close(fd)


def _redirect(path, host, session):
    try:
        value = decode_json(_read_file(path, MAX_MARKER_BYTES))
    except FileNotFoundError:
        return None
    except (ValueError, UnicodeError, RecursionError) as error:
        raise StoreError("background_adoption_required") from error
    if (not isinstance(value, dict) or value.get("schema") != REDIRECT_SCHEMA
            or value.get("store_schema") != SCHEMA or value.get("host") != host
            or value.get("session") != session or not isinstance(value.get("identity"), str)
            or not NONCE.fullmatch(value["identity"])):
        raise StoreError("background_adoption_required")
    return value


def verify_redirects(selected, host, session, identity):
    for path in (selected.reader, selected.recording):
        marker = _redirect(path, host, session)
        if marker is None or marker["identity"] != identity:
            raise StoreError("background_redirect_missing_or_changed")


def _file_identity(path):
    fd = host_files.open_regular(path)
    try:
        host_files.check_private_fd(fd)
        value = os.fstat(fd)
        return value.st_dev, value.st_ino
    finally:
        os.close(fd)


def _check_sidecars(path):
    for suffix in ("-journal", "-wal", "-shm"):
        other = Path(str(path) + suffix)
        if os.path.lexists(other):
            _file_identity(other)
            if suffix != "-journal":
                raise StoreError("unsupported_background_journal_mode")


def _connect(path, *, readonly):
    identity = _file_identity(path)
    _check_sidecars(path)
    fd = host_files.open_regular(path)
    try:
        header = os.read(fd, 100)
    finally:
        os.close(fd)
    if len(header) < 100 or header[:16] != b"SQLite format 3\0":
        raise StoreError("invalid_background_database_header")
    # A closed WAL-mode database can have no sidecars yet; even a mode=ro open
    # may create them. This format uses rollback journals exclusively.
    if header[18:20] != b"\x01\x01":
        raise StoreError("unsupported_background_journal_mode")
    db = sqlite3.connect(Path(path).absolute().as_uri() + ("?mode=ro" if readonly else "?mode=rw"), uri=True, timeout=0)
    try:
        if _file_identity(path) != identity:
            raise StoreError("background_path_changed")
        # Python 3.9 remains an ordinary installed interpreter. SQL length
        # limits are additional defence where available; every domain codec
        # below independently checks its byte envelope on all interpreters.
        if hasattr(db, "setlimit"):
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_CONTROL_BYTES + MAX_JOB_BYTES)
        if readonly:
            db.execute("PRAGMA query_only=ON")
        else:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA foreign_keys=ON")
        return db, identity
    except BaseException:
        db.close()
        raise


def verify_database(path, host, session, identity=None):
    """Read only. Never use immutable=1, which can expose a hot journal's writes."""
    db, _ = _connect(path, readonly=True)
    try:
        store = SessionStore.from_connection(db, host, session, identity, readonly=True)
        return store.identity
    except sqlite3.OperationalError as error:
        if os.path.lexists(str(path) + "-journal"):
            raise StoreError("background_recovery_required") from error
        raise
    finally:
        db.close()


def _recovery_copy(source, target, remaining):
    """Copy one exact private preimage, bounded before allocating its payload."""
    source_fd = host_files.open_regular(source)
    try:
        host_files.check_private_fd(source_fd)
        before = os.fstat(source_fd)
        if before.st_size > remaining:
            raise StoreError("background_recovery_byte_limit")
        destination_fd = host_files.open_regular(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        hasher = hashlib.sha256()
        copied = 0
        with os.fdopen(destination_fd, "wb") as destination:
            while True:
                block = os.read(source_fd, min(64 * 1024, before.st_size - copied + 1))
                if not block:
                    break
                copied += len(block)
                if copied > before.st_size:
                    raise StoreError("background_recovery_preimage_changed")
                hasher.update(block)
                destination.write(block)
        after = os.fstat(source_fd)
        if (copied != before.st_size or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)):
            raise StoreError("background_recovery_preimage_changed")
        return {"identity": (before.st_dev, before.st_ino), "size": copied, "sha256": hasher.hexdigest()}
    finally:
        os.close(source_fd)


def _qualify_recovery(path, host, session, identity):
    """Prove the recovered owner on a bounded copy, never on foreign originals.

    Redirect files alone cannot authenticate a database swapped underneath them.
    Read-only SQLite cannot inspect a hot rollback journal without recovery, and
    immutable mode can expose uncommitted metadata. Recover an exact private copy,
    validate it, then recheck both original preimages under the session lease.
    """
    journal = Path(str(path) + "-journal")
    scratch = path.parent / (".background-recovery-" + secrets.token_hex(16))
    host_files.ensure_private_directory(scratch, parents=False, exist_ok=False)
    copied = scratch / "state.sqlite3"
    copied_journal = Path(str(copied) + "-journal")
    db = None
    try:
        originals = {path: _recovery_copy(path, copied, MAX_RECOVERY_BYTES)}
        originals[journal] = _recovery_copy(journal, copied_journal, MAX_RECOVERY_BYTES - originals[path]["size"])
        # This format never ATTACHes databases. SQLite super-journals carry an
        # external pathname; do not let qualification of a foreign journal touch
        # that file. See sqlite.org/lockingv3.html#the_rollback_journal.
        fd = host_files.open_regular(copied_journal)
        try:
            length = os.fstat(fd).st_size
            tail = os.pread(fd, 8, length - 8) if length >= 16 and hasattr(os, "pread") else None
            if length >= 16 and tail is None:
                os.lseek(fd, length - 8, os.SEEK_SET)
                tail = os.read(fd, 8)
            if tail == bytes.fromhex("d9d505f920a163d7"):
                raise StoreError("unsupported_background_super_journal")
        finally:
            os.close(fd)
        db, _ = _connect(copied, readonly=False)
        db.execute("BEGIN IMMEDIATE")
        SessionStore(db, host, session, identity=identity, readonly=True)
        db.rollback()
        db.close()
        db = None
        for source, expected in originals.items():
            if (_file_identity(source) != expected["identity"] or source.stat().st_size != expected["size"]
                    or _sha256(source) != expected["sha256"]):
                raise StoreError("background_recovery_preimage_changed")
    finally:
        if db is not None:
            db.close()
        # Only these two paths were created in this exclusive private directory.
        # An unexpected residue is preserved rather than recursively removed.
        for item in (copied_journal, copied):
            if os.path.lexists(item):
                fd = host_files.open_regular(item)
                os.close(fd)
                item.unlink()
        scratch.rmdir()


def _checkpoint(_name):
    """Deterministic test injection at durable initialization boundaries."""


def _sha256(path):
    digest = hashlib.sha256()
    fd = host_files.open_regular(path)
    try:
        host_files.check_private_fd(fd)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            for block in iter(lambda: stream.read(64 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()
    finally:
        os.close(fd)


def _publish_redirect(path, marker):
    raw = encoded(marker)
    if os.path.lexists(path):
        if _read_file(path, MAX_MARKER_BYTES) != raw:
            raise StoreError("background_redirect_conflict")
        # A previous rename may have succeeded just before its directory barrier
        # failed. Matching bytes are not proof that the fence is durable yet.
        if host_files.WINDOWS:
            host_files.atomic_write(path, raw)
        else:
            host_files.sync_file(path)
            host_files.sync_directory(path.parent)
        return
    stage = path.with_name(path.name + ".redirect-" + marker["identity"])
    if os.path.lexists(stage):
        if _read_file(stage, MAX_MARKER_BYTES) != raw:
            raise StoreError("background_redirect_stage_conflict")
    else:
        fd = host_files.open_regular(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    # Also flush an existing exact stage left by an interrupted earlier attempt.
    host_files.sync_file(stage)
    host_files.rename_no_replace(stage, path)


def _empty_initial_stage(selected, host, session, *, identity=None, sha256=None):
    """Recognize only this fresh initializer's closed, empty private stage.

    This is not a legacy import or an 'empty-looking database' fallback. A stage
    without the explicit fresh provenance, with any domain row, or with another
    owner remains untouched. It can never contain accepted work.
    """
    before = _file_identity(selected.initializing)
    if selected.initializing.stat().st_size > MAX_INITIAL_BYTES:
        raise StoreError("background_initialization_incomplete")
    if any(os.path.lexists(str(selected.initializing) + suffix) for suffix in ("-journal", "-wal", "-shm")):
        raise StoreError("background_initialization_incomplete")
    db, _ = _connect(selected.initializing, readonly=True)
    try:
        store = SessionStore(db, host, session, identity=identity, readonly=True)
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables != {"meta", "control", "events", "calls", "recording_jobs", "recording_turns"}:
            raise StoreError("background_initialization_incomplete")
        metadata = db.execute("SELECT workspace,extra,latest_end,latest_user,aggregate,routing FROM meta WHERE id=1").fetchone()
        if (metadata[0] is not None or _decode(metadata[1], MAX_CALL_BYTES, "invalid_initialization_provenance") != {"fresh_initialization": 1}
                or metadata[2:4] != (None, None) or _usage(metadata[4]) != empty_usage() or metadata[5] is not None
                or any(db.execute("SELECT 1 FROM " + name + " LIMIT 1").fetchone()
                       for name in ("control", "events", "calls", "recording_jobs", "recording_turns"))):
            raise StoreError("background_initialization_incomplete")
        stage_identity = store.identity
    finally:
        db.close()
    actual_hash = _sha256(selected.initializing)
    if (_file_identity(selected.initializing) != before or sha256 is not None and actual_hash != sha256):
        raise StoreError("background_initialization_changed")
    return stage_identity, actual_hash, before


def _initialize(selected, host, session):
    """Called with reader, worker and old recording locks held; never adopts."""
    markers = [_redirect(path, host, session) for path in (selected.reader, selected.recording)]
    existing = [marker for marker in markers if marker is not None]
    for suffix in ("", "-journal", "-wal", "-shm"):
        if os.path.lexists(str(selected.database) + suffix):
            raise StoreError("background_creation_conflict")
    if existing:
        marker = existing[0]
        if any(value != marker for value in existing):
            raise StoreError("background_redirect_conflict")
        stage = marker.get("initial_stage")
        if (not isinstance(stage, dict) or stage.get("name") != selected.initializing.name
                or not isinstance(stage.get("sha256"), str) or not DIGEST.fullmatch(stage["sha256"])
                or not os.path.lexists(selected.initializing)):
            raise StoreError("background_initialization_incomplete")
        _, _, stage_identity = _empty_initial_stage(selected, host, session, identity=marker["identity"], sha256=stage["sha256"])
    else:
        if any(os.path.lexists(str(selected.initializing) + suffix) for suffix in ("-journal", "-wal", "-shm")):
            raise StoreError("background_initialization_incomplete")
        if not os.path.lexists(selected.initializing):
            identity = secrets.token_hex(16)
            fd = host_files.open_regular(selected.initializing, os.O_RDWR | os.O_CREAT | os.O_EXCL)
            os.close(fd)
            db = sqlite3.connect(selected.initializing.as_uri() + "?mode=rw", uri=True, timeout=0)
            try:
                db.execute("PRAGMA synchronous=FULL")
                db.execute("BEGIN IMMEDIATE")
                initialize_schema(db, host, session, identity)
                db.execute("UPDATE meta SET extra=? WHERE id=1", ('{"fresh_initialization":1}',))
                db.commit()
            finally:
                db.close()
            host_files.sync_file(selected.initializing)
        identity, stage_hash, stage_identity = _empty_initial_stage(selected, host, session)
        marker = redirect_marker(host, session, identity, initial_stage={"name": selected.initializing.name,
                                                                        "sha256": stage_hash})
    # The stage name must survive before either old-writer fence refers to it.
    # Retry the barrier even when recognizing a stage left after a failed fsync.
    if host_files.WINDOWS:
        host_files.atomic_write(selected.initializing, _read_file(selected.initializing, MAX_INITIAL_BYTES))
    else:
        host_files.sync_file(selected.initializing)
        host_files.sync_directory(selected.initializing.parent)
    _, _, stage_identity = _empty_initial_stage(selected, host, session,
        identity=marker["identity"], sha256=marker["initial_stage"]["sha256"])
    _checkpoint("initial_database_durable")
    _publish_redirect(selected.reader, marker)
    _checkpoint("reader_redirect_durable")
    _publish_redirect(selected.recording, marker)
    _checkpoint("recording_redirect_durable")
    _empty_initial_stage(selected, host, session, identity=marker["identity"], sha256=marker["initial_stage"]["sha256"])
    if _file_identity(selected.initializing) != stage_identity:
        raise StoreError("background_initialization_changed")
    host_files.rename_no_replace(selected.initializing, selected.database)
    _checkpoint("initial_database_published")
    verify_database(selected.database, host, session, marker["identity"])


@contextmanager
def _initialization_locks(selected):
    # A worker takes its lease before the reader lock. Never wait on that lease
    # while holding reader: nonblocking acquisition closes the inversion safely.
    worker = host_files.open_regular(selected.worker, os.O_RDWR | os.O_CREAT)
    recording = None
    try:
        host_files.lock_file(worker, blocking=False)
        host_files.ensure_state_directory(selected.recording.parent)
        recording = host_files.open_regular(selected.recording_lock, os.O_RDWR | os.O_CREAT)
        host_files.lock_file(recording, blocking=False)
        yield
    finally:
        if recording is not None:
            os.close(recording)
        os.close(worker)


@contextmanager
def transaction(config, session, *, create=False, lock_timeout=0, admit=None):
    selected = paths(config, session)
    host = capture_source.source_host(config)
    if create:
        host_files.ensure_state_directory(selected.reader.parent)
    lock = host_files.open_regular(selected.lock, os.O_RDWR | (os.O_CREAT if create else 0))
    db = None
    try:
        host_files.lock_file_bounded(lock, timeout=lock_timeout)
        # The native lifecycle fence shares this lock. Checking it outside the
        # lock would let a stale hook initialize or mutate after a policy rebind.
        if admit is not None and admit() is False:
            raise StoreError("background_session_admission_changed")
        if not os.path.lexists(selected.database):
            if not create:
                raise FileNotFoundError(selected.database)
            with _initialization_locks(selected):
                _initialize(selected, host, session)
        marker = _redirect(selected.reader, host, session)
        if marker is None:
            raise StoreError("background_adoption_required")
        verify_redirects(selected, host, session, marker["identity"])
        try:
            verify_database(selected.database, host, session, marker["identity"])
        except StoreError as error:
            if str(error) != "background_recovery_required":
                raise
            _qualify_recovery(selected.database, host, session, marker["identity"])
            verify_redirects(selected, host, session, marker["identity"])
        db, identity = _connect(selected.database, readonly=False)
        db.execute("BEGIN IMMEDIATE")
        store = SessionStore(db, host, session, identity=marker["identity"])
        before_changes = db.total_changes
        extra = _decode(db.execute("SELECT extra FROM meta WHERE id=1").fetchone()[0],
                        MAX_CONTROL_BYTES, "invalid_background_metadata")
        if extra.get("fresh_initialization") == 1:
            # The final no-replace rename may have crossed before its namespace
            # barrier failed. First admission repeats durability and clears this
            # one-time proof transactionally, even if the caller changes nothing.
            if host_files.WINDOWS:
                # Windows has no standalone directory flush. Close the unchanged
                # transaction, then republish these bounded initial bytes using
                # the host's write-through primitive before reopening SQLite.
                db.rollback()
                db.close()
                db = None
                host_files.atomic_write(selected.database, _read_file(selected.database, MAX_INITIAL_BYTES))
                db, identity = _connect(selected.database, readonly=False)
                db.execute("BEGIN IMMEDIATE")
                store = SessionStore(db, host, session, identity=marker["identity"])
                before_changes = db.total_changes
            else:
                host_files.sync_file(selected.database)
                host_files.sync_directory(selected.database.parent)
            extra.pop("fresh_initialization")
            db.execute("UPDATE meta SET extra=? WHERE id=1", (encoded(extra).decode(),))
        yield store
        if _file_identity(selected.database) != identity:
            raise StoreError("background_path_changed")
        verify_redirects(selected, host, session, store.identity)
        if store.dirty or db.total_changes != before_changes:
            db.commit()
        else:
            db.rollback()
    except BaseException:
        if db is not None:
            db.rollback()
        raise
    finally:
        if db is not None:
            db.close()
        os.close(lock)


@contextmanager
def inspect_session(config, session):
    """A committed read snapshot, without locks/files/repairs being created.

    This deliberately does not wait for the external writer lock: cancellation
    may inspect committed turn membership before publishing its independent fence.
    A hot journal is reported as recovery-required, not opened immutable or fixed.
    """
    selected = paths(config, session)
    host = capture_source.source_host(config)
    marker = _redirect(selected.reader, host, session)
    if marker is None:
        if not os.path.lexists(selected.database) and not os.path.lexists(selected.recording):
            raise FileNotFoundError(selected.database)
        raise StoreError("background_adoption_required")
    verify_redirects(selected, host, session, marker["identity"])
    db, identity = _connect(selected.database, readonly=True)
    try:
        db.execute("BEGIN")
        try:
            store = SessionStore(db, host, session, identity=marker["identity"], readonly=True)
        except sqlite3.OperationalError as error:
            if os.path.lexists(str(selected.database) + "-journal"):
                raise StoreError("background_recovery_required") from error
            raise
        yield store
        if _file_identity(selected.database) != identity:
            raise StoreError("background_path_changed")
    finally:
        db.close()


def read_reader(config, session, *, lock_timeout=0, locked=False):
    selected = paths(config, session)
    lock = None
    try:
        if not locked:
            lock = host_files.open_regular(selected.lock)
            host_files.lock_file_bounded(lock, timeout=lock_timeout, exclusive=False)
        with inspect_session(config, session) as store:
            value = store.load_reader()
            if value is not None:
                store.mirror(value)
            return value
    finally:
        if lock is not None:
            os.close(lock)


def _inventory_reader(value):
    # Preserve absence: missing liveness fields must not become an apparent
    # known-idle worker through dict.get(...)->None.
    return None if value is None else {key: value[key] for key in
        ("schema", "worker_pid", "worker_identity", "generation", "epoch", "context_generation", "ended")
        if key in value}


def inventory(config, *, limit=256):
    """Bounded, metadata-only enumeration of both historical state lanes.

    A ``legacy`` row recognizes a format, not its validity for execution or
    migration. ``legacy_admissible`` additionally certifies the minimal liveness
    and recording envelopes and required packet-ledger pairing. Unknown siblings dominate known
    evidence. No locks, sidecars, repair records or directories are created.
    """
    if type(limit) is not int or not 1 <= limit <= 1024:
        raise StoreError("invalid_background_inventory_limit")
    host = capture_source.source_host(config)
    selected = paths(config, "inventory")
    directories = {"reader": selected.reader.parent, "recording": selected.recording.parent}
    legacy = ({"reader": {"mneme.codex-reader.state.v2", "mneme.codex-reader.state.v3"},
               "recording": {"mneme.codex-recording.state.v1"}} if host == "codex" else
              {"reader": {"mneme.claude-reader.state.v1", "mneme.claude-reader.state.v2"},
               "recording": {"mneme.claude-recording.state.v2"}})
    paired_reader = "mneme.codex-reader.state.v3" if host == "codex" else "mneme.claude-reader.state.v2"
    candidates, irregular = {}, []
    complete, scanned = True, 0
    maximum_entries, remaining_bytes = max(256, limit * 8), 16 * 1024 * 1024
    suffix = r"(\.json|\.accounting\.sqlite3(?:\.initializing(?:-journal|-wal|-shm)?|-journal|-wal|-shm)?)"
    for lane, directory in directories.items():
        try:
            fd = host_files.open_directory(directory)
        except FileNotFoundError:
            continue
        os.close(fd)
        with os.scandir(directory) as entries:
            for entry in entries:
                scanned += 1
                if scanned > maximum_entries:
                    complete = False
                    break
                if not re.search(suffix + r"$", entry.name):
                    continue
                match = re.fullmatch(r"([0-9a-f]{64})" + suffix, entry.name)
                if match:
                    candidates.setdefault(match[1], set()).add((lane, match[2]))
                else:
                    irregular.append(directory / entry.name)
        if not complete:
            break
    if len(candidates) + len(irregular) > limit:
        complete = False
    rows = [{"path": str(path), "host": host, "session": None, "state": "unknown", "reader": None,
             "reader_present": False, "reader_admissible": False, "legacy_admissible": False,
             "reason": "background_noncanonical_state_path"}
            for path in sorted(irregular)[:limit]]

    def charge(path):
        nonlocal remaining_bytes, complete
        fd = host_files.open_regular(path)
        try:
            host_files.check_private_fd(fd)
            size = os.fstat(fd).st_size
        finally:
            os.close(fd)
        if size > remaining_bytes:
            complete = False
            raise StoreError("background_inventory_byte_limit")
        remaining_bytes -= size

    for stem in sorted(candidates)[:max(0, limit - len(rows))]:
        reader = directories["reader"] / (stem + ".json")
        recording = directories["recording"] / (stem + ".json")
        database = reader.with_suffix(".accounting.sqlite3")
        row = {"path": str(database), "host": host, "session": None, "state": "unknown", "reader": None,
               "reader_present": os.path.lexists(reader), "reader_admissible": False, "legacy_admissible": False}
        try:
            # SQLite state belongs to the reader lane only. Do not erase an
            # unrecognized recording-lane database from the inventory by dedup.
            if any(lane == "recording" and ending != ".json" for lane, ending in candidates[stem]):
                raise StoreError("background_unexpected_lane_artifact")
            values, kinds = {}, {}
            for lane, path in (("reader", reader), ("recording", recording)):
                if not os.path.lexists(path):
                    continue
                charge(path)
                value = decode_json(_read_file(path, MAX_CONTROL_BYTES))
                if not isinstance(value, dict):
                    raise StoreError("background_unrecognized_state")
                values[lane] = value
                if value.get("schema") in legacy[lane]:
                    kinds[lane] = "legacy"
                elif value.get("schema") == REDIRECT_SCHEMA and value.get("store_schema") == SCHEMA:
                    kinds[lane] = "current"
                else:
                    raise StoreError("background_unrecognized_state")
            if not values:
                raise StoreError("background_state_incomplete")
            if set(kinds.values()) == {"legacy"}:
                control = values.get("reader")
                row.update(state="legacy", reason="background_adoption_required", reader=_inventory_reader(control))
                valid_pair = False
                if os.path.lexists(database):
                    charge(database)
                    db, original = _connect(database, readonly=True)
                    try:
                        meta = db.execute("SELECT schema,host,session FROM meta WHERE id=1").fetchone()
                        if (meta is None or meta[:2] != ("mneme.packet-accounting.v1", host)
                                or not isinstance(meta[2], str) or not ID.fullmatch(meta[2])
                                or hashlib.sha256(meta[2].encode()).hexdigest() != stem):
                            raise StoreError("background_legacy_owner_or_format_changed")
                        if _file_identity(database) != original:
                            raise StoreError("background_path_changed")
                        row["session"], valid_pair = meta[2], True
                    finally:
                        db.close()
                elif any(ending != ".json" for _, ending in candidates[stem]):
                    raise StoreError("background_state_incomplete")
                recorded_session = values.get("recording", {}).get("session_id")
                if recorded_session is not None:
                    if (not isinstance(recorded_session, str) or not ID.fullmatch(recorded_session)
                            or hashlib.sha256(recorded_session.encode()).hexdigest() != stem
                            or row["session"] is not None and row["session"] != recorded_session):
                        raise StoreError("background_legacy_owner_or_format_changed")
                    row["session"] = recorded_session
                row["reader_admissible"] = (control is None or
                    "worker_pid" in control and "worker_identity" in control
                    and (control["schema"] != paired_reader or valid_pair))
                recorded = values.get("recording")
                recording_valid = (recorded is None or
                    recorded_session is not None
                    and type(recorded.get("watermark")) is int and recorded["watermark"] >= -1
                    and type(recorded.get("fresh")) is bool and type(recorded.get("ended")) is bool
                    and isinstance(recorded.get("jobs"), list) and len(recorded["jobs"]) <= MAX_JOBS
                    and isinstance(recorded.get("receipts"), list) and len(recorded["receipts"]) <= MAX_RECEIPTS
                    and all(isinstance(job, dict) and isinstance(job.get("key"), str)
                            and DIGEST.fullmatch(job["key"]) and len(encoded(job)) <= MAX_JOB_BYTES
                            and job.get("source_host", "codex") == host for job in recorded["jobs"]))
                row["legacy_admissible"] = bool(row["reader_admissible"] and recording_valid)
            elif set(kinds.values()) == {"current"}:
                marker = values.get("reader")
                if marker is None or "recording" not in values:
                    raise StoreError("background_redirect_missing_or_changed")
                session = marker.get("session")
                if (not isinstance(session, str) or not ID.fullmatch(session)
                        or hashlib.sha256(session.encode()).hexdigest() != stem or marker.get("host") != host):
                    raise StoreError("background_marker_identity_changed")
                row["session"] = session
                charge(database)
                with inspect_session(config, session) as store:
                    control = store.load_reader()
                    row.update(state="current", reader=_inventory_reader(control), identity=store.identity,
                               reader_present=control is not None, reader_admissible=True,
                               recording=store.recording_counts())
            else:
                raise StoreError("background_mixed_state_formats")
        except FileNotFoundError:
            row.update(state="initializing" if os.path.lexists(str(database) + ".initializing") else "unknown",
                       reader_admissible=False, reason="background_state_incomplete")
        except StoreError as error:
            reason = str(error)
            row.update(state="recovery_required" if reason == "background_recovery_required" else "unknown",
                       reader_admissible=False, reason=reason)
        except (OSError, ValueError, TypeError, UnicodeError, RecursionError, sqlite3.Error):
            row.update(state="unknown", reader_admissible=False, reason="background_state_unreadable")
        rows.append(row)
    return {"sessions": rows, "complete": complete}
