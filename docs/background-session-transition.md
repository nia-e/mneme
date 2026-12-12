# Background-session state transition

Adopt retained split reader/recording JSON and packet-accounting state explicitly
into `mneme.background-session.v1`. Ordinary compatible updates after adoption
reopen the same format; they do not need this procedure. This transition does not
migrate memory databases or bodies, reset history, or authorize a deployment.

See the [background-state contract](../integrations/codex/README.md#background-state-and-upgrades)
and [adoption helper](../integrations/codex/background_adopt.py).

## Inventory first

Inventory configured and directly retained state roots on every configured
device, not just the current checkout. Record exact runtime, launcher, config and
state locations, schema counts, omitted coverage and known session mappings.
Retained cached hook definitions may still name old bundles. Do not replace
missing service or discovery evidence with an empty inventory.

A hash-named file is not a session ID. Preserve unmapped dormant state until an
actual session ID can be checked against its SHA-256 basename; do not invent IDs,
rename files or reset it. Checkpoint-only roots need no background-state adoption.
Preserve their main lifecycle files, which are outside the adopter's write set.

Record unresolved calls, reservations and in-flight jobs without adding them as
though they were distinct external attempts. An absent PID does not prove that no
write happened. Unknown token usage is telemetry; an unknown write outcome remains
non-replayable. Keep device-specific inventories, candidate IDs and exact cutover
plans in private operator records, not in this reusable guide.

## Per-device cutover sequence

For a multi-device installation, do one device at a time. Start with one quiescent,
mapped session; verify it before expanding to other explicitly selected sessions. There is no need to convert
dormant history merely to install a compatible runtime. An unconverted existing
session remains intact but its background work refuses until explicitly adopted;
new sessions can create the new format normally.

1. **Prepare and authorize the actual change.** Select the new qualified runtime
   artifact and record its manifest/hash, intended launcher changes, affected
   sessions and rollback location. Verify the copied helper set includes
   `background_state.py`, `background_policy.py`, `background_config.py` and
   `background_adopt.py`. Use disposable stores to qualify the actual artifact
   on that host. Source tests or a Mac copy do not establish a Pi/Nix installation.
   This document supplies neither the new artifact identity nor permission to
   change live hooks or services.
2. **Establish quiescence.** Stop new hook work through the separately authorized
   cutover mechanism and retire old workers without assuming a stale PID is safe
   to kill. Check every selected session's reader/worker and old recording locks.
   The adopter acquires these locks and checks worker identity itself; it does not
   stop actors. Early Codex v2 readers stored only a worker PID. For those files
   a live or unverifiable PID blocks adoption, even if it may have been reused.
   Never clear it by hand to make adoption pass. Retained cached entrypoints must
   either route to the new runtime or remain fenced from converted state. Do not
   restart memory owners for this helper-state change.
3. **Preserve the recovery set.** Keep the old runtime, selectors and exact config
   preimages, main lifecycle checkpoints, existing session-activity files and
   private recording evidence. For each session, the adopter will durably back up
   the paired reader JSON, recording JSON and accounting database before
   publication. Its receipt does not back up all host configuration or main state.
4. **Inspect and plan from fresh state.** Use the qualified new helper and the
   exact mapped session ID. Inspect each candidate; preserve and report refusals
   instead of treating them as absence. Sidecars, unknown formats, corruption or
   missing required partners require separate diagnosis, not forced conversion.

   ```sh
   python3 /absolute/new-runtime/lib/background_adopt.py inspect \
     --state-dir /absolute/state/root --source-host codex --session EXACT_ID
   python3 /absolute/new-runtime/lib/background_adopt.py plan \
     --state-dir /absolute/state/root --source-host codex --session EXACT_ID \
     > /absolute/review/EXACT_ID-plan.json
   ```

   `inspect` and `plan` do not contact owners, take writer leases, create state or
   mutate SQLite; read-only SQLite transactions may still take read locks. The
   redirection writes only the requested plan artifact. Review the
   plan's paths, code identity, preimages and workspace evidence. Omit
   `--workspace` unless checking an independently established historical binding.
   Missing workspace evidence remains unbound; supplying today's directory cannot
   authorize an old job. An unprovable old prepared context must not be delivered
   as fresh context. Relevant authority is re-established by normal foreground
   acquisition, not by this conversion.
5. **Apply only the reviewed plan.** After authorization, use a new private receipt
   directory for each selected session:

   ```sh
   python3 /absolute/new-runtime/lib/background_adopt.py apply \
     --plan /absolute/review/EXACT_ID-plan.json \
     --receipt-dir /absolute/rollback/EXACT_ID-adoption-01
   ```

   Apply rechecks source identity and quiescence. A changed preimage means prepare
   and review a new plan, not edit the old receipt. It imports into a detached
   database, makes both old JSON retirement markers durable, then publishes the
   database at the historical `.accounting.sqlite3` path. Locks are cooperative
   Mneme-writer exclusion, not protection against arbitrary same-user file edits.
6. **Verify before resuming.** Require a complete operation receipt and a read-only
   `inspect` result of `current` with the expected store identity. Check retained
   event/call/finality and recording counts against the source interpretation,
   including preserved uncertain effects and unknown records. Check untouched
   main/activity evidence, backed-up bytes and both old-writer fences. Verify the
   installed/cached hook route reaches the new runtime, and validate session-entry
   admission without silently enabling providers. Only then resume authorized
   normal work. A metadata check is not proof of model delivery or SAVE success.

Adoption currently supports Unix mutation. Platform-neutral inspection does not imply Windows apply support.

## Interruption and rollback

Keep the operation directory and any stage exactly as found. Resume a recognized
interrupted operation with its existing receipt directory:

```sh
python3 /absolute/new-runtime/lib/background_adopt.py recover \
  --receipt-dir /absolute/rollback/EXACT_ID-adoption-01
```

Recovery recognizes the published store by its immutable identity and adoption
provenance, not by requiring the mutable database to keep its original hash. It
must not replace legitimate post-adoption writes with the old stage. If recovery
refuses an incomplete or changed stage, preserve it; diagnose first and use a new
reviewed plan/receipt only when the old source still remains intact. Do not delete
the evidence to make a retry pass.

There is no automatic destructive rollback command. Before any post-adoption
work, a separately reviewed rollback can restore the **matching old runtime,
configuration and complete paired state preimages** under quiescence, after
proving nothing new would be lost. After new work, retain the new database and
its history: reconcile or forward-repair first, with explicit disposition of any
new effects. Switching only the binary, restoring only JSON, or restoring only
SQLite is not rollback. The memory database/body pair is not changed here; any
separate memory migration needs its own paired backup and recovery plan.

