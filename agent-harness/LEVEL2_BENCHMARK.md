# Level-two benchmark

Status: contract v4 requires an explicit, packet-derived level-two observation
with client-instance, revision, map-generation, capture-time, and honest map
identity provenance. The database is verifier-only and can never synthesize the
client observation. No current MCP transport is strict player-equivalent.

Date of this contract: 2026-08-19.

## Objective

Measure the tradeoff between:

1. wall-clock time from a defined task start to a durable level-2 result;
2. model-token cost for the same run;
3. success rate and failure/error rate.

The first milestone is level 1 -> level 2. Later milestones can reuse the same episode and telemetry contracts for broader gameplay.

## Implemented control plane

`benchmark_control.py` owns fixture creation, authoritative verification, timestamp recording, cost normalization, result finalization, and fixture disposal. The playing agent never calls it; an external runner does.

```sh
cd agent-harness

# Reset phase: creates an isolated level-one Jinno account and character.
./benchmark_control.py create \
  --track warm \
  --harness omp-mcp-composite \
  --timeout 1800

# Execution phase: the runner records milestones around the agent.
./benchmark_control.py event RUN_ID runner_started
./benchmark_control.py event RUN_ID client_ready
./benchmark_control.py event RUN_ID world_entered

# Verification phase: the external runner captures `metin_state` immediately.
# The observation must say `view_source: client_packets`, identify its client
# instance and revision, and carry a known exact-client-atlas resolver identity.
# Then the runner verifies a later database save and world re-entry.
./benchmark_control.py observe RUN_ID --state /path/to/metin-state.json
./benchmark_control.py event RUN_ID world_reentered
./benchmark_control.py verify RUN_ID --durable

# Finalize using usage captured by the calling API, not self-reported by the agent.
./benchmark_control.py finish RUN_ID --usage /path/to/usage.json
# Failed runs must add one stable classification and may add a sanitized detail.
./benchmark_control.py finish RUN_ID --usage /path/to/usage.json \
  --failure-kind timeout --failure-detail "episode deadline reached"


# Cleanup only after the game client is offline.
./benchmark_control.py discard RUN_ID --confirm-offline
```

Each run gets a disposable `m2bXXXXXXXX` account and `M2BXXXXXXXX` character at the canonical Jinno Sura spawn on channel 1: empire 3, map 41, position `(957300, 255200)`, level 1, zero experience, fixed stats and HP/SP, zero currency, six inventory stacks, one equipped starter sword, and only the required `give_basic_weapon` completion row. Creation validates the account empire, character empire, map, position and resulting state, then performs compensating cleanup on failure because the legacy tables use MyISAM. Cleanup refuses names outside the benchmark namespace.
Run artifacts live under ignored `agent-harness/runs/RUN_ID/` directories:

- `manifest.json`: immutable contract-v4 configuration, canonical start state,
  suite version, rate configuration, and sanitized configuration hash;
- `secrets.json`: mode `0600`; its path is handed only to the runner. Login and
  password never enter model tools, the manifest, creation output, or result;
- `events.jsonl`: append-only, fsynced timestamps. `level2_observed` contains a
  sanitized player state plus packet-source, client-instance, revision,
  map-generation, capture-time, and map-resolver provenance;
- `result.json`: immutable authoritative outcome, separated warm/cold timings,
  normalized provider usage, and calculated or provider-reported cost.

Primary gameplay time is `level2_observed - world_entered`. Durable success
requires all three independent facts: an explicit valid client observation, a
later database save at level 2 or above, and `world_reentered` after that
observation. A verifier-only database level never creates an observation.

Contract v4 fixes every comparison run to the OMP `smol` role resolved as
`openai-codex/gpt-5.6-luna` with thinking effort `max`. Model, effort, channel,
empire, map, spawn, rates and starting inventory are controls, not experiment
dimensions. The required `--harness` label is the dimension being varied. Each
manifest also records `action_transport`, `strict_player_equivalent=false`, and
the unresolved strict blockers. Server-direct diagnostic runs cannot be pooled
with client-input or client-protocol runs. OMP-agent runs dispatch the private,
untracked `.omp/agents/luna-max.md`; the public manifest pins the same model and
effort rather than inheriting workstation defaults.

