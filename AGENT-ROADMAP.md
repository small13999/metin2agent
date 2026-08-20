# Metin2 Agent Platform Roadmap

This document is the review entry point for turning the r40250 Linux server and
headless protocol client into a playable agent interface. It records what exists,
what is still missing, and the constraints that future designs must preserve. It
is not an implementation plan; architecture and sequencing should be reviewed
before the next feature tranche begins.

## Product goal

An agent should be able to play Metin2 over a semantic, bounded interface without
receiving privileged game state or bypassing normal player rules. A human using
the matching graphical client and an agent using the headless client must reach
the same authoritative server handlers for gameplay mutations.

A minimally playable interface needs more than combat. An agent must be able to:

- understand its client-visible character, world, inventory, quests, and social
  context;
- choose a bounded objective and execute it for a requested duration;
- fight, recover, loot, navigate, manage equipment, and use skills;
- interact with NPCs and player-facing menus;
- complete quests and collect their rewards;
- trade and communicate with humans and other agents; and
- consult complete, version-specific static game knowledge without treating
  privileged live state as knowledge.

## Non-negotiable architecture rules

1. **Player-equivalent mutations only.** Movement, combat, items, shops, quests,
   chat, and trading must enter through authenticated client protocol paths and
   normal server validation. Database writes and server internals are permitted
   only for isolated fixture provisioning and administration, never as agent
   gameplay actions.
2. **Client-visible observations only.** Player agents may observe only state a
   normal client receives. Server telemetry may measure experiments, but it is a
   separate read-only plane and is never exposed as player perception.
3. **Semantic tools, not packet tools.** Public APIs express intentions such as
   `attack_until`, `use_skill`, `buy_item`, or `accept_quest`. Raw packet senders,
   SQL execution, position setters, and server combat calls are not public tools.
4. **Bound every autonomous action.** Duration, target set, area, resource floors,
   error limits, cancellation, and finish behavior must be explicit.
5. **Humans remain first-class players.** Server-side features should preserve
   compatibility with the matching graphical client. Agent-only behavior must be
   clearly isolated and must not create an economy advantage unavailable to
   humans.
6. **Exact r40250 behavior is authoritative.** Static data and client behavior are
   versioned against the owned server/client source and server files. Generic
   Metin2 wiki claims are leads, not ground truth.

See [METIN2-AGENT-PLATFORM-RECOMMENDATION.md](METIN2-AGENT-PLATFORM-RECOMMENDATION.md)
for the original architecture analysis.

## Current working baseline

The current implementation is an authenticated native headless client behind an
MCP semantic control plane. It has no database credentials and gameplay traffic
uses the encrypted Metin2 protocol.

The machine-readable source of current claims is
[`agent-harness/capabilities.json`](agent-harness/capabilities.json). Its
dimensions are intentionally independent per scenario: implementation, unit
tests, live server dispatch, graphical observation, and exact r40250
reference-client comparison. Unarmed, sword, mounted, multi-victim, push,
foot/mounted AutoHunt, pickup, revival, and soak evidence cannot imply one
another. No scenario is currently strict-benchmark eligible.

Implemented and exercised in public tests:

- authentication, character selection, world entry, and packet-derived
  `PlayerView`;
- client-visible player points, position, inventory, visible actors, ground
  items, actor generations, and map-generation invalidation;
- bounded movement and stop, target selection, revival, item use, pickup, foot
  and mounted normal warrior melee; and
- bounded AutoHunt composition with cancellation and stop conditions.

The 2026-08-19/20 findings now separate historical evidence from current
foundation-branch evidence. Current automatic evidence passes foot/mounted
combat and AutoHunt, multi-victim resolution, push synchronization,
packet-derived revival, and a five-minute soak. Current graphical evidence
passes sword and mounted attacks, but fails obstacle-aware movement and visible
revival. Pickup was attempted but not demonstrated because no target died and
no owned drop appeared. Exact reference-client comparison was not run.

