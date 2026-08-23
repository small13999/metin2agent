# Agent Engineering Doctrine

This file is normative for every coding agent working in this repository. It applies to Sol, ox-alpha, Codex, and future agents.

## Core rule: build the observatory while building the interface

A gameplay domain is incomplete unless it ships with all of the following:

1. a complete client-visible state model with explicit provenance;
2. stable generation- and revision-safe handles;
3. semantic player actions using the authenticated encrypted client and normal server input handlers;
4. deterministic disposable fixtures;
5. mechanical transition assertions;
6. run-scoped trace and evidence collection;
7. verifier-only persistence or authority checks where useful;
8. a stable failure taxonomy;
9. source-independent regression tests;
10. live integration scenarios; and
11. graphical checks only for presentation that structured state cannot prove.

A sent packet, accepted server input, database mutation, or plausible visual impression is not proof that a player action completed. Completion requires the expected client-visible transition. Verifier state may independently prove persistence or server authority, but it cannot complete a player action.

## Planes and trust boundaries

### Player plane

The public MCP exposes semantic player intentions and packet-derived client-visible state. Every gameplay mutation travels through the authenticated encrypted headless client and normal game-server input handlers. Player policy consumes only client-visible state.

The player MCP must never expose SQL, arbitrary packet sending, database identifiers, GM commands, direct state setters, server combat calls, privileged credentials, or verifier telemetry.

### Agent Observatory

The Observatory is transport-independent. It consumes one authenticated client's packet-derived state and emits canonical snapshots, deterministic typed deltas, bounded event cursors, structured conditions, wait results, and action evidence. Session and map generations are explicit. Revisions are monotonic within a session. Cursors and handles fail closed when their generation is stale.

All domains declare provenance. Verifier-only state never enters a player snapshot. Event histories and action transitions are bounded; no feature may introduce unbounded memory growth.

### Development Lab

The player MCP is a subset of the Development Lab only at the domain-model and semantic-action levels. The Lab is a separate host-side privileged process. It may provision disposable fixtures, prepare naturally attainable character state, position fixtures, seed items and deterministic drops, restart infrastructure, rotate traces, take authoritative verifier snapshots, assert outcomes, and clean up.

Lab transports, credentials, and network access are separate from the player plane. Lab operations are absent from MCP `tools/list`, unavailable to benchmark models, and logged as `administrative_setup` or `verifier_only`. They never count as gameplay evidence. Once a scenario enters `player_actions`, administrative mutation is sealed; a later Lab mutation invalidates that phase unless the scenario explicitly starts a new setup phase.

### Verifier plane

Verifier snapshots are authoritative, separately stored, and excluded from model context. Use them for persistence, conservation, and authority checks. Never use verifier-only facts to choose a player action or declare its client-visible completion.

### Graphical/reference lane

Use graphical or exact-reference evidence as a separate evidence dimension. Ordinary engineering does not require exact-reference comparison. Human observation is appropriate only for presentation that structured state cannot prove.

## In-game testing
When testing something in-game using real characters, always prefer to test in the starting map, starting area of Jinno (Blue kingdom) unless the experiments warrant otherwise
(higher level tests on different maps, etc)

## Human verification policy

Do not ask a human to verify inventory counts, item movement, equipment cells, Yang changes, ground-item appearance or disappearance, target death when packet state proves it, HP/SP/EXP changes, parsed affects or cooldowns, parsed quest counters, parsed dialog choices, parsed shop contents or prices, action cancellation or terminal reasons, or collision legality when exact static collision data proves it.

Human graphical verification is appropriate for animations, model or equipment rendering, UI controls and layout, visible dialog presentation, camera behavior, particles and effects, visual disappearance or reappearance, and graphical-client crashes, freezes, duplicates, or presentation drift.

Mechanical evidence comes first. A human checkpoint must be short and bounded and may be requested only after automated assertions pass. Human unavailability leaves the graphical result `not_run`; it does not block player-state or action implementation.

## Observation and identity invariants

