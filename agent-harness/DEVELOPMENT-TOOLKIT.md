# Development Toolkit and Agent Observatory

This document freezes the shared contracts for the Observatory, player plane, Development Lab, verifier plane, and graphical/reference lane. Root [`AGENTS.md`](../AGENTS.md) is normative.

## Trust architecture

### Player plane

The public MCP starts one authenticated encrypted headless client. Gameplay mutations are semantic intentions implemented by exact ordinary client packets and normal server input handlers. Player policy receives packet-derived state only. No player tool accepts SQL, arbitrary packet bytes, database IDs, GM commands, privileged credentials, or verifier state.

### Agent Observatory

`linux-port/docker/agent-mcp/observatory.py` is transport-independent. It accepts successive packet-derived native views and owns canonical snapshots, typed deltas, bounded event history, cursors, structured conditions, waits, and action evidence. It does not open sockets, read the database, or provision fixtures.

### Development Lab

`agent-harness/lab_control.py` is a host-side privileged entry point. It shares public domain schemas, delta meanings, conditions, semantic action result formats, and mechanical assertions with the player plane. It separately adds disposable fixture setup, infrastructure control, trace allocation, verifier snapshots, evidence writing, and cleanup. Lab commands are never imported or registered by the MCP server.

### Verifier plane

Authoritative server/database snapshots are taken only by the Lab, stored in `verifier-before.json` and `verifier-after.json`, excluded from model context, and labeled `verifier_only`. They may prove persistence, authority, or conservation. They cannot complete a player action.

### Graphical/reference lane

Graphical observation proves rendering and presentation only. Exact r40250 comparison remains an independent evidence dimension. Neither is silently inferred from player packets or verifier state.

## Canonical snapshot schema

Schema version 1 has this envelope:

```json
{
  "schema_version": 1,
  "client_instance_id": "m2c-opaque",
  "session_generation": 1,
  "view_revision": 123,
  "map_generation": 2,
  "captured_at_utc": "2026-08-21T12:34:56.789Z",
  "monotonic_ms": 123456,
  "source": "client_packets",
  "map_identity": {},
  "player": {},
  "inventory": [],
  "equipment": [],
  "ground_items": [],
  "entities": [],
  "domain_provenance": {
    "map_identity": "client_packets",
    "player": "client_packets",
    "inventory": "client_packets",
    "equipment": "client_packets",
    "ground_items": "client_packets",
    "entities": "client_packets"
  }
}
```

`view_revision` is monotonic within a session generation. A regression fails closed as `revision_regressed`. `session_generation` increments for every successful world entry, including reconnect as the same character. `map_generation` changes only from packet-derived map transition evidence. Map-scoped actor and ground-item handles include and validate it. Inventory/equipment handles deliberately do not depend on map generation.

Full state remains available. Domain selection may omit unchanged payloads, but never changes the envelope identity fields or provenance of included domains. Verifier-only fields are not accepted by the snapshot builder.

## Complete client-visible item record

The exact r40250 source establishes a packed three-byte `TItemPos` (`BYTE window_type`, `WORD cell`), 90 default inventory cells, 32 wear cells in the shared inventory/equipment namespace, three signed 32-bit sockets, seven packed attributes (`BYTE type`, signed 16-bit value), and an unsigned-byte count with an exact stack maximum of 200. The supported `TPacketGCItemSet` also carries item flags, anti-flags, and highlight. No database item ID is sent.

Canonical records use semantic windows and normalized cells:

```json
{
  "handle": {
    "window": "inventory",
    "cell": 12,
    "generation": 3,
    "first_seen_revision": 100,
    "view_revision": 105,
    "session_generation": 1,
    "signature": "bounded-visible-signature"
  },
  "vnum": 1234,
  "count": 20,
  "sockets": [0, 0, 0],
  "attributes": [{"type": 1, "value": 1500}],
  "flags": {"item": 0, "anti": 0, "highlight": false},
  "equipped": false,
  "provenance": "client_packets"
}
```

Empty attributes may be retained as seven exact entries in the native record and normalized to the client-visible nonzero entries by the player schema. Socket order and signed widths are preserved.

