# Background-state compatibility fixtures

These are **synthetic states written by real prior code**, not retained user data.
The producer is `be3fd1240eaade609a1e97078d7288fc9df31a78`. Both hosts have four cases:

| Case | Preserved boundary |
| --- | --- |
| `idle` | Confirmed recording receipt, settled calls, high totals and unknown usage |
| `reserved` | Completed receipt, a durable provider reservation and `assessing` job, plus independently queued `observing` work |
| `uncertain_write` | Unresolved SAVE and exact `write_intent`, plus a real SQLite-commit/JSON-publication interruption |
| `legacy_consumed` | Genuine `6983606` reader state imported by the `be3fd` writer; consumed user/end identities remain tombstones despite being represented as unknown usage |

Each case contains `reader.json`, `reader.accounting.sqlite3`, `recording.json` and
`case.json`. Codex uses reader v3 / recording v1; Claude uses reader v2 / recording
v2. Accounting is v1 for both. Claude records retain their real snapshot/Stop/resume
boundary semantics: an observed prefix is not proof of complete turn finality.

## Provenance and limits

`generate.py` extracts the exact Git revision into a temporary directory and runs
its unmodified lifecycle, contracts, `_state`, `_transaction`, SQLite and JSON
writers. Actual prior observers parse synthetic transcripts. Deterministic source
paths/device/inode, clock, boot ID and random tokens are supplied before lifecycle
proofs are computed. Model answers and owner acknowledgements are fake callbacks;
no native service or model is started. The optional activity sink is disabled.

The predecessor generator separately executes actual `6983606` Codex-v2 and
Claude-v1 writers. It does not obtain Claude fixtures by changing a schema label.
`producer-modules.json`, `prior-sources.json` and `manifest.json` bind the sources
and artifacts. JSON and logical SQL rows are deterministic. Physical SQLite bytes
can vary with the SQLite library version; the captured bytes have fixed hashes.

These fixtures establish persistence/compatibility inputs, not installed-host,
provider, discovery, quality or live migration behavior. They intentionally omit
the independent main hook checkpoint and session-activity log. Existing tests
cover those surfaces; an adopter must not treat their absence here as an empty
configured-device inventory.

## Portable old-writer probe

`prior/` contains byte-identical old persistence modules and their required file,
serialization, policy and diagnostic dependencies—not a second runtime install.
`probe.py` imports only this capsule. Unused native/model/source adapters fail if
called. Neither writer, schema validator, lock, SQLite transaction nor publication
method is stubbed. The stronger `allow_stale=True` reader settlement path is tested.

Import `probe.py` with `importlib` to call:

```python
marker = probe.materialize(case_directory, new_disposable_directory)
config = probe.config_for(new_disposable_directory, marker["host"])
session = marker["session"]
```

`materialize` refuses an existing destination and supplies a synthetic-root marker.
Run the actual old writes in a subprocess after any candidate adoption:

```sh
python3 probe.py --root /path/to/materialized-disposable-directory
```

The JSON result gives `success`, `result` and `callback_invoked` for both writers.
Both callbacks must run against an unconverted fixture, and neither may run after
the real adoption fence. Compare payload hashes as well. A database-only fence is
insufficient: the old recording writer never opens the accounting database.

## Regeneration

Use Python 3.10 or later and the named Git objects:

```sh
python3 predecessor/generate.py --output /new/disposable/predecessor-output
python3 generate.py --output /new/disposable/current-output
```

Generators never overwrite an existing output directory. Ordinary integrity and
old-writer tests need neither Git history nor the current implementation. No
private state, credentials or live service are required.
