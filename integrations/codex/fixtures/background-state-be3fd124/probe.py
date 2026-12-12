"""Disposable, portable be3fd writer probes; never import current Mneme helpers.

The old persistence modules are byte-for-byte copies. Import-only adapters below
make native/model/observer entrypoints unavailable; they do not replace either
writer, its validation, SQLite transaction, file admission, locking or publication.
Run this in a subprocess: the pinned modules use their historical import names.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
from pathlib import Path
import shutil
import sys
import types

HERE = Path(__file__).resolve().parent
ROOT_SCHEMA = "mneme.synthetic-background-root.v1"


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def verified_sources():
    receipt = json.loads((HERE / "prior-sources.json").read_bytes())
    for name, expected in receipt["sha256"].items():
        actual = hashlib.sha256((HERE / "prior" / name).read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError("frozen writer source changed: " + name)
    return receipt


def config_for(root, host):
    config = {"state_dir": Path(root), "service_config": Path("/synthetic/mneme/service.json"),
              "project_root": Path("/synthetic/mneme/project"), "memory_scope": "project",
              "recording_mode": "automatic", "reader_model": "gpt-6.1-sol",
              "librarian_effort": "medium", "recall_mode": "off"}
    if host == "claude_code":
        config.update(schema="mneme.claude-hooks.config.v1", source_host=host,
                      assessor=host, reader_model="claude-sonnet-4-6")
    elif host != "codex":
        raise ValueError("unsupported synthetic host")
    return config


def materialize(case, root):
    """Copy one immutable synthetic case into a new exclusively owned directory."""
    case, root = Path(case), Path(root)
    metadata = json.loads((case / "case.json").read_bytes())
    root.mkdir(mode=0o700)  # No merge with an existing or live directory.
    host, session = metadata["host"], metadata["session"]
    prefix = Path() if host == "codex" else Path("capture") / "claude_code"
    name = hashlib.sha256(session.encode()).hexdigest()
    paths = {"reader.json": prefix / "reader" / (name + ".json"),
             "reader.accounting.sqlite3": prefix / "reader" / (name + ".accounting.sqlite3"),
             "recording.json": prefix / "recording" / (name + ".json")}
    for source, relative in paths.items():
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copyfile(case / source, destination)
        destination.chmod(0o600)
    # Recreate only the published, synthetic delivery fence; no live actor exists.
    reader = json.loads((case / "reader.json").read_bytes())
    fence = reader.get("fence")
    if fence:
        path = (root / paths["reader.json"]).with_suffix(".fence")
        path.write_text(fence)
        path.chmod(0o600)
    marker = {"schema": ROOT_SCHEMA, "host": host, "session": session,
              "source_commit": verified_sources()["source_commit"],
              "case": metadata["case"], "files": {k: str(v) for k, v in paths.items()}}
    (root / ".synthetic-background-root.json").write_bytes(encoded(marker) + b"\n")
    return marker


def _unavailable(*_args, **_kwargs):
    raise AssertionError("external or non-persistence path reached by old-writer probe")


def _adapter(name, **members):
    module = types.ModuleType(name)
    module.__dict__.update(members)
    sys.modules[name] = module


def load_writers():
    verified_sources()
    sys.path.insert(0, str(HERE / "prior"))
    # These imports are not used by _state/_transaction for schema-less project
    # fixtures. A surprising call fails rather than falling through to live code.
    _adapter("host_process", process_alive=_unavailable, process_identity=_unavailable)
    _adapter("reader_contract", plan=_unavailable, prepare=_unavailable)
    _adapter("touchstone_contract", delivery_cache_fingerprint=_unavailable)
    _adapter("target_policy", target_kwargs=_unavailable,
             global_preferences_policy=_unavailable, GLOBAL_PREFERENCE_CUE="unused")
    _adapter("turn_observer", Limits=_unavailable, validate_delivery_packet=_unavailable)
    _adapter("recording_contract")  # assessment's pure diagnostic path needs no contract methods.
    _adapter("registry_runtime", reader_session_current=_unavailable)
    _adapter("session_activity", emit=_unavailable)
    jobs = importlib.import_module("recording_jobs")
    reader = importlib.import_module("reader_worker")
    for module in (jobs, reader):
        if Path(module.__file__).resolve().parent != HERE / "prior":
            raise ValueError("old-writer import escaped frozen capsule")
    return reader, jobs


def run(root):
    root = Path(root).resolve(strict=True)
    marker = json.loads((root / ".synthetic-background-root.json").read_bytes())
    if marker.get("schema") != ROOT_SCHEMA:
        raise ValueError("old writers require a materialized disposable fixture")
    config = config_for(root, marker["host"])
    session = marker["session"]
    reader, jobs = load_writers()
    invoked = {"reader": False, "recording": False}

    def change(lane):
        def mutate(data):
            invoked[lane] = True
            data["synthetic_prior_writer_probe"] = True
            return "old_writer_committed", True
        return mutate

    # allow_stale is the real old settlement route. It does not replace either
    # writer's structural/schema checks and is deliberately the stronger probe.
    first = reader._state(config, session, change("reader"), allow_stale=True)
    second = jobs._transaction(config, session, change("recording"), create=True)
    return {"source_commit": verified_sources()["source_commit"],
            "host": marker["host"], "session": session,
            "reader": {"success": first[0], "result": first[1], "callback_invoked": invoked["reader"]},
            "recording": {"success": second[0], "result": second[1], "callback_invoked": invoked["recording"]}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--materialize", type=Path, help="Copy this case into a new root before probing")
    args = parser.parse_args()
    if args.materialize is not None:
        materialize(args.materialize, args.root)
    print(json.dumps(run(args.root), sort_keys=True))
