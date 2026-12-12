"""Generate synthetic current-format fixtures with the exact be3fd implementation.

Regeneration needs the named Git object, not the current checkout. Checked-in
fixtures and probe.py do not need Git. Source observation, model output and owner
acknowledgements are synthetic boundaries; lifecycle, validation, contracts,
packet transactions and JSON publication execute the unmodified prior code.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
REVISION = "be3fd1240eaade609a1e97078d7288fc9df31a78"
DB_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
NODE_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
SERVICE = Path("/synthetic/mneme/service.json")
SERVICE_BYTES = b'{"synthetic":"not opened by any native client"}'
PROMPT = "Keep the exact synthetic source provenance."


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def dump(path, value):
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")


class Interrupted(BaseException):
    """Simulated process loss, outside the old worker's Exception handler."""


def produce(helpers, output):
    """Run only in a fresh subprocess with an isolated full pinned source tree."""
    sys.path.insert(0, str(helpers))
    import capture_source
    import claude_observer
    import fixture_source_turn as source
    import hook_recall
    import reader_worker as reader
    import recording_contract as contract
    import recording_jobs as jobs
    import turn_observer
    from probe import config_for

    for module in (capture_source, reader, jobs, contract, turn_observer, claude_observer):
        assert Path(module.__file__).resolve().parent == helpers.resolve()
    cases = []

    for host in ("codex", "claude_code"):
        for case in ("idle", "reserved", "uncertain_write", "legacy_consumed"):
            session = ("background-predecessor-" + host if case == "legacy_consumed"
                       else "background-fixture-" + host + "-" + case)
            target = output / "cases" / host / case
            target.mkdir(parents=True)
            with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
                root = Path(temporary).resolve()
                config = config_for(root / "state", host)
                physical = root / "sources"
                physical.mkdir()
                transcript = physical / (session + ".jsonl")
                transcript.write_bytes(b"")
                virtual = "/synthetic/" + host + "/sessions/" + session + ".jsonl"
                observations, admissions = {}, {}
                real_read = jobs.read_regular
                stack.enter_context(patch.object(jobs, "read_regular", side_effect=lambda path, limit:
                    SERVICE_BYTES if Path(path) == SERVICE else real_read(path, limit)))
                stack.enter_context(patch.object(jobs.time, "time", return_value=1000.0))
                stack.enter_context(patch.object(jobs.time, "monotonic", return_value=100.0))
                stack.enter_context(patch.object(jobs, "_boot_id", return_value="synthetic-boot"))
                token_counter = iter(range(1, 1000))
                stack.enter_context(patch.object(reader.secrets, "token_hex", side_effect=lambda size:
                    format(next(token_counter), "x").zfill(size * 2)))
                stack.enter_context(patch.object(hook_recall, "resolve_project_identity", return_value={
                    "outcome": "ok", "db_id": DB_ID, "native_work": {"decoded_bytes": 100}}))
                stack.enter_context(patch.object(hook_recall, "collect_overlap", return_value={
                    "outcome": "empty", "cards": [], "db_id": DB_ID}))
                stack.enter_context(patch.object(capture_source, "admit", side_effect=lambda _config, event:
                    {"status": "admitted", "admission": admissions[event["turn_id"]]}))
                stack.enter_context(patch.object(capture_source, "observe", side_effect=lambda _config, admission, **_:
                    json.loads(json.dumps(observations[admission.turn_id]))))
                # No activity destination is configured, and this adapter is
                # explicitly outside the durable-state fixture's claim.
                stack.enter_context(patch.object(jobs, "_emit_activity", return_value=None))
                stack.enter_context(patch.object(reader, "_activity_emit", return_value=None))

                def append(rows):
                    with transcript.open("ab") as stream:
                        stream.write(source.encoded(rows))

                previous_uuid = None

                def open_turn(turn):
                    nonlocal previous_uuid
                    prompt = PROMPT + " Turn " + turn + "."
                    if host == "codex":
                        if not transcript.stat().st_size:
                            append([source.header(session)])
                        append([source.start(turn), source.context(turn),
                                source.user(prompt, identifier="prompt-" + turn, turn=turn)])
                        result = turn_observer.admit_source_turn(transcript, sessions_root=physical,
                            session_id=session, turn_id=turn, expected_prompt_sha256=digest(prompt.encode()))
                        actual = result["admission"]
                        observations[turn] = turn_observer.observe_source_turn(actual)
                    else:
                        append([{"type": "user", "uuid": "prompt-" + turn,
                                 "parentUuid": previous_uuid, "sessionId": session, "isSidechain": False,
                                 "message": {"role": "user", "content": prompt}}])
                        result = claude_observer.admit_source_turn(transcript, sessions_root=physical,
                            session_id=session, turn_id=turn, expected_prompt_sha256=digest(prompt.encode()))
                        actual = result["admission"]
                        observations[turn] = claude_observer.observe_source_turn(actual)
                    assert result["status"] == "admitted", result
                    # Deterministic environmental witnesses are injected BEFORE
                    # the real lifecycle computes/publishes its replay proofs.
                    admissions[turn] = replace(actual, path=virtual,
                        sessions_root=str(Path(virtual).parent), device=1, inode=2)
                    event = {"session_id": session, "turn_id": turn, "prompt": prompt,
                             "transcript_path": virtual}
                    reader.notice(config, event, True)
                    outcome = jobs.notice(config, event)
                    assert outcome == {"outcome": "admitted"}, outcome
                    if host == "codex":
                        append([source.assistant("Synthetic source checked.", identifier="answer-" + turn,
                                                 turn=turn), source.event("task_complete", turn)])
                        observations[turn] = turn_observer.observe_source_turn(actual)
                        assert jobs.close_turn(config, session, turn)
                    else:
                        previous_uuid = "answer-" + turn
                        append([{"type": "assistant", "uuid": previous_uuid, "parentUuid": "prompt-" + turn,
                                 "sessionId": session, "isSidechain": False,
                                 "message": {"role": "assistant", "content": [
                                     {"type": "text", "text": "Synthetic source checked."}]}}])
                        stop = {"hook_event_name": "Stop", "session_id": session, "prompt_id": turn,
                                "transcript_path": virtual, "last_assistant_message": "Synthetic source checked.",
                                "stop_hook_active": False}
                        assert jobs.record_stop(config, session, turn, stop)
                        assert jobs.recover_stopped_turns(config, {"session_id": session,
                                                                  "transcript_path": virtual})
                        boundary = {"schema": claude_observer.BOUNDARY_SCHEMA, "session_id": session,
                                    "turn_id": turn, "kind": "resume", "next_turn_id": None,
                                    "prompt_sha256": None, "transcript_path": str(transcript)}
                        observations[turn] = claude_observer.observe_source_turn(actual,
                            stop_receipt={**stop, "transcript_path": str(transcript)}, boundary_receipt=boundary)
                    assert capture_source.assessable(observations[turn]), observations[turn]
                    reader.close_turn(config, session, turn)

                class Runtime:
                    mode = "proposed"

                    def assess(self, observation, overlap, **_):
                        if self.mode == "interrupt":
                            raise Interrupted("after reservation, before assessment result")
                        _, context = contract.prepare(observation, overlap)
                        assert isinstance(context, contract.ValidationContext), context
                        binding = context.bindings[0]
                        citation = contract.Citation(binding.evidence_id, binding.kind, binding.source_ref_json,
                                                     binding.source_field, binding.rendering)
                        proposal = contract.Proposal("lesson", "Keep exact source provenance.",
                            "The user explicitly requested exact synthetic source provenance.", (citation,), None)
                        # Intentionally above the old per-packet input/output
                        # allowance; the pre-call gate cannot reject a late receipt.
                        return {"reason": "proposed", "provider_attempt": True,
                                "usage": {"input_tokens": 320000, "output_tokens": 25000}, "proposal": proposal}

                runtime = Runtime()
                write_mode = "verified"

                def native_write(_config, job, _timeout):
                    current = jobs._load(jobs._path(config, session), session, config)
                    intent = next(row for row in current["jobs"] if row["key"] == job["key"])
                    assert intent["phase"] == "write_intent" and intent["active_branch"] == "save"
                    assert intent["payload"]["source"]["key"] == job["key"]
                    if write_mode == "interrupt":
                        raise Interrupted("after durable SAVE intent, before acknowledgement")
                    if write_mode == "unverified":
                        return {"readback_status": "unverified"}
                    return {"db": "project", "db_id": DB_ID, "id": NODE_ID,
                            "readback_status": "verified", "replayed": False}

                def step():
                    return jobs.step(config, session, runtime,
                        lambda key: reader._recording_reserve(config, session, key),
                        lambda key, result: reader._recording_account(config, session, key, result),
                        reserve_packet=lambda key, packet: reader._recording_reserve(config, session, key, packet),
                        native_write=native_write)

                jobs.session_start(config, {"session_id": session, "source": "startup"})
                if case == "legacy_consumed":
                    predecessor = HERE / "predecessor"
                    filename = "codex-reader-v2.json" if host == "codex" else "claude-reader-v1.json"
                    entry = json.loads((predecessor / "manifest.json").read_bytes())["files"][filename]
                    raw = (predecessor / filename).read_bytes()
                    assert digest(raw) == entry["sha256"] and entry["session"] == session
                    legacy_path = reader._paths(config, session)[0]
                    legacy_path.parent.mkdir(parents=True)
                    legacy_path.write_bytes(raw)
                    legacy_path.chmod(0o600)
                    legacy_path.with_suffix(".fence").write_text(json.loads(raw)["fence"])
                    assert reader._state(config, session, lambda data: (None, False)) == (True, None)
                    assert reader.notice(config, {"session_id": session, "turn_id": "consumed",
                        "prompt": "This synthetic historical turn has already been consumed."}, True) == {"outcome": "replay"}
                else:
                    open_turn("completed")
                    assert step()
                    finished = jobs._load(jobs._path(config, session), session, config)
                    assert not finished["jobs"] and finished["receipts"][0]["outcome"] == "verified", finished
                if case == "uncertain_write":
                    open_turn("unresolved")
                    write_mode = "unverified"
                    assert step()
                    open_turn("write-intent")
                    write_mode = "interrupt"
                    try:
                        step()
                    except Interrupted:
                        pass
                    else:
                        raise AssertionError("SAVE interruption did not escape")
                elif case == "reserved":
                    open_turn("assessing")
                    runtime.mode = "interrupt"
                    try:
                        step()
                    except Interrupted:
                        pass
                    else:
                        raise AssertionError("assessment interruption did not escape")
                    open_turn("runnable")

                if case == "idle":
                    # Exercise actual old call reservation/settlement with a
                    # missing receipt; this is telemetry, not a fabricated count.
                    def unknown(data):
                        ledger = data["_accounting"]
                        packet, _ = ledger.bind("turn_end", "usage-unknown", digest(b"unknown receipt"))
                        assert ledger.reserve(packet, "unknown-call", {"recording": "unknown-job"},
                                              reader.resolve(config), stage="recording")
                        assert ledger.settle("unknown-call", {"provider_attempt": True, "usage": None})
                        return None, True
                    assert reader._state(config, session, unknown)[0]

                path = reader._paths(config, session)[0]
                # A genuine two-file commit cut: DB changes are committed by
                # _state, then its JSON publication fails. Never hand-edit totals.
                if case == "uncertain_write":
                    def late(data):
                        ledger = data["_accounting"]
                        packet, _ = ledger.bind("turn_end", "late-unknown", digest(b"late unknown receipt"))
                        assert ledger.reserve(packet, "late-unknown-call", {"recording": "late-unknown-job"},
                                              reader.resolve(config), stage="recording")
                        assert ledger.settle("late-unknown-call", {"provider_attempt": True, "usage": None})
                        return None, True
                    with patch.object(reader, "_write", side_effect=OSError("synthetic JSON publication interruption")):
                        assert reader._state(config, session, late) == (False, None)

                for source_path, name in ((path, "reader.json"),
                    (path.with_suffix(".accounting.sqlite3"), "reader.accounting.sqlite3"),
                    (jobs._path(config, session), "recording.json")):
                    shutil.copyfile(source_path, target / name)
                recording = json.loads((target / "recording.json").read_bytes())
                control = json.loads((target / "reader.json").read_bytes())
                with sqlite3.connect(target / "reader.accounting.sqlite3") as database:
                    assert database.execute("PRAGMA integrity_check").fetchone() == ("ok",)
                    aggregate = json.loads(database.execute("SELECT aggregate FROM meta").fetchone()[0])
                    calls = database.execute("SELECT id,status FROM calls ORDER BY id").fetchall()
                metadata = {"host": host, "session": session, "case": case, "source_commit": REVISION,
                            "reader_schema": control["schema"], "recording_schema": recording["schema"],
                            "accounting_schema": "mneme.packet-accounting.v1",
                            "job_phases": {j["turn_id"]: j["phase"] for j in recording["jobs"]},
                            "completed_turns": [r["turn_id"] for r in recording["receipts"]],
                            "calls": calls, "aggregate_usage": aggregate,
                            "json_mirror_differs": any(control[k] != aggregate[k] for k in aggregate),
                            "genuine_predecessor_import": case == "legacy_consumed",
                            "sqlite_version": sqlite3.sqlite_version,
                            "environmental_substitutions": ["virtual source paths and device/inode before lifecycle admission",
                                "fixed clock, boot witness and random tokens", "synthetic service bytes",
                                "actual prior observers over synthetic transcripts", "fake assessment and native SAVE receipts",
                                "activity sink disabled; no owner, provider, enrolled config or user transcript"]}
                dump(target / "case.json", metadata)
                cases.append(str(target.relative_to(output)))
    modules = {}
    for module in tuple(sys.modules.values()):
        name = getattr(module, "__file__", None)
        if name and Path(name).suffix == ".py" and Path(name).parent.resolve() == helpers.resolve():
            modules[Path(name).name] = digest(Path(name).read_bytes())
    dump(output / "producer-modules.json", {"source_commit": REVISION, "sha256": modules})
    dump(output / "generation.json", {"source_commit": REVISION, "cases": cases,
        "method": "Unmodified prior reader and recording lifecycle, contracts and persistence; synthetic external boundaries.",
        "regeneration_identity": "JSON and logical SQLite rows are deterministic; SQLite physical bytes may vary by library version."})


def generate(output):
    if output.exists():
        raise ValueError("refuse to overwrite existing fixture generation directory")
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        helpers = root / "helpers"
        helpers.mkdir()
        # Read only root Python helpers at the immutable revision. No checkout,
        # hooks or retained target artifact is used as a source dependency.
        repository = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], cwd=HERE, text=True).strip()
        archive = subprocess.check_output(["git", "archive", REVISION, "integrations/codex"], cwd=repository)
        with tarfile.open(fileobj=io.BytesIO(archive)) as source:
            for member in source.getmembers():
                path = Path(member.name)
                if member.isfile() and path.parent == Path("integrations/codex") and path.suffix == ".py":
                    (helpers / path.name).write_bytes(source.extractfile(member).read())
        expected = json.loads((HERE / "prior-sources.json").read_bytes())
        for name, sha in expected["sha256"].items():
            assert digest((helpers / name).read_bytes()) == sha
        output.mkdir(parents=True)
        env = {**os.environ, "HOME": str(root / "home"), "CODEX_HOME": str(root / "codex-home"),
               "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--produce",
                        str(helpers), "--output", str(output.resolve())], env=env, check=True, timeout=60)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--produce", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.produce:
        produce(args.produce, args.output)
    else:
        generate(args.output)
