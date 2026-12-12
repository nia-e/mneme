# Architecture and development

Use this reference to find the code responsible for a change and choose its
checks. For installation and everyday commands, start with the
[README](../README.md). [AGENTS.md](../AGENTS.md) gives the project design criteria.

The table describes responsibility boundaries, not a requirement to create a
crate for every operation.

| Owner | Responsibility |
| --- | --- |
| `mneme-core` | Domain types, validation and ports; no database/model/transport I/O |
| `mneme-engine` | Retrieval, graph and learning policy |
| `mneme-app` | Shared save, context and other application workflows |
| `mneme-present` | Pure bounded response/context composition |
| `mneme-walk` | Constrained read-only traversal and receipt-facing state |
| `mneme-cozo`, `mneme-body`, `mneme-embed` | Persistence, body and inference adapters |
| `mneme-store-path` | Shared persistent-path/selector and lease infrastructure |
| `mneme-config`, `mneme-store-client` | Workspace selection and grants; configured routing, owner identity, operation budgets and source-qualified cache reads |
| `mneme-library`, `mneme-mcp-client` | Explicit multi-owner read coordination and remote client transport |
| `mnemed`, `mneme-mcp`, `mneme-tui` | CLI, MCP and interactive presentation |
| `integrations/codex`, `integrations/albedo`, `integrations/workshop` | Harness hooks, native Albedo memory and tools, librarian orchestration and workshop lifecycle |
| `mneme-eval`, `mneme-vsa` | Evaluation and isolated projection research |

The key constraint is semantic ownership: frontends must not independently
reconstruct the same operation. A module extraction should remove a responsibility
from its old owner, not merely hide a dependency cycle in another file.

## Where a configured read goes

The CLI and configured MCP router select a workspace through `mneme-config`
and use `mneme-store-client` to reach the existing owner. The selection digest
binds routing and grants. The database ID identifies the intended store. The
owner's filesystem lease excludes another local writer. None of those proves
that a second machine has stopped writing to an older copy. Moving authority
requires [fencing the previous owner](maintenance-handoff.md), not just changing
an endpoint.

An adapter that cannot carry a replica's exact source through to its consumer
must request the canonical owner. Similarly, a short-lived bridge call owns
its transport session, not the database: close that session within its budget,
without releasing the store or displacing a long-lived peer.

## Internal contracts and where to find them

Checked values establish local facts, not permanent authority. A valid request
does not prove that its owner is still selected, a lease is still held, or an
observed row is still current. Keep those checks at admission and commit.

| Contract | Owner |
| --- | --- |
| Provenance and capture replay proof | `mneme-core/src/provenance.rs` |
| Complete semantic/episode node construction and invariant-preserving mutation | `Node` in `mneme-core/src/lib.rs`, with episode rules in `episode.rs` |
| Snapshot wire formats and explicit predecessor codecs | `mneme-cozo/src/snapshot.rs`; backend callers retain strict-import versus repair-load policy |
| Catalog, generation marker and tag-policy combinations | Private `SchemaTarget` in `mneme-cozo/src/cozo_store/creation.rs` |
| Workspace evidence versus store-selection policy | `mneme-config/src/workspace.rs` and `selection.rs` |
| Retrieval policy identity and receipt-feedback row staging | `mneme-engine/src/retrieval_policy.rs` and `feedback.rs` |
| Context discovery and independent scene/touchstone composers | `mneme-app/src/context/`; `context.rs` owns the frozen window and orchestration |
| Card payloads and query envelopes | `mneme-present/src/cards.rs` and `query.rs`; the packer retains aggregate checks |
| Shared QUERY hit projection | `mneme-app/src/query.rs`; frontends still own body acquisition and budgets |
| Live versus snapshot catalog sources | `mneme-library/src/catalog_source.rs`; catalog metadata is not remote identity proof |
| Complete startup and admitted operation choices | MCP `startup.rs`, `capability.rs` and `main.rs`; CLI `remote_commands/request.rs` |

Construct a node in its final kind. Constructors and checked setters preserve
representational validity; adapters separately enforce immutable persisted
editions and transactional guards. Historical tag spellings remain representable
for explicit migration, without becoming valid new writes. Similarly, a capture
replay proof binds the original request bytes; it is not permission to replay
against any owner or epoch.

Prefer a small private enum when fields describe mutually exclusive states. Use a
shared generic only when actual consumers share its semantics: feedback's
`CachedRow<T>` pairs an original node/edge snapshot with its optional replacement,
but deliberately cannot create a missing row. There is no general typestate or
transaction framework around these operations.

## Diagnostics

Say what failed, then give the next useful action. Include the affected path or
operation when it helps; omit implementation stages and repeated safety boilerplate
from the headline. Report a failure once, not as both a complete receipt and a
second generic error.

Keep consequential distinctions: blocked is not unreachable, unavailable is not
empty, and an unknown write outcome is not a failed write. Preserve partial setup
and recovery information. Short summaries need accessible, bounded detail—not a
discarded cause. Config diagnostics may identify a location without echoing values.

Use existing typed reason codes for machine decisions. Add descriptive codes at
their source when a consumer needs them; do not classify rendered prose or build a
numeric catalogue for its own sake. Human wording can improve without changing
the meaning of a code or an existing JSON receipt.

## Backends and stored generations

Default native builds use the vendored **mnestic** fork of Cozo with SQLite/HNSW,
and fastembed with BGE-base embeddings. See the
[vendoring record](../vendor/mnestic/MNEME-VENDORING.md). No-default-feature
builds use a JSON-snapshot reference backend and lexical embedder; useful for
mechanism tests, not evidence of semantic retrieval quality.

