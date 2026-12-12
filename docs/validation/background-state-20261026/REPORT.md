# Stable background-session state

Source baseline: `be3fd1240eaade609a1e97078d7288fc9df31a78`, plus the changes
identified in `RESULT.json`. This is implementation and disposable qualification,
**not a live deployment or state migration**.

## Contract

One per-host/session SQLite database owns reader control, source-event identities,
recording jobs, external-call claims and finality. Its independent format is
`mneme.background-session.v1`; the historical `.accounting.sqlite3` pathname is
retained. The old reader/recording JSON paths are durable old-writer fences, not
writable mirrors. Recording transitions and call claims share one commit boundary.

No lifetime, packet or owner/day token/attempt quota remains. Token counts and
session activity are optional observations. Native I/O bytes, prompt/answer sizes,
per-call deadlines/output bounds, concurrency, owner cadence and runnable queues
remain bounded. Unknown usage does not disable later work; unknown **write
outcome** remains non-replayable. Retained unresolved jobs do not occupy runnable
queue capacity. Small finality identities outlive bounded diagnostic receipts.

Durable contracts describe owner, workspace, relevant grants and capture policy;
not executable editions, raw configuration bytes or adapter locators. New model
settings rotate ephemeral model context without resetting history. Native exact
selection digests remain current execution proofs: only foreground acquisition
can refresh them. Background checks cannot silently acquire new authority.
Record-only guidance has a selector-bound recording grant, not a general read
permission. Actual effect targets still require the current catalog identity.

[Operator contract](../../../integrations/codex/README.md#background-state-and-upgrades)
· [Transition guide](../../background-session-transition.md)

## Compatibility matrix

| Retained state | Current helper | Prior `be3fd124` helper |
| --- | --- | --- |
| Absent | Private staged creation; both fences durable before database publication | Its original split-state creation |
| Named legacy Codex v2 / Claude v1 reader, or v3/v2 reader + packet v1 database | Ordinary open refuses; explicit inspected adoption only | Original supported behavior, confirmed by frozen source fixtures |
| Current format with additive fields/defaulted SQL columns | Named updates preserve unknown optional fields and hidden rows | Both reader and recording entrypoints refuse retirement markers |
| Unknown critical payload/version/phase | Retain without execution; independent supported work can proceed | Not a supported input |
| Unknown major store, malformed state, missing partner or unsafe path | Refuse without reset or permissive fallback | No compatibility claim |
| Interrupted fresh creation | Resume only exact empty operation-bound stage or recognized publication state | Retirement markers prevent stale commits once published |
| Interrupted adoption | Explicit exact-receipt recovery; preserve legitimate later writes | Retirement markers prevent stale commits once published |

The compatibility horizon is the checked-in source capsule and its genuine
Codex/Claude fixtures, including direct predecessor readers—not every historical
prototype. Ordinary future same-format updates do not invoke the adopter.

## Validation and evidence boundaries

Final aggregate: **2,378 integration tests run, 2,353 passed and 25 skipped**;
**37 tool/probe tests passed**. No resource warnings remained. The copied native
qualification passed, as did copied-helper adoption of all eight historical
host/case fixtures, including exact backups, recovery and old-writer refusal.

The final aggregate commands and results, source hashes, full touched-path list,
selector dispositions and copied-artifact receipt are recorded beside this report.
The first aggregate run exposed stale JSON fixtures and retained-bundle trust
assumptions. A proposed manifest-only trust fix failed independent review: an old
inventory cannot vouch for new imports in current code. Current trust therefore
still requires the complete current helper inventory; retained old receipts
remain usable for their documented recovery/uninstall paths, not new trust grants
through a mixed-edition bundle. Tests preserve that boundary.

Focused checks cover:

- Transaction rollback, exact event/call replay, late settlement, malformed or
  missing usage, hidden/unresolved rows, additive fields and unknown critical rows.
- Current and historical owner/grant fences, foreground-only native rebinding,
  settings refresh, revoked recording/maintenance, guide-only recording inputs,
  concern writes, and no semantic refresh of attempted/uncertain SAVE intents.
- Private paths/leases, wrong-owner hot journals, WAL-header refusal without
  creating sidecars, no-residue unknown-state refusal and read-only inspection.
- Fresh publication and explicit adoption interruption, deterministic durable
  failpoints, actual subprocess death, matching recovery and genuine old writers.
- Codex/Claude lifecycle, recording, handoff, optional body-free session activity,
  packaging, current and retained installer inventories, hook trust and probes.

Copied-artifact qualification uses the current Python helper inventory with
hash-bound `be3fd124` native binaries (native source is unchanged), a disposable
macOS owner, HTTP initialize/catalog/status/refusal, finite shutdown/lease reopen
and SQLite delivery/control checks. Ready cards are injected at a fixture seam;
this is not paid inference, model-quality evaluation, or live delivery proof.
The separate `copied-adoption.json` receipt exercises the copied helper's real
`inspect/plan/apply/recover` CLI for both hosts and all four historical cases.
Both copied receipts are preserved here; their temporary installations were
removed after verification.

The configured-device inventory was read-only. Its exact local receipts remain
under `target/background-state-20261026/device-inventory/`; they are explicitly
local evidence, not portable artifacts in this report. The private prepared plan,
`docs/evaluation/background-state-20261026/TRANSITION.md`, records exact device
paths, evidence hashes and scope; the source guide contains reusable instructions
only. No new-runtime install, hook/service mutation,
live adoption, history deletion, graph/body migration, or provider call occurred.
Windows native branches and Pi/Nix installation of this new helper edition were
not exercised. A real cutover needs fresh artifact qualification, quiescence,
preimages and its own explicit authorization.

## Change-gate closure

Declared classes: `public-interface`, `capability`, `transport-package`,
`storage-admission`, `storage-publication`, `stale-writer-compatibility`.
The selector and every gate disposition are in `RESULT.json`; the required floor
is `installed_artifact`, met for the copied macOS package only. No live-store or
evaluation claim is made. Native Rust capability/feature matrices are unchanged;
those unrelated matrix reruns are not required for this Python state transition.
Sibling attacks covered both host codecs, foreground/background paths,
recording/recall/maintenance/concerns, current/prior bundles, normal opens,
inspection, adoption/recovery and optional activity. No downstream gate workflow
was introduced. Source and operator docs are ready only with the final aggregate
result; the prepared transition does not mark retained sessions migrated.