`equipment` cells are normalized wear-slot offsets `0..31`; their wire positions are the shared namespace cells `90..121`. The native transport alone converts semantic windows/cells to exact wire `TItemPos`. Dragon-soul and belt records must preserve their exact source window/cell but are not assigned ordinary equipment semantics in this tranche.

A cell generation increments whenever the visible identity signature in that normalized window/cell changes or the cell is reused after becoming empty. The signature covers window, cell-independent visible identity fields (`vnum`, sockets, attributes, flags) and current slot lineage; it never contains a database ID. Handle validation requires window, cell, generation, session generation, and visible signature. Stale handles fail before a packet is sent.

A move may be correlated only when source/destination records and the expected transition prove it. When indistinguishable records permit more than one valid correlation, the result is `ambiguous_item_identity`; no global identity is invented.

## Delta contract

Every delta has `schema_version`, `event_id`, `type`, `client_instance_id`, `session_generation`, `from_revision`, `to_revision`, `map_generation`, `observed_at_utc`, `domain`, and a bounded `data` object. Ordering is deterministic: map, player, entities, ground items, inventory, equipment; within a domain by canonical key and event type.

Initial event types:

- `player_point_changed`
- `player_position_changed`
- `map_changed`
- `entity_appeared`
- `entity_disappeared`
- `entity_changed`
- `ground_item_appeared`
- `ground_item_disappeared`
- `ground_item_ownership_changed`
- `inventory_item_added`
- `inventory_item_removed`
- `inventory_item_moved`
- `inventory_count_changed`
- `inventory_socket_changed`
- `inventory_attribute_changed`
- `item_equipped`
- `item_unequipped`
- `yang_changed`

Future affects, skills/cooldowns, quests, scripts/dialogs, shops, exchange, party/guild, and chat extend this vocabulary without changing cursor semantics. They are not implemented in this tranche.

Move correlation is conservative. One unique removed/added pair with the same complete visible record may produce `inventory_item_moved`; ambiguous identical candidates remain explicit additions/removals and action correlation returns `ambiguous_item_identity`. Count, socket, and attribute changes are separate typed events.

## Bounded cursor and change reads

A cursor is a structured value containing schema version, opaque client instance ID, session generation, map generation, and last event ID. It is not executable text.

The Observatory retains a configured bounded `deque`, with finite event and response limits. `changes(cursor, domains, limit)` returns ordered events and the next cursor. Stable errors are:

- `cursor_expired`: requested event precedes retained history;
- `session_changed`: client instance or session generation differs;
- `map_generation_changed`: a caller explicitly requires the cursor's map scope and the map changed;
- `cursor_invalid`: malformed or forward cursor.

No cursor crosses a session silently. A new session starts a new event sequence and invalidates old cursors. Large unchanged domains are not resent.

## Structured conditions and waiters

Conditions are JSON objects with a whitelisted `kind` and kind-specific validated fields. Initial kinds are:

- `item_exists`
- `item_count_changed`
- `item_moved`
- `equipment_slot_changed`
- `ground_item_disappeared`
- `yang_changed`
- `actor_disappeared_or_dead`
- `player_point_threshold`
- `map_generation_changed`
- `no_relevant_state_changed`

No arbitrary Python, SQL, template, JSONPath, or expression evaluator is accepted. `wait_for` uses monotonic time, a finite timeout, finite polling interval, bounded transitions, optional cancellation, and explicit session/map invalidation. It returns the terminal reason, before/after revisions, relevant deltas, next cursor, elapsed time, and final selected state. `no_relevant_state_changed` succeeds only after the requested quiet interval; it is not a fallback for an unproved mutation.

## Semantic item actions

The public surface uses one typed `metin_item_action` tool rather than packet-shaped tools. `operation` is one of `move`, `equip`, `unequip`, `split`, or `merge`. Every request includes a generation-safe handle. Destination and positive quantity are operation-specific. The private native line protocol may expose `move_item` only to the MCP process; it is not an MCP raw-packet capability.

Each action:

1. captures a current Observatory snapshot;
2. validates session, handle generation/signature, source, destination, and quantity;
3. acquires the existing session mutation lease;
4. emits one exact `HEADER_CG_ITEM_MOVE` through the authenticated encrypted client;
5. waits for the required typed packet-derived transition;
6. checks conservation and socket/attribute preservation where applicable; and
7. returns bounded action evidence.

