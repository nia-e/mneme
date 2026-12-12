"""One disposable native contract for both Albedo entry points."""

import json
from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[2] / "crates/mneme-present/tests/fixtures"
DB_ID = "0000000000000000000000002T"
DIGEST = "a" * 64


def entry(name="lantern", db_id=DB_ID, workspace="project", **grants):
    return {
        "name": name,
        "store": {"id": db_id, "owner": {"db": "notes"}, "active": {"workspace": workspace},
                  "retrieval": {"tags": ["approved"]}},
        "eligible": {"read": True, "context": True, "write": False, "core": False,
                     "recall": False, "record": False, "maintenance": False, **grants},
    }


def selection(*entries, default="lantern"):
    cwd = str(Path.cwd())
    return {"schema": "mneme.config-selection.v1", "digest": DIGEST, "config": {},
            "active": list(entries), "cwd": cwd, "read_default": default,
            "project": {"configured": True, "root": cwd}}


def context():
    return json.loads((FIXTURES / "mixed.context.json").read_bytes())


def reply(owner, result):
    return {"schema": "mneme.config-call.v1", "store": owner["name"], "result": result,
            "selection_digest": DIGEST, "ok": True, "work": {"decoded_bytes": 2048}}
