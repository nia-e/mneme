"""Explicit adoption of retained background state; ordinary opens never migrate it.

The selected SQLite pathname stays fixed. A complete private stage is prepared,
then both historical JSON writers are fenced, and only then is the stage
published. Interrupted operations keep their preimages and require this explicit
recovery route. The locks coordinate Mneme writers; filesystem helpers are not a
universal compare-and-swap against arbitrary same-user programs.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import time

import capture_source
import host_files
import host_process
from rollout_primitives import decode_json

PLAN_SCHEMA = "mneme.background-adoption-plan.v1"
OP_SCHEMA = "mneme.background-adoption-operation.v1"
STORE_SCHEMA = "mneme.background-session.v1"
LEGACY_DB_SCHEMA = "mneme.packet-accounting.v1"
DEFAULT_MAX_BYTES = 64 * 1024 * 1024
READER_BYTES = 18_000
RECORDING_BYTES = 3 * 1024 * 1024
ID = re.compile(r"^[A-Za-z0-9_:.-]{1,160}$")
HEX = re.compile(r"^[0-9a-f]{64}$")
KINDS = ("reader", "recording", "database")
SIDECARS = ("-journal", "-wal", "-shm")
LEGACY_COLUMNS = {
    "meta": ("id", "schema", "host", "session", "legacy_hash", "legacy_raw", "aggregate", "routing", "latest_end", "latest_user"),
    "packets": ("id", "kind", "turn", "digest", "usage"),
    "calls": ("id", "packet", "stage", "payload", "status", "receipt"),
}


class AdoptionError(ValueError):
    """A bounded, non-secret operational reason; no parser/source text is echoed."""


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _absolute(value):
    path = Path(value)
    if (not path.is_absolute() or ".." in path.parts or "\x00" in str(path)
            or len(str(path).encode()) > 32768):
        raise AdoptionError("invalid_absolute_path")
    return path


def configuration(state_dir, source_host="codex", workspace=None):
    result = {"state_dir": _absolute(state_dir), "source_host": source_host}
    if source_host == "claude_code":
        result["schema"] = "mneme.claude-hooks.config.v1"
    elif source_host != "codex":
        raise AdoptionError("unsupported_source_host")
    if workspace is not None:
        result["project_root"] = _absolute(workspace)
    return result


def paths(config, session):
    if not isinstance(session, str) or not ID.fullmatch(session):
        raise AdoptionError("invalid_session")
    root = _absolute(config["state_dir"])
    host = capture_source.source_host(config)
    prefix = root if host == "codex" else root / "capture" / host
    name = sha(session.encode())
    reader = prefix / "reader" / (name + ".json")
    return {"reader": reader, "recording": prefix / "recording" / (name + ".json"),
            "database": reader.with_suffix(".accounting.sqlite3"),
            "main": root / (name + ".json") if host == "codex" else None,
            "reader_lock": reader.with_suffix(".lock"),
            "worker_lock": reader.with_suffix(".worker.lock"),
            "recording_lock": prefix / "recording" / ".lock"}


def _read(path, maximum):
    if path is None:
        return None
    try:
        fd = host_files.open_regular(path)
    except FileNotFoundError:
        return None
    try:
        before = os.fstat(fd)
        if before.st_size > maximum:
            raise AdoptionError("source_byte_limit")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(maximum + 1)
        after = os.fstat(fd)
        if len(raw) > maximum or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise AdoptionError("source_changed_during_read")
        current = path.lstat()
        if (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino):
            raise AdoptionError("source_path_changed")
        return raw
    finally:
        os.close(fd)


def _decode(raw, reason):
    if not isinstance(raw, (str, bytes)):
        raise AdoptionError(reason)
    try:
        return decode_json(raw.encode() if isinstance(raw, str) else raw)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise AdoptionError(reason) from None


def _descriptor(path, raw):
    return {"path": str(path) if path is not None else None, "present": raw is not None,
            "bytes": len(raw) if raw is not None else 0,
            "sha256": sha(raw) if raw is not None else None}


def _directory_identities(files):
    result = {}
    for path in files.values():
        if path is None:
            continue
        for parent in reversed(path.parent.parents):
            if parent == Path(parent.anchor):
                continue
            if parent.exists():
                fd = host_files.open_directory(parent)
                try:
                    info = os.fstat(fd)
                    result[str(parent)] = [info.st_dev, info.st_ino]
                finally:
                    os.close(fd)
        if path.parent.exists():
            fd = host_files.open_directory(path.parent)
            try:
                info = os.fstat(fd)
                result[str(path.parent)] = [info.st_dev, info.st_ino]
            finally:
                os.close(fd)
    return result


def _check_directories(expected):
    for text, identity in expected.items():
        fd = host_files.open_directory(text)
        try:
            info = os.fstat(fd)
            if [info.st_dev, info.st_ino] != identity:
                raise AdoptionError("source_directory_changed")
        finally:
            os.close(fd)


def _no_sidecars(path):
    if any(os.path.lexists(str(path) + suffix) for suffix in SIDECARS):
        raise AdoptionError("sqlite_sidecar_requires_quiescent_recovery")


def _legacy_database(path, raw, host, session, maximum):
    if raw is None:
        return None
    _no_sidecars(path)
    if len(raw) < 100 or raw[:16] != b"SQLite format 3\x00" or raw[18:20] != b"\x01\x01":
        raise AdoptionError("unsupported_accounting_journal_mode")
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)
    db.row_factory = sqlite3.Row
    deadline = time.monotonic() + 10
    db.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
    try:
        names = db.execute("SELECT type,name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
        tables = {r["name"] for r in names if r["type"] == "table"}
        if tables != set(LEGACY_COLUMNS) or any(r["type"] in ("trigger", "view") for r in names):
            # The exact supported predecessor has only these three tables.
            raise AdoptionError("unsupported_accounting_layout")
        for table, columns in LEGACY_COLUMNS.items():
            if tuple(r["name"] for r in db.execute("PRAGMA table_info(" + table + ")")) != columns:
                raise AdoptionError("unsupported_accounting_layout")
        meta = db.execute("SELECT * FROM meta WHERE id=1").fetchone()
        if meta is None or (meta["schema"], meta["host"], meta["session"]) != (LEGACY_DB_SCHEMA, host, session):
            raise AdoptionError("accounting_owner_or_schema_changed")
        if db.execute("SELECT COUNT(*) FROM meta").fetchone()[0] != 1:
            raise AdoptionError("invalid_accounting_metadata")
        result = {"meta": dict(meta), "packets": [], "calls": []}
        charged = 0
        for table in ("packets", "calls"):
            for row in db.execute("SELECT * FROM " + table + " ORDER BY id"):
                item = dict(row)
                charged += len(encoded(item))
                if charged > maximum:
                    raise AdoptionError("source_byte_limit")
                result[table].append(item)
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise AdoptionError("invalid_accounting_database")
        return result
    except sqlite3.Error:
        raise AdoptionError("accounting_database_unreadable") from None
    finally:
        db.close()
        _no_sidecars(path)
        if _read(path, maximum) != raw:
            raise AdoptionError("accounting_changed_during_read")


def _reader(raw, host):
    if raw is None:
        return None
    data = _decode(raw, "invalid_reader_state")
    schemas = (("mneme.codex-reader.state.v2", "mneme.codex-reader.state.v3") if host == "codex"
               else ("mneme.claude-reader.state.v1", "mneme.claude-reader.state.v2"))
    if not isinstance(data, dict) or data.get("schema") not in schemas:
        raise AdoptionError("unsupported_reader_format")
    if (not isinstance(data.get("generation"), str) or len(data["generation"]) != 32
            or not all(type(data.get(k)) is int and data[k] >= 0 for k in ("epoch", "context_generation"))
            or not isinstance(data.get("fence"), str) or len(data["fence"]) not in (0, 32)
            or not isinstance(data.get("prior"), str) or len(data["prior"].encode()) > 360
            or not isinstance(data.get("emitted"), list) or len(data["emitted"]) > 32
            or "worker_pid" not in data):
        raise AdoptionError("invalid_reader_state")
    # Before 06de5aa, Codex v2 stored only the PID. Do not invent a
    # witness: _quiescent must refuse a live or unverifiable PID.
    if "worker_identity" not in data and data["schema"] != "mneme.codex-reader.state.v2":
        raise AdoptionError("invalid_reader_state")
    for key in ("active", "pending", "inflight", "reservation", "ready"):
        if key not in data or data[key] is not None and not isinstance(data[key], dict):
            raise AdoptionError("invalid_reader_state")
    return data


def _recording(raw, host, session):
    if raw is None:
        return None
    data = _decode(raw, "invalid_recording_state")
    schema = "mneme.codex-recording.state.v1" if host == "codex" else "mneme.claude-recording.state.v2"
    if not isinstance(data, dict) or data.get("schema") != schema:
        raise AdoptionError("unsupported_recording_format")
    if (data.get("session_id") != session or type(data.get("watermark")) is not int or data["watermark"] < -1
            or type(data.get("fresh")) is not bool or type(data.get("ended")) is not bool
            or not isinstance(data.get("jobs"), list) or len(data["jobs"]) > 64
            or not isinstance(data.get("receipts"), list) or len(data["receipts"]) > 16):
        raise AdoptionError("invalid_recording_state")
    seen = set()
    for job in data["jobs"]:
        key = job.get("key") if isinstance(job, dict) else None
        if (not isinstance(key, str) or not HEX.fullmatch(key) or key in seen
                or len(encoded(job)) > 32 * 1024 or job.get("source_host", "codex") != host):
            raise AdoptionError("invalid_recording_job")
        seen.add(key)
    return data


def _main_workspace(raw):
    if raw is None:
        return None
    value = _decode(raw, "invalid_main_state")
    if not isinstance(value, dict) or value.get("schema") != "mneme.codex-hooks.state.v2":
        return None
    workspace = value.get("registry_workspace")
    return str(_absolute(workspace)) if workspace is not None else None


def _workspace(reader, recording, main, requested):
    values = set()
    def add(value):
        if value is not None:
            if not isinstance(value, str):
                raise AdoptionError("invalid_workspace_evidence")
            values.add(str(_absolute(value)))
    add(_main_workspace(main))
    for row in [reader, recording, *((recording or {}).get("jobs", []))]:
        if not isinstance(row, dict):
            continue
        frozen = row.get("frozen_selection")
        if isinstance(frozen, dict):
            add(frozen.get("cwd"))
        binding = row.get("workspace_binding")
        if isinstance(binding, dict):
            add(binding.get("workspace_root", binding.get("cwd", binding.get("workspace"))))
        target = row.get("store_target")
        if isinstance(target, dict):
            add(target.get("workspace_root"))
    if len(values) > 1:
        raise AdoptionError("workspace_evidence_conflict")
    actual = next(iter(values), None)
    if requested is not None and actual is not None and str(_absolute(requested)) != actual:
        raise AdoptionError("workspace_changed")
    effects = bool((recording or {}).get("jobs"))
    if actual is None and requested is not None and effects:
        raise AdoptionError("workspace_evidence_missing")
    # Missing historical evidence is not authority to bind a newly supplied path.
    return actual, ["workspace_evidence_missing"] if actual is None else []


def _snapshot(config, session, maximum=DEFAULT_MAX_BYTES):
    if type(maximum) is not int or maximum < RECORDING_BYTES or maximum > 2 * 1024 * 1024 * 1024:
        raise AdoptionError("invalid_byte_limit")
    files = paths(config, session)
    directories = _directory_identities(files)
    limits = {"reader": READER_BYTES, "recording": RECORDING_BYTES, "database": maximum, "main": RECORDING_BYTES}
    _no_sidecars(files["database"])
    raw = {kind: _read(files[kind], limits[kind]) for kind in (*KINDS, "main")}
    if sum(len(value) for value in raw.values() if value is not None) > maximum:
        raise AdoptionError("source_byte_limit")
    host = capture_source.source_host(config)
    reader = _reader(raw["reader"], host)
    recording = _recording(raw["recording"], host, session)
    database = _legacy_database(files["database"], raw["database"], host, session, maximum)
    current_reader = "mneme.codex-reader.state.v3" if host == "codex" else "mneme.claude-reader.state.v2"
    if reader is not None and reader["schema"] == current_reader and database is None:
        raise AdoptionError("current_reader_missing_accounting")
    if database is not None and reader is None:
        raise AdoptionError("accounting_without_reader_state")
    if database is not None and reader["schema"] != current_reader:
        if database["meta"]["legacy_hash"] != sha(raw["reader"]):
            raise AdoptionError("legacy_accounting_preimage_changed")
    workspace, warnings = _workspace(reader, recording, raw["main"], config.get("project_root"))
    _check_directories(directories)
    return {"paths": files, "raw": raw, "reader": reader, "recording": recording,
            "database": database, "workspace": workspace, "warnings": warnings,
            "directories": directories, "host": host, "session": session, "max_bytes": maximum}


def _code_identity():
    import background_state
    return {"adopter_sha256": sha(Path(__file__).read_bytes()),
            "store_sha256": sha(Path(background_state.__file__).read_bytes())}


def _plan(snapshot):
    if all(snapshot["raw"][key] is None for key in ("reader", "recording", "database")):
        raise AdoptionError("no_legacy_background_state")
    return {"schema": PLAN_SCHEMA, "host": snapshot["host"], "session": snapshot["session"],
            "state_dir": str(snapshot["paths"]["reader"].parent.parent if snapshot["host"] == "codex"
                             else snapshot["paths"]["reader"].parents[3]),
            "workspace": snapshot["workspace"], "warnings": snapshot["warnings"],
            "main_workspace": _main_workspace(snapshot["raw"]["main"]),
            "max_bytes": snapshot["max_bytes"], "directories": snapshot["directories"],
            "preimages": {key: _descriptor(snapshot["paths"][key], snapshot["raw"][key]) for key in KINDS},
            "runtime": _code_identity(), "target_schema": STORE_SCHEMA}


def plan(config, session, *, max_bytes=DEFAULT_MAX_BYTES):
    """Read a bounded legacy snapshot, without locks, mkdir, SQLite writes or owners."""
    return _plan(_snapshot(config, session, max_bytes))


def inspect(config, session, *, max_bytes=DEFAULT_MAX_BYTES):
    """Metadata only. Absence and refusal are not successful empty-store migration."""
    try:
        files = paths(config, session)
        raw = _read(files["reader"], READER_BYTES)
        value = _decode(raw, "invalid_reader_state") if raw is not None else None
        if isinstance(value, dict) and value.get("schema") == "mneme.background-state.redirect.v1":
            import background_state as state
            with state.inspect_session(config, session) as tx:
                return {"schema": "mneme.background-adoption-inspect.v1", "status": "current",
                        "host": capture_source.source_host(config), "session": session,
                        "store_identity": tx.identity, "store_schema": STORE_SCHEMA,
                        "recording": tx.recording_counts()}
        value = plan(config, session, max_bytes=max_bytes)
        return {"schema": "mneme.background-adoption-inspect.v1", "status": "legacy_supported", "plan": value}
    except (AdoptionError, OSError, sqlite3.Error, ValueError) as error:
        reason = str(error) if isinstance(error, AdoptionError) else "state_unreadable"
        return {"schema": "mneme.background-adoption-inspect.v1", "status": "refused", "reason": reason}


def _verify_plan(value):
    if (not isinstance(value, dict) or value.get("schema") != PLAN_SCHEMA
            or value.get("target_schema") != STORE_SCHEMA or value.get("runtime") != _code_identity()):
        raise AdoptionError("plan_or_runtime_changed")
    config = configuration(value["state_dir"], value["host"], value.get("workspace"))
    actual = _plan(_snapshot(config, value["session"], value["max_bytes"]))
    _check_directories(value["directories"])
    if {k: v for k, v in actual.items() if k != "directories"} != {k: v for k, v in value.items() if k != "directories"}:
        raise AdoptionError("planned_preimage_changed")
    return config


def _mkdir(path):
    missing = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    host_files.ensure_state_directory(path)
    for created in reversed(missing):
        host_files.sync_directory(created.parent)


def _write_new(path, raw):
    if os.path.lexists(path):
        raise AdoptionError("operation_artifact_exists")
    # The private operation directory is exclusively created by this invocation.
    host_files.atomic_write(path, raw)


@contextmanager
def _locks(config, session):
    files = paths(config, session)
    descriptors = []
    try:
        for kind in ("reader_lock", "worker_lock", "recording_lock"):
            _mkdir(files[kind].parent)
            fd = host_files.open_regular(files[kind], os.O_CREAT | os.O_RDWR)
            descriptors.append(fd)
            if kind == "worker_lock":
                host_files.lock_file(fd, blocking=False)
            else:
                host_files.lock_file_bounded(fd, timeout=.5)
        yield files
    except BlockingIOError:
        raise AdoptionError("worker_or_state_busy") from None
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


def _quiescent(reader):
    if reader is None:
        return
    pid, identity = reader.get("worker_pid"), reader.get("worker_identity")
    if pid is None:
        if identity is not None:
            raise AdoptionError("invalid_worker_identity")
        return
    # Apply is Unix-only. Out-of-range pid_t values are not proof of death.
    if (type(pid) is not int or not 0 < pid <= 0x7fff_ffff
            or identity is not None and not isinstance(identity, dict)):
        raise AdoptionError("invalid_worker_identity")
    if host_process.process_alive(pid) is False:
        return
    if identity is not None:
        if (set(identity) != {"platform", "pid", "created", "executable"}
                or identity.get("pid") != pid or identity.get("platform") not in ("posix", "windows")
                or not isinstance(identity.get("executable"), str) or not identity["executable"]
                or len(identity["executable"].encode()) > 32768
                or identity["platform"] == "posix" and (not isinstance(identity.get("created"), str) or len(identity["created"]) != 24)
                or identity["platform"] == "windows" and (type(identity.get("created")) is not int or identity["created"] < 0)):
            raise AdoptionError("invalid_worker_identity")
        current = host_process.process_identity(pid)
        if current is not None and current != identity:
            return
    raise AdoptionError("worker_or_state_busy")


def _fail(callback, boundary):
    if callback is not None:
        callback(boundary)


# Stage/import and the explicit crossing are below; no ordinary reader imports
# this module to recover or convert historical state.

def _legacy_consumed(snapshot):
    database = snapshot["database"]
    if database is not None:
        raw = database["meta"].get("legacy_raw")
        legacy = _decode(raw, "invalid_legacy_preimage") if raw is not None else None
    else:
        legacy = snapshot["reader"]
    active = legacy.get("active") if isinstance(legacy, dict) else None
    result = set()
    if isinstance(active, dict) and isinstance(active.get("turn"), str) and HEX.fullmatch(str(active.get("request", ""))):
        for kind in ("user_message", "turn_end") if active.get("closed") is True else ("user_message",):
            result.add(sha(encoded([snapshot["host"], snapshot["session"], kind, active["turn"]])))
    return result


def _offset(value):
    direct = value.get("start_offset")
    reference = value.get("start_record", value.get("start_ref"))
    offset = direct if type(direct) is int else reference.get("byte_offset") if isinstance(reference, dict) else None
    if offset is not None and (type(offset) is not int or offset < 0):
        raise AdoptionError("invalid_legacy_finality_offset")
    return offset


def _import_snapshot(db, snapshot, identity, plan_hash):
    """Import known serialized meaning. Backups, not this projection, retain bytes."""
    import background_state as state
    state.initialize_schema(db, snapshot["host"], snapshot["session"], identity,
                            workspace=snapshot["workspace"])
    tx = state.SessionStore.from_connection(db, snapshot["host"], snapshot["session"], identity=identity)
    source = snapshot["database"]
    consumed = _legacy_consumed(snapshot)
    aggregate = {key: (snapshot["reader"] or {}).get(key, False if key == "unknown_usage" else 0)
                 for key in ("attempts", "input_tokens", "output_tokens", "cached_input_tokens", "reasoning_output_tokens", "unknown_usage")}
    aggregate_raw = encoded(aggregate).decode()
    routing_raw = None
    latest_user = latest_end = None
    if source is not None:
        # Optional telemetry has no admission meaning. Keep its stored bytes;
        # the new store projects malformed observations as unknown rather than
        # making an unrelated execution-state conversion depend on counters.
        aggregate_raw = source["meta"]["aggregate"]
        routing_raw = source["meta"]["routing"]
        latest_user, latest_end = source["meta"]["latest_user"], source["meta"]["latest_end"]
        for row in source["packets"]:
            db.execute("INSERT INTO events(id,kind,turn,digest,finality,usage) VALUES(?,?,?,?,?,?)",
                       (row["id"], row["kind"], row["turn"], row["digest"],
                        "consumed" if row["id"] in consumed else "open", row["usage"]))
        for row in source["calls"]:
            status = "abandoned" if row["status"] == "reserved" else row["status"]
            db.execute("INSERT INTO calls(id,event,stage,payload_version,payload,status,receipt) VALUES(?,?,?,?,?,?,?)",
                       (row["id"], row["packet"], row["stage"], 1, row["payload"], status, row["receipt"]))
    else:
        active = (snapshot["reader"] or {}).get("active")
        if isinstance(active, dict):
            for kind in ("user_message", "turn_end") if active.get("closed") is True else ("user_message",):
                event = sha(encoded([snapshot["host"], snapshot["session"], kind, active["turn"]]))
                db.execute("INSERT INTO events(id,kind,turn,digest,finality,usage) VALUES(?,?,?,?,?,?)",
                           (event, kind, active["turn"], active["request"], "consumed", encoded({}).decode()))
                if kind == "user_message": latest_user = event
                else: latest_end = event
    extra = {"adoption": {"schema": OP_SCHEMA, "plan_sha256": plan_hash,
                           "source_formats": {key: (snapshot[key] or {}).get("schema") for key in ("reader", "recording")},
                           "workspace_evidence": "stored" if snapshot["workspace"] is not None else "missing"}}
    if source is None and (snapshot["reader"] or {}).get("reservation") is not None:
        extra["adoption"]["unbound_legacy_reservation"] = snapshot["reader"]["reservation"]
    db.execute("UPDATE meta SET aggregate=?,routing=?,latest_user=?,latest_end=?,extra=? WHERE id=1",
               (aggregate_raw, routing_raw,
                latest_user, latest_end, encoded(extra).decode()))
    if snapshot["reader"] is not None:
        reader = dict(snapshot["reader"])
        # These are proofs of old bytes, not the new semantic contract.
        if "config_pin" in reader:
            reader["legacy_config_pin"] = reader.pop("config_pin")
        reader["legacy_schema"] = reader.get("schema")
        reader["worker_pid"] = reader["worker_identity"] = None
        reader["adoption"] = {"plan_sha256": plan_hash, "workspace_bound": snapshot["workspace"] is not None}
        tx.save_reader(reader)
    recording = snapshot["recording"]
    if recording is not None:
        control = {key: value for key, value in recording.items() if key != "jobs"}
        control["legacy_schema"] = control.get("schema")
        control["jobs"] = []
        tx.save_recording(tx.load_recording(control))
        for old in recording["jobs"]:
            job = dict(old)
            phase = job.get("phase")
            job["adoption"] = {"plan_sha256": plan_hash, "prior_phase": phase,
                               "workspace_bound": snapshot["workspace"] is not None}
            if phase in ("assessing", "write_intent"):
                job["adoption"]["prior_reason"] = job.get("reason")
                job.update(phase="unresolved", reason="interrupted_external_intent")
            # Added import annotations are optional; they must not displace an
            # old job at the format byte limit. Original fields remain intact.
            if len(encoded(job)) > 32 * 1024:
                job.pop("adoption", None)
                if "reason" not in old:
                    job.pop("reason", None)
            tx.put_recording_job(job)
            tx.remember_recording_turn(job["turn_id"], job["key"],
                _offset(job.get("admission", {})))
        for receipt in recording.get("receipts", []):
            turn, key = receipt.get("turn_id"), receipt.get("source_key")
            if isinstance(turn, str) and ID.fullmatch(turn) and isinstance(key, str) and HEX.fullmatch(key):
                tx.remember_recording_turn(turn, key, _offset(receipt.get("source", {})))
    return tx


def _stage(operation, snapshot, failpoint):
    import background_state as state
    stage = Path(operation["stage"])
    if os.path.lexists(stage):
        raise AdoptionError("unrecognized_existing_stage")
    fd = host_files.open_regular(stage, os.O_RDWR | os.O_CREAT | os.O_EXCL)
    os.close(fd)
    db = sqlite3.connect(stage.as_uri() + "?mode=rw", uri=True, timeout=0)
    try:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        _import_snapshot(db, snapshot, operation["identity"], operation["plan_sha256"])
        _fail(failpoint, "before_stage_commit")
        db.commit()
    finally:
        db.close()
    _no_sidecars(stage)
    host_files.sync_file(stage)
    host_files.sync_directory(stage.parent)
    state.verify_database(stage, operation["host"], operation["session"], identity=operation["identity"])
    _fail(failpoint, "after_stage_commit")
    raw = _read(stage, operation["max_bytes"])
    return {"schema": OP_SCHEMA, "identity": operation["identity"], "stage_sha256": sha(raw),
            "stage_bytes": len(raw)}


def _backup_snapshot(operation_dir, value, snapshot, failpoint):
    for kind in KINDS:
        raw = snapshot["raw"][kind]
        if raw is None:
            continue
        target = operation_dir / ("before-" + kind)
        if os.path.lexists(target):
            if _read(target, value["max_bytes"]) != raw:
                raise AdoptionError("backup_preimage_changed")
        else:
            _fail(failpoint, "before_backup_" + kind)
            _write_new(target, raw)
            _fail(failpoint, "after_backup_" + kind)
    _write_new(operation_dir / "backups-complete.json", encoded({"schema": OP_SCHEMA,
               "plan_sha256": sha(encoded(value)), "preimages": value["preimages"]}))
    _fail(failpoint, "after_backups")


def _assert_current(path, expected, maximum):
    current = _read(path, maximum)
    if _descriptor(path, current) != expected:
        raise AdoptionError("planned_preimage_changed")


def _marker(operation):
    import background_state as state
    return encoded(state.redirect_marker(operation["host"], operation["session"], operation["identity"]))


def _sync_published(path):
    # A matching target can survive a rename whose following durability barrier
    # failed. Recognition proves identity, not that an earlier fsync completed.
    host_files.sync_file(path)
    host_files.sync_directory(path.parent)


def _published_identity(path, operation):
    """Post-publication DB bytes may have advanced; immutable identity must not."""
    import background_state as state
    try:
        state.verify_database(path, operation["host"], operation["session"], identity=operation["identity"])
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)
        try:
            row = db.execute("SELECT extra FROM meta WHERE id=1").fetchone()
            extra = _decode(row[0], "invalid_adoption_provenance") if row is not None else {}
            return extra.get("adoption", {}).get("plan_sha256") == operation["plan_sha256"]
        finally:
            db.close()
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return False


def _revalidate_workspace(value):
    config = configuration(value["state_dir"], value["host"])
    current = _main_workspace(_read(paths(config, value["session"])["main"], RECORDING_BYTES))
    if value.get("main_workspace") is not None and current != value["main_workspace"]:
        raise AdoptionError("workspace_changed")
    if current is not None and value.get("workspace") is not None and current != value["workspace"]:
        raise AdoptionError("workspace_changed")


def _cross(operation_dir, operation, value, staged, failpoint):
    files = {key: Path(item["path"]) if item["path"] is not None else None for key, item in value["preimages"].items()}
    marker = _marker(operation)
    _check_directories(value["directories"])
    _no_sidecars(files["database"])
    if _published_identity(files["database"], operation):
        # Never republish the original stage over legitimate post-adoption work.
        for kind in ("reader", "recording"):
            if _read(files[kind], READER_BYTES) != marker:
                raise AdoptionError("published_store_redirect_changed")
            _sync_published(files[kind])
        _sync_published(files["database"])
        result = {"schema": OP_SCHEMA, "status": "complete", "identity": operation["identity"],
                  "plan_sha256": operation["plan_sha256"], "publication": "already_published"}
    else:
        _assert_current(files["database"], value["preimages"]["database"], value["max_bytes"])
        _revalidate_workspace(value)
        stage = Path(operation["stage"])
        if sha(_read(stage, value["max_bytes"]) or b"") != staged["stage_sha256"]:
            raise AdoptionError("prepared_stage_changed")
        for kind in ("reader", "recording"):
            path = files[kind]
            current = _read(path, value["max_bytes"])
            if current != marker:
                if _descriptor(path, current) != value["preimages"][kind]:
                    raise AdoptionError("planned_preimage_changed")
                _fail(failpoint, "before_retire_" + kind)
                host_files.atomic_write(path, marker)
                _fail(failpoint, "after_retire_" + kind)
            _sync_published(path)
        _revalidate_workspace(value)
        _no_sidecars(stage)
        _no_sidecars(files["database"])
        _assert_current(files["database"], value["preimages"]["database"], value["max_bytes"])
        _fail(failpoint, "before_database_publish")
        if value["preimages"]["database"]["present"]:
            host_files.replace_file(stage, files["database"])
        else:
            host_files.rename_no_replace(stage, files["database"])
        _fail(failpoint, "after_database_publish")
        if not _published_identity(files["database"], operation):
            raise AdoptionError("published_identity_unverified")
        _sync_published(files["database"])
        result = {"schema": OP_SCHEMA, "status": "complete", "identity": operation["identity"],
                  "plan_sha256": operation["plan_sha256"], "publication": "published"}
    complete = operation_dir / "complete.json"
    if not os.path.lexists(complete):
        _fail(failpoint, "before_completion_receipt")
        _write_new(complete, encoded(result))
        _fail(failpoint, "after_completion_receipt")
    _sync_published(complete)
    return result


def apply(value, receipt_dir, *, failpoint=None):
    """The only initial live mutation entrypoint. No actors/services are stopped."""
    if host_files.WINDOWS:
        raise AdoptionError("adoption_apply_unsupported_on_windows")
    config = _verify_plan(value)
    operation_dir = _absolute(receipt_dir)
    if os.path.lexists(operation_dir):
        raise AdoptionError("receipt_directory_exists_use_recover")
    with _locks(config, value["session"]) as files:
        _verify_plan(value)
        snapshot = _snapshot(config, value["session"], value["max_bytes"])
        _quiescent(snapshot["reader"])
        # Lock files/directories may be new; all admitted source identities remain.
        _mkdir(operation_dir.parent)
        host_files.ensure_private_directory(operation_dir, parents=False, exist_ok=False)
        host_files.sync_directory(operation_dir.parent)
        _write_new(operation_dir / "plan.json", encoded(value))
        identity = secrets.token_hex(16)
        operation = {"schema": OP_SCHEMA, "identity": identity, "host": value["host"],
                     "session": value["session"], "plan_sha256": sha(encoded(value)),
                     "max_bytes": value["max_bytes"],
                     "stage": str(files["database"].with_name("." + files["database"].name + ".adopt-" + identity))}
        _write_new(operation_dir / "operation.json", encoded(operation))
        _fail(failpoint, "after_operation")
        _backup_snapshot(operation_dir, value, snapshot, failpoint)
        staged = _stage(operation, snapshot, failpoint)
        _write_new(operation_dir / "staged.json", encoded(staged))
        _fail(failpoint, "after_stage_receipt")
        return _cross(operation_dir, operation, value, staged, failpoint)


def _read_operation(operation_dir):
    value = _decode(_read(operation_dir / "plan.json", RECORDING_BYTES), "invalid_operation_plan")
    operation = _decode(_read(operation_dir / "operation.json", READER_BYTES), "invalid_operation_receipt")
    if (not isinstance(value, dict) or value.get("schema") != PLAN_SCHEMA
            or not isinstance(operation, dict) or operation.get("schema") != OP_SCHEMA
            or operation.get("plan_sha256") != sha(encoded(value))
            or (operation.get("host"), operation.get("session")) != (value.get("host"), value.get("session"))
            or not isinstance(operation.get("identity"), str)
            or not re.fullmatch(r"[0-9a-f]{32}", operation["identity"])):
        raise AdoptionError("invalid_operation_receipt")
    config = configuration(value["state_dir"], value["host"], value.get("workspace"))
    files = paths(config, value["session"])
    expected_stage = files["database"].with_name("." + files["database"].name + ".adopt-" + operation["identity"])
    if operation.get("stage") != str(expected_stage) or operation.get("max_bytes") != value.get("max_bytes"):
        raise AdoptionError("invalid_operation_stage")
    if any(value["preimages"][key]["path"] != (str(files[key]) if files[key] is not None else None) for key in KINDS):
        raise AdoptionError("invalid_operation_paths")
    return config, value, operation


def recover(receipt_dir, *, failpoint=None):
    """Continue only this recognized publication; never restore over new work."""
    if host_files.WINDOWS:
        raise AdoptionError("adoption_apply_unsupported_on_windows")
    operation_dir = _absolute(receipt_dir)
    config, value, operation = _read_operation(operation_dir)
    with _locks(config, value["session"]):
        _check_directories(value["directories"])
        staged_raw = _read(operation_dir / "staged.json", READER_BYTES)
        if staged_raw is None:
            # No target can have crossed before staged.json was made durable.
            _verify_plan(value)
            snapshot = _snapshot(config, value["session"], value["max_bytes"])
            _quiescent(snapshot["reader"])
            for kind in KINDS:
                raw = snapshot["raw"][kind]
                backup = _read(operation_dir / ("before-" + kind), value["max_bytes"])
                if backup is not None and backup != raw:
                    raise AdoptionError("backup_preimage_changed")
            if not os.path.lexists(operation_dir / "backups-complete.json"):
                _backup_snapshot(operation_dir, value, snapshot, failpoint)
            stage = Path(operation["stage"])
            if os.path.lexists(stage):
                if not _published_identity(stage, operation):
                    raise AdoptionError("incomplete_stage_preserved")
                _no_sidecars(stage)
                host_files.sync_file(stage)
                host_files.sync_directory(stage.parent)
                raw = _read(stage, value["max_bytes"])
                staged = {"schema": OP_SCHEMA, "identity": operation["identity"],
                          "stage_sha256": sha(raw), "stage_bytes": len(raw)}
            else:
                staged = _stage(operation, snapshot, failpoint)
            _write_new(operation_dir / "staged.json", encoded(staged))
        else:
            staged = _decode(staged_raw, "invalid_stage_receipt")
            if (not isinstance(staged, dict) or staged.get("schema") != OP_SCHEMA or staged.get("identity") != operation["identity"]
                    or not isinstance(staged.get("stage_sha256"), str) or not HEX.fullmatch(staged["stage_sha256"])):
                raise AdoptionError("invalid_stage_receipt")
        # Complete receipts can themselves be visible after a failed directory
        # barrier. Require every paired preimage and finish those barriers before
        # either initial publication or its exact retry.
        for kind, expected in value["preimages"].items():
            backup = operation_dir / ("before-" + kind)
            raw = _read(backup, value["max_bytes"])
            if (raw is not None) != expected["present"] or raw is not None and sha(raw) != expected["sha256"]:
                raise AdoptionError("backup_preimage_changed")
            if raw is not None:
                _sync_published(backup)
        for name in ("plan.json", "operation.json", "backups-complete.json", "staged.json"):
            _sync_published(operation_dir / name)
        return _cross(operation_dir, operation, value, staged, failpoint)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Inspect or explicitly adopt retained Mneme background session state; never contacts memory owners.")
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("inspect", "plan"):
        item = sub.add_parser(command)
        item.add_argument("--state-dir", type=Path, required=True)
        item.add_argument("--source-host", choices=capture_source.HOSTS, default="codex")
        item.add_argument("--session", required=True)
        item.add_argument("--workspace", type=Path)
        item.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    item = sub.add_parser("apply")
    item.add_argument("--plan", type=Path, required=True)
    item.add_argument("--receipt-dir", type=Path, required=True)
    item = sub.add_parser("recover")
    item.add_argument("--receipt-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command in ("inspect", "plan"):
            config = configuration(args.state_dir, args.source_host, args.workspace)
            function = inspect if args.command == "inspect" else plan
            result = function(config, args.session, max_bytes=args.max_bytes)
        elif args.command == "apply":
            result = apply(_decode(_read(args.plan, RECORDING_BYTES), "invalid_operation_plan"), args.receipt_dir)
        else:
            result = recover(args.receipt_dir)
        print(encoded(result).decode())
        return 1 if result.get("status") == "refused" else 0
    except (AdoptionError, OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        error = sys.exc_info()[1]
        reason = str(error) if isinstance(error, AdoptionError) else "adoption_failed_inspect_preserved_state"
        print(encoded({"schema": OP_SCHEMA, "status": "refused", "reason": reason}).decode())
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