Important qualifications: bounded direct movement currently has no map collision
or pathfinding model and was observed crossing the spawn-bridge side and
river-bank barriers. AutoHunt target policy can select blue wolves for a level-1
fixture. AutoHunt's optional ownership-aware looting is not a finished loot
system: loot policy, inventory pressure, prioritization, and sustained live
validation remain open.

## Missing product capabilities

### 1. Agent-grade AutoHunt

The controller has the necessary bounded-job shape, but the public contract and
policies need refinement:

- ergonomic selection of duration, kill count, area, mob races/names/levels,
  priority, exclusions, and pack behavior;
- explicit stop policies for HP, SP, consumables, inventory space, equipment
  durability if applicable, repeated failures, no targets, death, map changes,
  and external cancellation;
- first-class loot filters by item identity/category/value, ownership, distance,
  detour budget, inventory capacity, and pickup priority;
- clear finish policies: stop in place, return to anchor, return to town, or hand
  control back immediately;
- status designed for agents: current objective, target, phase, counters,
  resources, recent failures, next policy transition, and stable stop reason;
- reconnect/session-loss behavior that never silently resumes an old job;
- sustained live tests covering moving packs, drops, full inventory, contention,
  death/revival, cancellation, and map transitions; and
- separation between reusable AutoHunt policy and one-off live test runners.

### 2. Complete combat policy

Basic foot and mounted melee attacks work. A playable combat layer still needs:

- **Metin stones:** classify them as attackable objectives, approach once, stand
  in range, maintain target lock, and repeatedly attack until destroyed or a
  stop condition fires;
- **active skills:** source-derived targeting, range, resource costs, cooldowns,
  cast/motion timing, affects, interruption, weapon/class restrictions, and
  server-visible completion evidence;
- **persistent and toggle skills:** activate, observe whether the affect is up,
  refresh only when legal, and handle death, map changes, equipment changes, and
  expiration;
- **passive skills:** expose learned levels and their static effects to policy and
  knowledge queries without pretending they are active actions;
- **skill policies:** for example, a Body Warrior activates Aura of the Sword,
  hunts while its affect is active, finishes the current pack when it expires,
  safely recasts, and resumes;
- **potions and recovery:** configurable HP/SP thresholds, potion choice and
  reserve, cooldown handling, out-of-potions behavior, and interaction with
  skill resource policy;
- equipment/ammunition requirements and deliberate weapon switching where the
  normal client supports it; and
- broader class, weapon, mounted, ranged, and area-of-effect support derived from
  exact client motion and skill data.

### 3. Versioned Metin2 knowledge base

Agents need complete static game information as a queryable reference, not a
large prompt and not privileged live telemetry. It should cover:

- damage, defense, hit, critical, piercing, resistance, elemental, experience,
  drop, movement, attack-speed, and resource formulas;
- every point, bonus, resistance, immunity, affect, and stacking/limit rule;
- classes, stat growth, skills, skill levels, books, cooldowns, costs, durations,
  restrictions, and effects;
- items, sockets, stones, bonuses, adders/switchers, equipment slots, shops,
  prices, drops, refine recipes, failure outcomes, and upgrade paths;
- monsters, Metin stones, bosses, levels, maps, spawn context, drops, and
  resistances where the exact server files expose them;
- quests, prerequisites, branches, objectives, rewards, cooldowns, and repeat
  rules; and
- NPCs, maps, coordinates, travel links, crafting/refining services, and shop
  inventories.

Recommended shape:

- normalized, machine-readable records with stable IDs and source provenance;
- concise generated human-readable pages for review;
- semantic query tools such as item lookup, refine path, skill details, monster
  lookup, quest lookup, and formula explanation;
- explicit distinction between static facts, client-visible live state, and
  uncertain community knowledge; and
- a version/locale hash so agents cannot unknowingly use information from a
  different Metin2 revision.

The owned r40250 server source, matching client source, locale tables, item/mob
prototypes, quest scripts, motion scripts, and refine/shop tables should be the
primary sources. Public wikis can fill documentation gaps only when marked and
cross-checked.