- Snapshot source, client instance, session generation, map generation, revision, and capture time are explicit.
- An event cursor never crosses a session generation silently.
- Map-scoped handles invalidate on map changes.
- Inventory handles are independent of map generation when client state supports that.
- Never invent a globally unique item identity the client does not receive.
- Item handles use client-visible window, cell, cell generation, session generation, and visible signature. Stale or ambiguous handles fail closed.
- No database item ID, owner database ID, hidden server flag, raw secret, cipher material, or verifier-only field enters public state or evidence supplied to a player model.

## Semantic action invariants

A semantic mutation validates the latest client-visible handle and arguments, emits the exact normal client packet, waits for a typed client-visible transition, and returns bounded evidence: accepted intent, action ID, before and after revisions, relevant typed deltas, completion condition, terminal reason, elapsed time, and packet-summary references when available.

Do not duplicate action paths inside automation, shops, or later domains. Reuse the semantic action. Do not silently fall back to raw packets, privileged mutation, unsafe identity assumptions, or success without evidence.

## Fixtures, traces, and evidence

Every live scenario has explicit phases:

1. `administrative_setup`;
2. `player_session_start`;
3. `player_actions`;
4. `player_session_close`;
5. `verifier_checks`;
6. `cleanup`.

Before gameplay, allocate fresh bounded client and server trace lanes. Record run correlation, offsets, digests, resets, and truncation. Reject stale history. If a disposable lane is exhausted before gameplay, rotate or reset it and rerun setup rather than accepting missing evidence.

Evidence bundles contain summaries and structured state, never passwords, personal identities, raw packet payloads, cipher material, proprietary source, raw traces, database volumes, or fixture credentials.

## Failure-remediation rule

A failed prerequisite, unsuitable fixture, missing trace, stale global trace budget, absent test item, full inventory, or first unsuccessful live run is not an acceptable endpoint when this repository can remediate it. Classify the failure as an implementation, fixture, environment, trace, or expectation defect; patch or reconfigure the correct layer; run the smallest relevant test; rerun the exact live scenario; preserve failed evidence; and repeat in the same turn.

Use `blocked` or `not_exercised` when a prerequisite was not exercised. Never convert missing mechanical evidence into a human-verification request.

## Source and protocol discipline

The owned exact r40250 client and server source is authoritative for packet layouts, feature flags, window enums, sizes, and validation paths. Record source paths and fingerprints, not proprietary source. Never guess packet fields or generic Metin2 layouts. Update the source-generated protocol manifest when supporting a packet.

## Subagent-first lead orchestration

Lead work is subagent-first. Sol defaults to architecture, decomposition, review, integration, environment, and evidence. Task agents own implementation and tests. Sol decomposes the work itself, hands every task agent a complete self-contained slice with its requirements, frozen interfaces, and acceptance criteria, and does not substitute generic planning for that decomposition.

A failed task triggers a focused revision to the same agent first; if the workstream still fails, Sol narrows the remaining scope into a recovery task. Sol does not take over whole failed workstreams.

Core work receives an independent subagent review before integration. Task outputs arrive as inspectable commits or isolated diffs, and stay untrusted until reviewed like any other subagent output.

Final reports include authorship and delegation metrics. Non-documentation implementation and test lines must be at least 80% ox/task-agent-authored; Sol contributes no more than 20% of those lines and no more than 500 such lines. Every major effort includes at least six accepted write tasks and at least two accepted review or test tasks. Task-agent authorship is preserved: Sol touches delegated code only to integrate it or to apply the revision and recovery path above.

## Agent operating rules

- Read this file once before work.
- Keep assigned scope narrow. Respect frozen shared interfaces.
- Do not push, force-push, rewrite history, modify personal accounts, or decide capability claims unless the lead explicitly assigns release integration.
- Do not modify or stage `.omp/` or `linux-port/docker/agent-mcp/soak_runner_tmp.py`.
- Do not commit fixture credentials, personal identities, private navigation artifacts, generated evidence, raw traces, database volumes, or proprietary source/assets.
- Reuse repository patterns. Do not add a second convention beside an existing one.
- Treat subagent output as untrusted until the lead reviews the diff and reruns relevant checks.
- Reject invented packet fields, privileged-state leakage, weakened generation checks, duplicated action paths, evidence-free pass results, and unsafe fallbacks.
- Capability claims must remain conservative and machine-validated.
