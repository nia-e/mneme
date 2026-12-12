# Documentation

New to Mneme? Start with [installation and a first session](../README.md).

## Using memory

| Guide | Use it to |
| --- | --- |
| [CLI and MCP](cli-and-mcp.md) | Save notes, recall context, inspect memory and connect an agent |
| [Diagnostics](cli-and-mcp.md#diagnosing-a-failure) | Find the failure detail and distinguish policy, availability and uncertain outcomes |
| [Session activity](cli-and-mcp.md#session-activity) | Inspect best-effort observations of automatic Codex memory work without contacting owners |
| [Memory model](memory-model.md) | Understand notes, episodes, core memory, links and learning |
| [Episodes](episodic-memory.md) | Record events, browse a timeline and correct an account |
| [Touchstones](touchstones.md) | Preserve why something matters and what it referred to |
| [Observatory](observatory.md) | Browse the graph, scenes and touchstones in a terminal |

## Setup and operations

| Guide | Use it to |
| --- | --- |
| [Codex integration](../integrations/codex/README.md) | Set up project recall and optional background recording |
| [Albedo integration](../integrations/albedo/README.md) | Use Mneme as native memory, with session core, prompt recall and explicit tools |
| [Background-state transition](background-session-transition.md) | Prepare explicit adoption of retained worker state without resetting history |
| [Claude Code capture](../integrations/claude/README.md) | Prepare and review optional capture-only hooks; retain external recall/core wiring |
| [Nix client package](nix.md) | Build remote clients and use per-user Home Manager configuration |
| [Declarative configuration](declarative-config.md) | Select existing owners and separate activation, grants and delivery while retaining background instructions |
| [Store discovery](discovery.md) | Load store configuration recursively from a verified seed and inspect its provenance |
| [Remote CLI](remote-cli.md) | Connect to an existing memory server over HTTP or SSH |
| [Memory libraries](memory-libraries.md) | Read across enrolled projects and read-only snapshots |
| [On-use offline caches](../integrations/library/CACHE.md) | Cache verified nodes, bodies and bindings for stores actually read; inspect freshness and recover population |
| [Store separation](store-separation.md) | Keep project, company and personal memory distinct while selecting shared reads |
| [Workshop](../integrations/workshop/README.md) | Configure background work and its operator controls |
| [Maintenance handoff](maintenance-handoff.md) | Release and resume a server's exclusive store lease |
| [Canonical tag migration](tag-normalization.md) | Review and explicitly migrate legacy tag spellings while preserving source proofs |
| [Mindcraft integration](../integrations/mindcraft/README.md) | Connect the optional game adapter |

## Development

See [architecture](architecture.md), [development criteria](../AGENTS.md) and the
optional [review-ledger format](review-ledger-schema.md).

[EBR-Bench preparation](ebr-bench.md) describes the proposed learning comparison;
execution remains blocked on access to the upstream engine and assets.
[Tag stewardship](tag-stewardship.md) covers shared vocabulary, capture-time tags
and guarded background curation, including configuration and recovery boundaries.
[Named store registry](proposals/named-store-registry.md) defines configurable
store purposes and routing, including the implemented limits and validation boundaries.