### 4. Inventory and equipment management

Current observation and item use are insufficient for normal progression:

- move, split, stack, drop, destroy, equip, unequip, and swap items;
- expose sockets, attributes, flags, wear slots, limits, timers, and bound state;
- select legal consumables and equipment by policy;
- handle full inventory before looting, buying, quest rewards, or refining;
- compare equipment using static knowledge plus current build goals; and
- manage yang and resource budgets without privileged inventory mutation.

### 5. NPCs and player-facing menus

The headless client must model the same interaction state a normal client sees:

- discover and select a visible NPC, approach, click/interact, and identify the
  opened dialog or service;
- read and select chat/dialog options with stable IDs and visible text;
- open NPC shops; inspect stock and prices; buy and sell quantities safely;
- use the blacksmith and other refine/crafting services, including material,
  yang, success chance, confirmation, and visible result handling;
- use blessing scrolls, bonus adders, bonus switchers, socket items, and similar
  item workflows through their normal packet/menu paths; and
- cancel or recover from stale dialogs, range changes, missing materials, and
  server rejection.

### 6. Quests

A playable quest interface needs both observation and controlled dialog actions:

- list visible quest letters, active quests, objectives, counters, timers, and
  completion state;
- open quest letters and NPC dialogs, return structured visible text/options,
  and select an option;
- represent branching choices without having an LLM scrape opaque packet bytes;
- track client-visible progress events and distinguish ready-to-turn-in from
  completed;
- claim rewards, including reward choices and inventory-space checks; and
- connect every quest to the versioned static knowledge record while treating
  live progress as client state.

### 7. Navigation and world interaction

Point-to-point bounded movement works, but general play also requires:

- optional client-static map identity resolution from runner-supplied exact
  client map data (unknown or ambiguous coordinates fail closed), while native
  packet warp handling supplies map-generation invalidation;
- collision-aware local navigation and recovery from blocked motion;
- routes between maps through portals, NPC transport, and teleport items;
- safe return-to-town and respawn policies;
- interaction ranges for NPCs, drops, portals, ranged combat, and objectives; and
- bounded exploration that never relies on server-only spawn or path data.

Static map and NPC knowledge may propose routes; current client-visible state must
validate every action.

### 8. Trading and an offline marketplace

Normal private shops require an online player to remain a shop. That is a poor
fit for autonomous agents and large economy experiments. A replacement is likely
the largest product feature.

Required behavior:

- list an item at a chosen price and quantity;
- cancel a listing and retrieve unsold items/proceeds;
- query listings by exact item state, attributes, sockets, seller, price, and age;
- buy atomically with authoritative yang/item transfer and capacity checks;
- preserve listing and transaction history for audit and economy analysis; and
- expose equivalent participation to human graphical clients.

Architecture decision still required:

1. **Server-authoritative offline shop with graphical-client UI and MCP tools.**
   Best parity and long-term product shape; highest server/client development and
   migration cost.
2. **Server-authoritative marketplace with web UI for humans and MCP for agents.**
   Lower client modification cost while keeping human access; introduces a
   second player-facing surface and authentication/security work.
3. **Agent-only marketplace.** Fastest, but creates an economy capability normal
   players do not have and conflicts with the parity goal. Use only for a clearly
   isolated experiment, not as the default design.

Before designing a new system, survey existing r40250 offline-shop
implementations. Review source availability, license, protocol/database changes,
duplication exploits, item serialization, concurrency guarantees, and graphical
client compatibility. Do not copy closed or ambiguously licensed code into the
public repository.

Direct player-to-player exchange, party, guild, warehouse, and safebox workflows
are also missing and should be considered separately from the global marketplace.

### 9. Messaging and social interaction

Agents need normal social channels rather than an out-of-band coordination
shortcut:

- send and receive private messages;
- send and observe local chat;
- send and observe global/shout chat under normal level/cooldown rules;
- structured sender, channel, timestamp, delivery/failure, and bounded history;
- block/ignore and abuse-rate policies appropriate for autonomous users; and
- later, party and guild chat once those systems are represented.