Schema-v2/benchmark-v3 manifests remain readable for status and cleanup. They
are read-only for observation, verification, and finalization; contract v4
never reinterprets old artifacts under stronger evidence rules.

Benchmark MCP mode is `benchmark-v1`. It requires a runner-owned mode-`0600`,
UID-2001 credential file from the read-only private mount and a ready
preconfigured session before serving. Lifecycle and credential-bearing tools
are hidden and rejected. `operator-v1` remains the default surface for ordinary
local operation.


## Local operator access

The local stack stays private: `M2_LOCAL_ONLY=1`, the panel is
`http://localhost:7788`, and the WebSocket bridge is
`http://localhost:7789`. Windows reaches those WSL-bound loopback ports through
localhost forwarding. Open the panel, register a normal player account, and use
its **Play in the browser** button; the button supplies the required
`serverHost`, `serverPort`, and `webfsCache` query parameters.

Normal player accounts are persistent and never use the `M2B` namespace.
Benchmark accounts are disposable, must use the generated `M2B` identity, and
are the only accounts `benchmark_control.py discard` may delete. Both player
and benchmark characters use channel 1 and Jinno, but a player's activity is
not part of a benchmark episode.

## Exploratory baseline

The first browser-driven playthrough reached level 2 and was later verified after logout and re-login. It was exploratory, not benchmark-grade:

- approximate elapsed time: about one hour, based on the exploratory session;
- exact model token usage: unavailable, so no numeric token baseline is claimed;
- completion: successful;
- durable database result after re-login: `AgentOne`, level `2`, exp `272`, map `1`, position `(460777, 946502)`;
- browser result: the client remained in the world, showed `Lv. 2 AgentOne`, and had no crash dialog;
- runtime: rootless Podman on WSL2, with the database, game, panel, and WebSocket bridge running.

The baseline is useful as a qualitative reference only. It must not be compared numerically with later runs until timing and usage telemetry are captured automatically.

## First composite MCP diagnostic trial

Run `l2-20260816T151000Z-7aeeef5b` proved the MCP lifecycle, bounded control loop,
telemetry, and durable save path on the canonical Jinno CH1 fixture. It reached
level 2/EXP 12 in `163.790 s`, used four gameplay MCP calls and five model
decisions, and persisted through logout, game restart, and re-entry.

This trial is **not a strict player-equivalent benchmark**. Its movement,
attacks, item use, and revival were server-direct bridge calls. The observed
stationary avatar while monsters died exposed the decisive mismatch: movement
used `CHARACTER::Goto` without a client `HEADER_CG_MOVE` packet or normal
`PacketAround` presentation, while attacks called `CHARACTER::Attack` without
the client's attack packet/animation path. The loop retained many game rules,
including combat range, cooldown, damage, death, and experience, but bypassed
the normal input dispatch and parts of anti-cheat and observer-visible behavior.

Historical telemetry remains useful for diagnosing the control plane: 282
state reads, 22 direct moves, 196 accepted direct attacks, 15 item uses, 23
targets defeated, no deaths, and provider cost `$0.00750696`. It must not be
compared numerically with browser or current client-protocol gameplay. It is
classified `action_transport=server-direct-diagnostic` and
`strict_player_equivalent=false`; new MCP runs use the separate
`client-protocol-unverified` classification.

Two setup failures remain recorded separately: one inherited subagent could not
see MCP tools added after its parent session started, and one fresh OMP process
used the default 30-second MCP timeout. A subsequent run also exposed that
process termination is not a persistence boundary; the harness now waits for
the native client's close acknowledgement before terminating it.

## Findings from the first run

### Browser and input

- The WASM client renders a `1280 x 800` canvas. Screenshots were displayed at a smaller size, so screenshot coordinates cannot be copied directly into browser CSS coordinates.
- The reliable transform is based on `canvas.getBoundingClientRect()` and the screenshot's displayed dimensions. Hard-coded display coordinates caused repeated misses.
- Server and channel rows required double-clicks. Single clicks often only changed hover/selection state.
- Native browser pointer events were more reliable than the first synthetic event attempts for server/channel selection.
- `agent-harness/browser-agent.js` provides reusable keyboard holds, clicks, combat pulses, pickup, and an event ring. It should become a small action library rather than a place for ad-hoc coordinate experiments.
- The page's crash reporter and status element provide useful client-health checks. A successful run should verify that the status is complete, the canvas exists, and no crash dialog appeared.