Action evidence contains accepted semantic intent, opaque action ID, before/after revision, relevant deltas, structured completion condition, stable terminal reason, elapsed milliseconds, bounded transitions, and metadata-only packet-summary references when available.

Stable item failure reasons are `item_lost`, `item_replaced`, `source_changed`, `destination_occupied`, `destination_invalid`, `quantity_invalid`, `item_not_equippable`, `equipment_slot_invalid`, `inventory_full`, `incompatible_stack`, `ambiguous_item_identity`, `server_rejected`, `state_not_converged`, `session_changed`, `cancelled`, and `timeout`. A no-op is never success. Equipability that cannot be established from exact client-visible data is conservatively confirmed by the observed equipment transition or returns the server/no-convergence reason; it is never inferred from the database.

## Player observation API

The MCP keeps `metin_state` and adds optional `domains` selected from `player`, `world_actors`, `ground_items`, `inventory`, `equipment`, and `recent_changes`. Full state is the default for compatibility. The response includes a current cursor.

`metin_changes` accepts a structured cursor, optional domain filter, finite limit, and optional map-scope requirement. `metin_wait_for` accepts one whitelisted condition and a bounded timeout. Semantic mutations return their own verified delta so a model need not poll full state for completion.

The same `Observatory` object serves MCP calls, scripted policies, AutoHunt, and item actions. No parallel tracker may create a competing identity or revision convention.

## Development Lab lifecycle

Every Lab scenario follows these sealed phases:

1. `administrative_setup`
2. `player_session_start`
3. `player_actions`
4. `player_session_close`
5. `verifier_checks`
6. `cleanup`

Administrative mutation is allowed only in `administrative_setup` and `cleanup`. Entering `player_actions` seals setup. A later administrative mutation invalidates player evidence unless a new explicit setup phase starts. Every privileged operation records timestamp, phase, operation, fixture namespace, and `administrative_setup` or `verifier_only` provenance.

Fixture operations accept only generated disposable Lab identities and an allowlisted item/character specification. They can create/reset a fixture, set naturally attainable state, position it, clear inventory/equipment, seed exact items/slots/counts/sockets/attributes, intentionally fill inventory, configure deterministic drops, reset Yang/HP/SP, take verifier snapshots, and clean up. Secrets stay in mode-0600 ignored files and never enter manifests or summaries.

## Trace sessions and evidence

A trace session acquires an exclusive host-side lane lease before player actions. Run IDs include UTC time and cryptographic randomness. With the disposable game writer stopped, the Lab rotates or resets its configured bounded server lane, verifies an empty/new file and fresh budget, then starts the writer. It creates a separate fresh client lane and rejects pre-existing content. If readiness or budget fails before gameplay, it repairs the lane and repeats setup automatically.

The trace manifest records run/lane IDs, client instance, hashed character correlation, action IDs, relevant revisions, start/end offsets, event counts, SHA-256 digests, configured limits, reset/truncation detection, and metadata-only packet/dispatch summaries. A lane reset, truncation, mismatched identity, stale prefix, or exhausted budget is a stable failure. Raw trace JSONL remains private and is never copied into the evidence bundle.

Ignored evidence bundles use schema version 1:

```text
agent-harness/runs/<run-id>/
  manifest.json
  setup.json
  player-before.json
  player-after.json
  deltas.jsonl
  actions.jsonl
  assertions.json
  client-trace-summary.json
  server-trace-summary.json
  verifier-before.json
  verifier-after.json
  result.json
```

`result.json` is written once and immutable. Recursive redaction rejects passwords, tokens, cipher material, raw payload fields, database IDs, personal identities, and proprietary source. A summary command reads only finalized structured evidence.

## Mechanical scenario policy

After they pass, one optional graphical checkpoint may observe only sword model absence/presence across equip, unequip, and re-equip plus duplicates, freeze, crash, or presentation drift. If unavailable, record `not_run`.

## Static knowledge, affects, consumables, and recovery

The Core Adventuring I tranche extends the frozen contracts above without
changing them.