Agent orchestration may have private infrastructure control messages, but those
must never masquerade as in-game communication.

### 10. Reliability, conformance, and multi-agent operation

A feature-complete API is not playable if sessions and observations drift:

- reconnect and login failure classification, duplicate-login handling, stale
  actor/item generation rejection, and idempotent cancellation;
- complete packet coverage for every added domain, fail-closed framing, and
  explicit unsupported states;
- replayable action and observation traces with secret redaction;
- reference-client versus headless-client conformance scenarios for combat,
  shops, quests, skills, chat, and trading;
- multiple isolated concurrent sessions with account leases and resource limits;
- rate limits and scheduling so many agents do not overload one core;
- stable MCP schemas, compatibility/version negotiation, and documented error
  taxonomy; and
- economy telemetry kept physically and logically separate from agent tools.

## Suggested review milestones

These are capability boundaries for architecture review, not a committed delivery
order:

1. **Core adventuring:** navigation, inventory/equipment, potions, production
   looting, Metin stones, and a polished bounded AutoHunt contract.
2. **Character builds:** active/passive/toggle skills plus the static knowledge
   service required to choose and explain policies.
3. **World progression:** NPC dialogs, shops, refining/item modification, quests,
   and rewards.
4. **Social economy:** chat, direct exchange, party/guild basics, then the chosen
   offline-marketplace architecture.
5. **Scale:** multi-session orchestration, conformance pools, soak tests, economy
   telemetry, and operational hardening.

Each milestone should define live graphical-client evidence, packet-derived
completion evidence, cancellation behavior, failure taxonomy, and a bounded
multi-agent scenario before implementation starts.

The next tranche is **Inventory and Equipment Foundation**. Graphical checks in
that tranche must run one bounded scenario at a time, with structured observer
feedback recorded before the next scenario starts.

## Questions for architecture review

- Is the current split between native protocol driver, semantic action layer,
  AutoHunt job controller, MCP schema, fixture administration, and read-only
  telemetry clean enough to extend without creating a second convention?
- Which state belongs in `PlayerView`, which belongs in a domain state machine,
  and which is static knowledge?
- Should shops, quests, exchange, chat, and skills share one generic dialog/event
  abstraction, or do their server protocols require separate explicit models?
- How should action handles, event cursors, cancellation, and reconnect semantics
  evolve before multiple agents run concurrently?
- What is the narrowest stable public API that supports both scripted policies
  and LLM agents without exposing packet mechanics?
- Which exact-client conformance tests are mandatory before each protocol domain
  is considered player-equivalent?
- Which offline-shop architecture preserves human/agent parity with acceptable
  security and maintenance cost?
- What static-data schema can represent formulas and provenance without copying
  copyrighted game assets into the public repository?

## Public repository checklist

Before creating or mirroring a public GitHub repository:

- publish only project-authored tooling, patches, tests, schemas, and prose;
- exclude the fetched server/client source, game assets, packs, database volumes,
  generated clients, traces containing identities, and all private fixtures;
- remove `.env`, fixture credentials, account passwords, database passwords,
  tokens, host addresses, and generated spool data from both the working tree and
  Git history;
- run `python3 agent-harness/public_tree_secret_check.py` before publication;
  credential rotation remains required because deleting plaintext from the
  current tree does not remove it from existing public Git history;
- inspect large files and ignored staging directories before the first push;
- retain `LICENSE`, `NOTICE.md`, source provenance, and the existing explanation
  that Metin2 assets and source are not licensed by this project;
- verify every imported offline-shop or wiki-derived component has a compatible,
  explicit license and attribution; and
- give reviewers reproducible test commands plus sanitized architecture and live
  evidence, not private runtime data.

The public review should begin with this document, the root
[README.md](README.md),
[linux-port/COMBO-CONTROLLER.md](linux-port/COMBO-CONTROLLER.md), and the
structured-agent section of
[linux-port/docker/README.md](linux-port/docker/README.md#structured-agent-mcp).