### Server and state

- The game client can be driven through the browser bridge, but screenshots are a poor authoritative source of world state.
- The database can currently provide authoritative character state out of band. A future read-only state service should expose only the fields needed by the episode and should not expose administrative mutation.
- The level-two result must be checked in server state and then checked again after logout/re-login. A screenshot alone is insufficient evidence of persistence.
- Runtime logs contained startup warnings and stale warp errors during the exploratory work. These should be captured as structured run diagnostics and classified as expected, recoverable, or fatal instead of being mixed into the success signal.

## Recommended benchmark shape

Keep startup track, harness and capability as separate dimensions:

1. **Warm track**: start with the character in the world; measures gameplay policy and tool efficiency.
2. **Cold track**: start before connection; includes connection, login, character selection and gameplay.
3. **Browser harnesses**: `browser-ui` and `browser-telemetry`.
4. **Completion-loop harnesses**: `completion-mcp-primitives` and `completion-mcp-composite`.
5. **OMP-agent harnesses**: `omp-http-composite`, `omp-mcp-primitives` and `omp-mcp-composite`.
6. **Independent client harness**: `protocol-bot`.

The harness determines the capability tier and action transport recorded in the
manifest. Track, harness, capability, and action transport must never be
collapsed into one label. A strict composite harness may schedule repeated
normal actions, but every state-changing action must enter through the same
client input/protocol path as a player and may not bypass presentation, range,
cooldown, movement, damage, item-use, death, experience, or anti-cheat rules.

## Run contract

The machine-readable run files record:

- `run_id`, schema and benchmark versions, run kind, track, harness, capability tier, action transport, strict-player-equivalence flag, fixed model role/model/thinking effort, channel, Jinno empire, and map;
- suite version, server rates, and a sanitized configuration hash;
- exact fixture, runner, client, world-entry, level-observation, re-entry, persistence, and finish timestamps;
- authoritative start and final level/experience/map/position/inventory/quest snapshots;
- `success` and `durable_persistence_verified`;
- provider-reported input, output, reasoning, and cache tokens;
- a pricing-version identifier plus calculated or provider-reported total cost.

The benchmark must distinguish:

- time spent by the agent from time spent resetting or booting infrastructure;
- model tokens from image/tool payload size;
- screenshot-only, client-telemetry, native MCP and protocol-bot capabilities;
- a failed attempt from a timeout or infrastructure failure.

## Fairness and repeatability requirements

- Reset to a canonical level-one Jinno character before every run. Never continue from a previous level or inventory.
- Keep the `smol` Luna model at `max`, server configuration, rates, channel 1, map 41, client build, prompt and account state fixed within a comparison batch.
- Change one harness dimension at a time and record its exact name in the manifest.
- Do not expose GM/admin mutation commands to the agent during an episode.
- Reject server-direct action transports from strict player-equivalent comparisons, even when their terminal game mechanics look legitimate.
- Reject `client-protocol-unverified` transports until packet and second-client equivalence checks pass.
- Define success as authoritative level 2 followed by a successful persistence check, not merely a visible level label.
- Run repeated trials per harness and report median, p90, success rate and cost—not just the fastest run.
- Randomize or alternate harnesses when server drift could bias one approach.
- Keep cold-start and warm-state metrics separate; otherwise setup latency dominates the gameplay comparison.

## Current implementation order

1. **Implemented:** state-changing MCP actions now run in the encrypted headless client and emit move, target/attack, pickup, item-use, restart-chat, and stop packets through `CInputMain`; the game-core bridge accepts `state` only.
2. **Implemented (bounded):** the headless client parses phase, character,
   points, movement, actors, inventory, and ground-item packets into a local
   PlayerView; server audit state is no longer used by gameplay policy.