**Private static knowledge.** A host-side generator converts owned exact
r40250 extracts into a private mode-0600 JSON artifact (schema version 1)
with normalized item facts keyed by vnum — raw parser tokens preserved beside
parser-decoded bits — exact point definitions, separate affect-type and
affect-bit namespaces, and schema-only extension sections. Provenance carries
content-addressed digests over relative logical input paths, byte lengths,
SHA-256 values, and the effective feature manifest; host paths are screened
out at write time. The runtime loader accepts only an explicitly configured
artifact path with an optional expected fingerprint. Unsupported schema
versions, malformed or duplicate records, digest mismatches, and
fingerprint mismatches are typed unavailable/integrity failures — never a
guessed fallback. The player-facing API is bounded and read-only: exact item
lookup by vnum, bounded search by consumable usage class, exact point and
affect lookup, and metadata; no unbounded dump endpoint exists. Verifier
fields, database identifiers, and private paths never enter the artifact or
any query result.

**Affect observation.** The native client parses the exact GC affect-add
(header 126, 22 bytes) and affect-remove (header 127, 6 bytes) packets into
a PlayerView collection keyed only by the protocol-expressible
`(type, apply_on)` pair: an add inserts or replaces that key, a remove
deletes it, duplicates collapse onto the wire key with no manufactured
occurrence identity, map warps preserve affects, and only a session/world
lifecycle reset clears them. The Observatory extends its single revision and
cursor stream with an `affects` domain emitting `affect_added`,
`affect_changed`, and `affect_removed` events, plus `affect_present` and
`affect_removed` wait conditions under the same bounded-history and
cursor-expiry rules as every other domain.

**Semantic consumable evidence.** A consumable use selects an exact current
slot or generation-safe handle, resolves its meaning exclusively through the
loaded knowledge artifact — usage classes are derived from source item
type/subtype facts, never vnum sets — sends one normal use-item packet, and
succeeds only on the paired transition: stack count minus one (or the slot
empties) plus a rise in HP/SP bounded by max, or in `hp_recovery`/
`sp_recovery` for delayed potions. Delayed results additionally carry bounded
follow-up settle evidence as accumulators reach actual HP/SP on later
recovery ticks. Consumption without the paired transition is
`consumed_without_point`, never success; ordinary potions never claim an
affect transition; no wall-clock cooldown is invented — reuse is paced by
queued-recovery/full-resource semantics and action evidence alone. Stale
handles, full resources, death, rejection, session/map changes, and timeouts
are typed failures.

**Recovery bounds.** Recovery policy is a pure decision over one canonical
snapshot plus bounded knowledge results: inclusive integer
cross-multiplication trigger percentages (firing at equality), deterministic
usage-class preference order, per-resource reserve floors checked before each
use so the final protected count is never consumed, maximum uses, elapsed
time, no-progress limits, and explicit revive permission. The executor
re-observes after every action, runs under AutoHunt's control-lease owner,
propagates cancellation and session teardown, consults no verifier state, and
terminates every run with a reason from a fixed taxonomy (`not_triggered`,
`resources_restored`, `resource_full`, `no_suitable_item`,
`knowledge_unavailable`, `reserve_floor`, revive outcomes, cancellation,
session/map changes, observation/action failures, bound exhaustion).

**Lab scenario matrix.** The tranche's live Lab scenarios follow the sealed
six-phase lifecycle; player-visible evidence completes a player action and
verifier-side acceptance is recorded separately, neither leaking into the
other:

- private artifact generation and loading inside the Lab environment;
- HP consumable use; SP consumable use;
- full-resource rejection;
- stale-handle rejection;
- delayed/no-delay timing boundaries over recovery accumulators;
- reserve-floor protection and exhausted inventory;
- affect add/remove/expiry/death/map-warp/reconnect lifecycle;
- AutoHunt invoking recovery under the shared lease;
- restart persistence of loaded knowledge configuration.

All rows carry a current live-server pass as of run
`consumables-live-20260822T204351Z` (17/17; see
`LIVE-FINDINGS-20260822.md`). Graphical observation and exact r40250
reference-client comparison remain not exercised for the tranche.

**Status.** Generator, runtime, native affect parsing, Observatory domain,
consumable actions, recovery policy/executor, Compose configuration for the
Lab runner, persistence checks, AutoHunt recovery hook-up, and public-MCP
tool exposure are implemented, unit-tested, and now verified by a full live
 seventeen-scenario run. Graphical claims stay `not_run`; no strict-benchmark
eligibility is claimed.
