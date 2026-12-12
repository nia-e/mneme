"""Generate actual 6983606 Codex-v2 and Claude-v1 reader states, without schema edits.

The immutable prior source is extracted into an isolated temporary directory.
Its _new/notice/close_turn/_state own the serialized result. Only synthetic
environmental inputs and test telemetry are injected; no live configuration,
worker, model, owner, transcript or current checkout helper is consulted.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
from unittest.mock import patch

REVISION = "6983606a89449c719192f96691acaf4a8b4f01d5"
READER_SHA256 = "a532a9cce74f7d9b0144fc223ebfdf6956038f7468c4b0a3d8b09c21e6c7cb09"
HERE = Path(__file__).resolve().parent
SERVICE = Path("/synthetic/mneme/service.json")
SERVICE_BYTES = b'{"synthetic":"not opened by any native client"}'


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def produce(helpers, output):
    sys.path.insert(0, str(helpers))
    import reader_worker as reader
    import capture_source
    import recording_jobs
    for module in (reader, capture_source, recording_jobs):
        assert Path(module.__file__).resolve().parent == helpers.resolve()
    assert sha(Path(reader.__file__).read_bytes()) == READER_SHA256
    entries = {}
    for host, filename, expected in (
        ("codex", "codex-reader-v2.json", "mneme.codex-reader.state.v2"),
        ("claude_code", "claude-reader-v1.json", "mneme.claude-reader.state.v1"),
    ):
        session, turn = "background-predecessor-" + host, "consumed"
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
            config = {"state_dir": Path(temporary) / "state", "service_config": SERVICE,
                      "project_root": Path("/synthetic/mneme/project"), "memory_scope": "project",
                      "recording_mode": "automatic", "reader_model": "gpt-6.1-sol",
                      "librarian_effort": "medium", "recall_mode": "off"}
            if host == "claude_code":
                config.update(schema="mneme.claude-hooks.config.v1", source_host=host,
                              assessor=host, reader_model="claude-sonnet-4-6")
            real_read = recording_jobs.read_regular
            stack.enter_context(patch.object(recording_jobs, "read_regular", side_effect=lambda path, limit:
                SERVICE_BYTES if Path(path) == SERVICE else real_read(path, limit)))
            stack.enter_context(patch.object(reader.time, "time", return_value=1720000000.0))
            tokens = iter(range(1, 20))
            stack.enter_context(patch.object(reader.secrets, "token_hex", side_effect=lambda size:
                format(next(tokens), "x").zfill(size * 2)))
            stack.enter_context(patch.object(reader, "_activity_emit", return_value=None))
            event = {"session_id": session, "turn_id": turn,
                     "prompt": "This synthetic historical turn has already been consumed."}
            result = reader.notice(config, event, True)
            assert result["outcome"] == ("queued" if host == "codex" else "skipped"), result
            reader.close_turn(config, session, turn)

            def telemetry(data):
                # The prior JSON is the canonical telemetry store. This is an
                # ordinary prior _state mutation, not post-publication editing.
                data.update(attempts=71, input_tokens=350000, output_tokens=25000,
                            cached_input_tokens=50000, reasoning_output_tokens=12000,
                            unknown_usage=True)
                return None, True

            assert reader._state(config, session, telemetry) == (True, None)
            raw = reader._paths(config, session)[0].read_bytes()
            value = json.loads(raw)
            assert value["schema"] == expected and reader._valid(value, config)
            assert value["active"]["turn"] == turn and value["active"]["closed"] is True
            assert value["pending"] is None and value["reservation"] is None and value["worker_pid"] is None
            (output / filename).write_bytes(raw)
            entries[filename] = {"sha256": sha(raw), "host": host, "session": session,
                                 "turn": turn, "schema": expected,
                                 "prompt_sha256": value["active"]["request"]}
    modules = {}
    for module in tuple(sys.modules.values()):
        path = getattr(module, "__file__", None)
        if path and Path(path).suffix == ".py" and Path(path).parent.resolve() == helpers.resolve():
            modules[Path(path).name] = sha(Path(path).read_bytes())
    manifest = {"schema": "mneme.synthetic-predecessor-fixtures.v1", "source_commit": REVISION,
                "generation": "Unmodified prior _new, notice, close_turn and _state with fixed environmental inputs and synthetic telemetry.",
                "schema_substitution": False, "files": entries, "producer_source_sha256": modules,
                "limitations": "Synthetic retained state, not captured live traffic or evidence of actual usage. No migration performed."}
    (output / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n")


def generate(output):
    if output.exists():
        raise ValueError("generation output already exists")
    repository = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], cwd=HERE, text=True).strip()
    raw = subprocess.check_output(["git", "archive", REVISION, "integrations/codex"], cwd=repository)
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        helpers = root / "helpers"
        helpers.mkdir()
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            for member in archive.getmembers():
                path = Path(member.name)
                if member.isfile() and path.parent == Path("integrations/codex") and path.suffix == ".py":
                    (helpers / path.name).write_bytes(archive.extractfile(member).read())
        output.mkdir(parents=True)
        env = {**os.environ, "HOME": str(root / "home"), "CODEX_HOME": str(root / "codex-home"),
               "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--produce", str(helpers),
                        "--output", str(output.resolve())], env=env, check=True, timeout=30)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--produce", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.produce:
        produce(args.produce, args.output)
    else:
        generate(args.output)