Ordinary opens refuse supported predecessor generations rather than mutating or
guessing. Current stores use the `touchstones-v1` catalog with the canonical-tag
policy marker; current JSON snapshots use `mneme.store-export.v6`.
`single-graph-upgrade` builds detached successors through the named
`single-graph-v1`, `concern-v1`, `episode-context-v2` and `touchstones-v1` steps;
see the [migration contract](episodic-memory.md#existing-persistent-stores).
The separate [tag-format migration](tag-normalization.md) advances the tag policy
without rewriting historical submission proofs.
Inventory configured and retained stores before retiring migration support.
A current source format does not prove an existing store was migrated.

## Hot and cold paths

Retrieval composes embedding, sparse/dense candidates, optional graph expansion,
packing and optional reranking. Reads do not checkpoint, reinforce or create
co-retrieval edges, and traversal has no per-node model call. Typed coverage
separates retrieval partiality from final presentation omissions.

Whole-graph decay, pruning, community detection and reconciliation are explicit
maintenance work (the cold path), not side effects of retrieval. They require
`ColdPath` authority. The optional model-backed librarian
runs outside the native engine; its existence does not make native retrieval
model-generated, nor make the complete integration inference-free.

Resource accounting must include physical backend work and repeated calls, not
just returned nodes. The [memory-model reference](memory-model.md)
records public bounds; a task-wide context lease is not implemented.

In particular, `Memory::core` obtains the exact active semantic core set by scanning
the graph. Limiting the rendered cards does not make this a bounded index read.
A prefix of the tag sampling index cannot establish either the exact total or
the canonical ID order. Keep the whole-store gate; a startup reader can use
the [typed cooldown hint](cli-and-mcp.md#core-and-the-whole-store-cooldown)
without classifying an error message or weakening admission.

## Background session state

The background worker's durable contract is its work, not its software edition.
One per-session SQLite store owns reader control, source cursors, queued recording
jobs, call claims and replay/finality identities. Recording phase changes and
provider claims share a transaction; provider and owner I/O happens outside it.
Uncertain writes retain their original requests and are not automatically replayed.
Optional usage and diagnostic history do not admit or disable work.

The serialized format and payload versions evolve independently of Mneme releases.
Compatible writers preserve unknown optional fields and update known records;
unrecognized critical records remain untouched and unexecuted. Exact native
selection snapshots are short-lived execution proofs, not session identities.
Foreground rebinding may refresh those proofs without rewriting a job's historical
evidence; the relevant owner, permission and policy still govern each effect.

Existing split state is adopted explicitly with exact preimages and old-writer
fences. Normal opens do not guess that missing, unknown or interrupted state is
empty. See the [operator contract](../integrations/codex/README.md#background-state-and-upgrades).

## TODO: move shared hook machinery into Rust

Deferred, not implemented (2026-10-25). Python currently hosts more than harness
glue: startup/core composition, background readers, recording jobs and durable
accounting. Reduce the interpreter dependency by moving coherent responsibilities
behind the existing native application workflows, not by rewriting everything at
once or duplicating policy in a new frontend.

- **First:** a native passive startup/core hook entrypoint. Reuse `mneme-config`,
  `mneme-app`, `mneme-present` and owner clients; preserve bounded event admission,
  selected-owner scope, partial/unavailable coverage and nonfatal hook failures.
  Acceptance: ordinary startup/core delivery works without Python, with equivalent
  Codex/Claude adapter behavior and no inference, extra store writer or fallback.
- **Then:** migrate shared reader/recorder lifecycle and accounting as one owned
  responsibility, leaving host event/transcript codecs as thin adapters. Inventory
  current installations first; preserve job identities, replay receipts, pending
  work and uncertain-write state. Replacing executable tooling
  must not reset them or introduce spending-policy gates. Validate interruption, restart and recovery before
  retiring the Python implementation or any required old-format readers.

Until then, default interpreter/tool selection should remain dynamic through
`PATH`, with explicit operator selectors supported. This TODO authorizes no live
deployment or state migration.

## TODO: make reduced-build capabilities visible

Deferred, not implemented (2026-10-25). Feature-reduced binaries must clearly
communicate missing capabilities before an operator tries to use them. A remote
client without local storage support must not look like the complete CLI and
reveal the distinction only when `init` refuses.

- Show relevant omissions in top-level help, affected command help, and
  version/build information; distinguish compiled support from runtime policy.
- Mark unavailable commands clearly (or omit them with an explicit capability
  summary), explaining how to obtain a build that supports the operation.
- Keep CLI affordances, machine-readable build metadata and applicable MCP
  catalogs consistent with the actual artifact. Test reduced and full builds;
  package checks must exercise promised behavior, not merely match help text.

## Checks

Start with focused checks for the touched owners, for example:

```sh
cargo fmt --all -- --check
cargo test -p mneme-core
cargo test -p mneme-app
cargo run -p mnemed -- demo
```

Use `cargo test --workspace` for broad Rust integration coverage when warranted;
select relevant feature variants and Python integration suites for the changed
boundary. Read the [change-gates skill](../.agents/skills/mneme-change-gates/SKILL.md)
for CLI/MCP, capability, transport, storage or compatibility changes. Passing
workspace tests does not qualify an installed runtime or a live migration.

Workspace defaults do not enable the engine crate's own `cozo` test configuration.
For engine/adapter changes, also run `cargo test -p mneme-engine -p mneme-cozo
--features cozo`. Frontend changes may need both `--no-default-features` and
`--no-default-features --features cozo,http` on `mnemed` and `mneme-mcp`.

Synthetic mechanism checks and workload-quality evidence answer different
questions. No benchmark campaign is a default refactor gate.
