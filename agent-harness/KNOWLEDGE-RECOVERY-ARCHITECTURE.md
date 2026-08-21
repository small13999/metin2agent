# Core Adventuring I Architecture Decision

Status: frozen for this tranche. The exact-source audits are the authority for packet layouts, item semantics, and build inputs. Implementation must not substitute generic Metin2 knowledge.

## Trust boundaries

- The **player** may use only client-visible snapshots, client-visible inventory/point/affect transitions, and normalized static knowledge loaded through the bounded knowledge API.
- The **Observatory** is the only session state tracker. Affects extend that tracker; no action layer or recovery component may create a second state cache.
- The **Lab/verifier** may arrange fixtures and inspect authoritative state only for acceptance. Verifier fields, database identifiers, fixture telemetry, raw packet payloads, and private paths never enter player responses, traces, or knowledge artifacts.
- Exact server/client sources, proto rows, locale text, archives, credentials, and assets remain private. Public code may parse them; generated rich artifacts are private, mode `0600`, and ignored by Git.

## Versioned static knowledge

The private artifact is JSON with `schema_version: 1` and these top-level sections:

- `artifact`: kind, generator version, creation time, artifact digest.
- `provenance`: category and content fingerprints for the exact source tree, port patch, normalized input manifest, active locale, compiler ABI, and effective feature flags. Paths are relative logical identifiers, never host paths.
- `items`: normalized item facts keyed by vnum. Facts include item/subtype, six values, two limits, three applies, raw parser tokens plus parser-decoded bits, stackability, compile-time stack ceiling, and a derived consumable usage class. The parser-token/enum-bit mismatch is preserved explicitly rather than silently renamed.
- `points`: exact numeric point definitions and explicit assignments/sentinels.
- `affect_types` and `affect_bits`: separate exact numeric namespaces.
- `extensions`: versioned empty/schema-only sections for mobs, skills, quests, shops, and navigation. This tranche must not publish mob rows.

The digest is content-addressed over sorted logical input path, byte length, and SHA-256 plus the effective build-feature manifest. Runtime loading rejects unsupported schema versions, malformed records, duplicate keys, digest mismatch, and an artifact whose declared build/source fingerprint does not match the configured runtime fingerprint.

The player-facing knowledge API is bounded and read-only: exact lookup by item vnum, bounded item search by normalized semantic class, exact point lookup, exact affect lookup, and artifact metadata. It returns normalized facts and provenance summaries only. No unbounded dump or raw-record endpoint exists. Missing or mismatched private knowledge is an explicit unavailable state, never a guessed fallback.

## Native affect state and Observatory domain

Exact GC packet layouts are fixed packed ABI values:

- affect add header `126`, 22 bytes: type, apply-on, apply value, flag, duration, SP cost;
- affect remove header `127`, 6 bytes: type and apply-on.

The native bridge stores the client-visible affect collection in `PlayerView`, keyed only by the protocol-expressible `(type, apply_on)` pair. An add inserts or replaces that key; a remove deletes that key. The bridge must not manufacture occurrence identities or claim which private server/database row changed when duplicate server affects collapse onto the same wire key. State clears only on a new session/world lifecycle reset. Map warp does not clear affects. Death behavior is packet-driven: only received removes change the collection. Snapshot JSON contains the six add fields and no database/source identifiers.

Observatory adds an `affects` snapshot/delta domain on the existing revision and cursor stream. Events are `affect_added`, `affect_changed`, `affect_removed`, and lifecycle reset where applicable. Deterministic keys are `(type, apply_on)` within one session. Affect waits and subscriptions use the same bounded history, cursor-expiry rules, session generation, and action-evidence machinery as existing domains.

## Semantic consumable action

A semantic consumable request selects an exact current inventory slot or generation-safe item handle. The action resolves its meaning from the loaded exact knowledge artifact; it never embeds potion vnums.

For an ordinary no-delay HP/SP consumable, success requires both:

1. the selected stack count decreases by exactly one or the item disappears; and
2. the relevant client-visible HP/SP value increases, bounded by max HP/SP.

For an ordinary delayed potion, accepted use requires the same inventory delta plus an increase in the corresponding client-visible `POINT_HP_RECOVERY` or `POINT_SP_RECOVERY` accumulator. Actual HP/SP rises on the subsequent one-second recovery ticks, capped per exact server rules; the result reports bounded follow-up settle evidence separately. Recovery policy waits for real HP/SP progress before deciding whether another use is useful.

The action records Observatory cursors before sending the normal item-use packet and waits for the appropriate paired transitions. Inventory-only change, point-only change, map/session change, stale handle, full resource, death, rejection, or timeout is not success. Consumption without an HP/SP or recovery-point transition is `consumed_without_point`, never success. Ordinary HP/SP potions must not claim an affect transition. Graphical special-effect presentation remains a separate graphical proof dimension.

Exact source exposes no potion-specific wall-clock cooldown. The implementation must not invent one. Delayed potions are constrained by queued-recovery/full-resource server semantics; no-delay potions may be reused as fast as normal packet/action evidence permits. Tests describe this distinction rather than labeling action pacing as a source cooldown.

## Recovery policy and AutoHunt

Recovery policy is a pure bounded decision over a canonical Observatory snapshot plus bounded static knowledge results. Configuration contains HP/SP trigger percentages, deterministic semantic preference order, per-resource reserve floors, maximum uses, maximum elapsed time, no-progress limit, and explicit revive permission. Percentage comparison uses integer cross-multiplication and triggers at equality. A reserve floor is checked before each use; recovery never consumes the final protected count.

The executor uses the existing normal semantic use/revive path under the same control-lease owner as AutoHunt. It re-observes after every action and stops on target reached, resource full, reserve floor, no suitable item, no progress, death/revive result, cancellation, session generation change, map change, elapsed/use bound, or action error. Every result has bounded counters, bounded transition evidence, and an explicit terminal reason.

AutoHunt invokes recovery before attacking and after combat/loot observations. Threshold crossings during a swing or loot phase are handled before another attack/loot action. Recovery remains nested in the same job and lease; it does not start a competing controller. Cancellation and session teardown propagate through the executor. No verifier state is consulted.

## Lab acceptance

Synthetic tests cover schema/parser/runtime rejection and policy boundaries. Live Lab scenarios separately prove private artifact generation/loading, HP and SP use, full-resource rejection, stale handles, delayed/no-delay timing boundaries, reserve floor, exhausted inventory, affect add/remove/expiry/death/map/reconnect lifecycle, AutoHunt recovery, and restart persistence. Each live claim requires both player-visible evidence and verifier-side acceptance; neither side may leak into the other.

## Task ownership

Core implementation is split into inspectable task-agent commits: knowledge generator/schema, knowledge runtime, native affects, Observatory affects, semantic consumables, recovery policy, AutoHunt integration, Lab scenarios, and public MCP integration. Independent protocol and adversarial-policy reviewers own corrective commits. The lead owns this decision, integration, environment operation, evidence review, capability classification, and final push; it does not take over failed implementation streams.