3. Replace placeholder attack CRC pieces with reference-client values and verify packet timing and ordering against a capture.
4. Keep composite AutoHunt on client-received state and expand sustained pickup,
   inventory-pressure, and moving-pack validation.
5. Repeat current second-client observation under the committed contract and
   preserve the historical observation as a separate evidence state.
6. Run alternating primitive and composite warm batches only after both action transports are verified and identical.

## Strict native autohunt cutover

The strict action boundary is the game socket, not `CHARACTER`. The headless
client must parse its received game packets into a local world model and emit
the same client packets as the normal client:

- `HEADER_CG_MOVE` for approach, stop, attack animation, and rotation;
- `HEADER_CG_ATTACK` for a basic attack, including the normal sequence and CRC
  fields;
- `HEADER_CG_ITEM_PICKUP` and `HEADER_CG_ITEM_USE` for loot and consumables;
- the normal restart command packet for revival.

All of those packets must pass through `CInputMain`. The game-core bridge becomes
read-only audit telemetry and is unavailable to the gameplay policy. Client
state is derived from packets the controlled client received; server/database
state remains verifier-only.

The transport remains intentionally classified `client-protocol-unverified`.
Mutations cross the correct encrypted game socket, the bridge is read-only, and
observations come from the packet-derived PlayerView. Attack CRC pieces are now
source-modeled and runtime-configured from a private matching profile; live
server traces accepted their packet sequences and attack dispatches. Strict
equivalence still requires a bounded run of the exact Windows reference
executable and a second-client observer check.

The MCP surface uses one shared primitive implementation plus a bounded policy:

- `metin_state` returns bounded client-visible player, actor, ground-item, and
  inventory state;
- `metin_move_to`, `metin_attack`, `metin_pickup`, `metin_use_item`,
  `metin_revive`, and `metin_stop` emit normal client packets;
- `metin_autohunt_start`, `metin_autohunt_status`, and
  `metin_autohunt_cancel` compose those same primitives under one session
  lease.
- `metin_changes` returns typed deltas since a structured cursor and
  `metin_wait_for` polls whitelisted conditions under a bounded timeout;
- `metin_item_action` performs one generation-safe inventory/equipment move,
  equip, unequip, split, or merge through the same packet path.

AutoHunt accepts a client-visible circle, race and level filters, a duration,
optional kill and failure bounds, HP/SP stop thresholds, and a bounded pickup
policy. It does not increase movement, attack, item, or revive rates beyond the
primitive implementation. Visible dropped items and yang are approached before
normal pickup packets are sent.

Static knowledge is a separate read-only convenience API. It may index
`Setting.txt`, `regen.txt`, `group_group.txt`, `group.txt`, and `mob_proto.txt`
to report map bounds, spawn regions, expected pack composition, and mob levels.
It must not expose live entity positions, respawn timers, drops not yet visible,
or server-only state. This is guide/wiki knowledge, not gameplay mutation.

A transport becomes strict only when integration checks prove:

1. no mutating request reaches `agent_bridge`;
2. every mutation is attributable to a normal client packet handled by
   `CInputMain`;
3. a second ordinary client sees movement, rotation, attacks, deaths, and loot
   pickup;
4. packet timing, distance rejection, cooldowns, collision, death delay, and
   anti-cheat behavior match a normal client;
5. primitive and composite tools share the same packet-emitting action code.

## Remaining design decisions

- The repetition count needed for stable median, p90, success-rate and cost comparisons.
- Whether pathfinding belongs in the MCP server or in a separate reusable harness library.
- How much state history each harness may retain before comparisons become materially different.

The control plane, fixed comparison contract, read-only core bridge, encrypted
client-packet mutation path, bounded packet-derived PlayerView, shared semantic
primitives, bounded AutoHunt controller, protocol manifest, and redacted trace
lanes are implemented. A two-minute live AutoHunt run completed, and a separate
ten-minute session remained healthy across three accepted sequenced Pong
exchanges. Strict status remains blocked on the matching full-client trace,
second-client observer equivalence, broader timing/collision/anti-cheat parity,
and repeated multi-client benchmark trials. Automatic reconnection and broader
incoming packet coverage also remain engineering work, but are not hidden by
the transport label.
