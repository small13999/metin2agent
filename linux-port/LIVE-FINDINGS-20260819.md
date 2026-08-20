# Live-test findings — 2026-08-19/20

This file preserves historical observations from the headless combo-controller
fixture session and a later bounded graphical check against the foundation
checkpoint. Machine evidence came from bounded redacted server/client state;
visual observations were operator reports and are marked as such. Current claim
status is `../agent-harness/capabilities.json`. Server dispatch, graphical
observation, and exact r40250 reference-client comparison are separate
dimensions; this record does not establish the last of those.

## 2026-08-20 post-checkpoint graphical check

The native headless client authenticated a local test character and entered
phase 5 with a packet-derived player view. An ordinary graphical client
was visible to it on map 41. The headless character then approached and stopped
beside that observer through the bounded movement action and completed one
normal melee action against a nearby wolf. The operator reported that the
ordinary client rendered both the movement and the attack.

The character had no sword equipped, so the observer saw a fist strike rather
than a sword-combo animation. The character subsequently died to the wolves.
This check therefore establishes current second-client visibility for movement
and one unarmed normal attack. It does not establish sword-combo stages,
target damage or reaction equivalence, mounted combat, death/revive, pickup,
or exact reference-client conformance. After the observation, the headless
client was closed cleanly.

## 2026-08-20 follow-up

The operator-visible failures were reproduced and corrected:

- Jinno is empire **3**, not 2. The dedicated fixtures are now recreated as
  native level-1 warriors at Jinno's canonical creation point
  (`957300,255200`, map 41) with starter stats (`6/4/3/3`), rather than changing
  the empire and coordinates of an existing red character.
- Movement now mirrors `CPythonPlayerEventHandler`: an initial current-position
  `FUNC_MOVE`, 300 ms motion updates with the client's 1000-unit lead, then
  `FUNC_WAIT`. The old one-packet destination jump caused the stationary actor
  plus transient duplicate seen by the operator.
- Target lock follows `CPythonPlayer::__Update_AutoAttack` /
  `__ReserveProcess_ClickActor`: approach, target, uninterrupted combo, then
  reposition after the combo. Pack identity is not sent to clients, so AutoHunt
  uses an 800-unit spatial pack and briefly reacquires missing pushed members.
- Weapon collision now tests the complete dynamic-sphere segment between
  successive `HitPosition` samples. Endpoint-only tests caused visible swings
  without corresponding damage. The operator subsequently observed registered
  hits and a complete three-dog pack clear.
- Potion use was valid, but its visible `HEADER_GC_SEPCIAL_EFFECT` (114)
  response was absent from the headless packet registry and terminated the
  parser. The response is now modeled.
- A redacted historical timing sample against a normal graphical-client pack
  clear found identical in-chain behavior: median combo gap 480 ms, maximum
  520 ms, and zero movement packets between combo stages in both lanes. The
  agent's movement-update median was 319 ms versus 321 ms for the graphical
  client. This was not the controlled exact-reference comparison gate.

## 1. What is implemented and verified

The old direct attack path (one `HEADER_CG_ATTACK` per semantic action, fixed
interval, no motion state) is removed from the production call chain.  The
shared semantic `attack_once` / `attack_until` / AutoHunt path now runs through
a source-derived combo controller:

- `docker/agent-mcp/motion_data.py` — parses the exact client motion scripts
  (`data/pc/<race>/<weapon>/combo_XX.msa`) the game core also loads.
- `docker/agent-mcp/combo_controller.py` — the combo state machine, per-swing
  victim resolution (rotated hit spheres / attacking motion events), pushed
  victim collection, `HEADER_CG_SYNC_POSITION` flushing, stage scheduling and
  cancellation.
- `docker/agent-mcp/semantic_actions.py`, `autohunt.py`, `server.py` — wiring,
  shared-controller reuse, combo counters in job status, fixture identity
  assertions and per-account session locks.
- Native primitives in `game/agent-client/m2_headless_client.cpp`:
  `combo_state` (FUNC_COMBO move), `attack_victims` (one CRC attack per
  victim), `sync_victims` (header 8 + elements + sequence byte); actor owner
  VIDs tracked from `HEADER_GC_OWNERSHIP`.

Full protocol description: `linux-port/COMBO-CONTROLLER.md`.
The contemporaneous agent, harness, Linux-port, native packet-stream, whitespace,
and trace-redaction checks were recorded green. Those historical counts are not
used as evidence that the current tree passes; current CI reports current tests.

## 2. Live machine evidence (server trace, redacted)

Recorded across the fixture sessions on the game core:

- `HEADER_CG_CHARACTER_MOVE` with `FUNC_COMBO` (function 3) and motion
  arguments 14/15/16: 114 accepted combo-state moves; stage progression
  14 → 15 → 16 observed live (no stage 17: see §5).
- 170 `HEADER_CG_ATTACK` packets; 146 accepted with valid sequences; rejected
  ones were `dispatch_rejected` (target already dead).
- 34 `HEADER_CG_SYNC_POSITION` flush packets accepted, with 1, 2 and 3 pushed
  victims per swing; push sync positions for the non-finisher stages confirmed.
- Packet sequencing: `sequence_checked=true` on all accepted moves/attacks/
  syncs; live Pong mismatches during gameplay: 0.
- AutoHunt pilot: 40 kills, 16 multi-victim swings, 17 push flushes, 0 target
  failures. Idle 10-minute soak: 21/21 state samples OK, 0 protocol errors,
  3/3 ping-pong, clean close.

## 3. The two fixture accounts

| role | login | password | character | state |
|---|---|---|---|---|
| bot fixture | `[redacted bot fixture]` | `[redacted]` | `[redacted bot character]` | Warrior (job 0), map 41 |
| observer fixture | `[redacted observer fixture]` | `[redacted]` | `[redacted observer character]` | same map |

- Both accounts are **Jinno (blue, empire=3)**. Earlier fixture SQL incorrectly
  paired empire 1 with map 41; the fixtures were later recreated.
- The plaintext credentials previously recorded in this tracked file are
  compromised. The repository owner must rotate or delete both fixture accounts.
  Removing the values from the current tree does not remove them from public Git
  history; any optional history rewrite is a separate, coordinated maintainer
  operation and does not replace rotation.
- Current runner-provisioned credentials belong only under the ignored
  `linux-port/docker/.agent-private/` directory, mounted read-only in the agent
  container. The fixture file must be mode 0600 and owned by UID 2001.
- Positions were in the starting-bridge area of map 41 and were provisioned
  administratively before the gameplay run. Database fixture setup is not a
  player action and is not evidence of client perception.

### Historical showcase command

The original showcase used `live_combo_runner.py` with bounded kill and duration
arguments. It must not be restarted from this record: live authentication is
blocked until the repository owner confirms that the compromised fixture
credentials were rotated or the accounts were replaced.

## 4. Preliminary human observations before the 2026-08-20 fixes

1. **The bot is sometimes simply not visible** even when online at the same
   map and same game core (game2), with no operator error. It was twice
   reported absent while the headless client confirmed it was logged in at the
   expected coordinates; at least once it was seen — **rendering as a red
   (Shinsoo) kingdom character**, even though the location and account claimed
   Jinno.  Kingdom colors ARE supposed to be only a flag; red/blue shouldn't
   hide a character.  What changed visibility is still unknown. The candidate
   angle to check first: whether a second graphical client (or the observer
   character) renders the same character reliably.
2. **Perceived damage was much too high with the starter sword**: wild dogs
   took 1-2 swings from the bot in one of the sessions, while the operator's
   own character needs 6-7 swings. The bot at that point had `st=90, ht=90,
   dx=90, iq=90` in the DB (they were set for survivability) and a level of
   2-4. The likely explanation is the high stats scaling attack rating; it was
   NOT yet confirmed by a controlled experiment (e.g., set stats back to
   starter 8-ish values and compare a fresh kill count), which is why it is
   recorded as an anomaly, not as a verified bug.
3. Total full combo chains (4 stages) were never completed live: the mobs in
   the observable spawn area die first. Stage-1 → 2 → 3 progression was seen
   multiple times; only the fake-clock unit tests show the complete
   14→15→16→17 cycle with its finisher push.

## 5. Open items after the follow-up

- Repeat the second-client check with an equipped starter sword and a durable
  target; the bounded post-checkpoint run covered movement and one unarmed hit.
- Use a durable target that survives 4+ swings to observe a complete
  `14→15→16→17` chain and finisher push live.
- Reproduce the historical damage anomaly with canonical starter stats.
- Run the controlled exact r40250 reference-client comparison; the historical
  graphical timing sample does not satisfy that gate.

## 6. Cleanup performed

- The hunt loop was stopped; all bot containers removed; the agent-spool
  account lock released; the game stack remained up. No personal character was
  modified; a personal row was read historically to position the fixtures.
- The post-checkpoint headless client was closed cleanly after its bounded
  movement and unarmed-attack observation.

## 7. Files that changed in this session

- `linux-port/docker/agent-mcp/{motion_data,combo_controller,semantic_actions,autohunt,server,fixture_guard,live_combo_runner,motion_data}.py` — `py`
- `linux-port/docker/agent-mcp/test_{motion_data,combo_controller,semantic_actions,fixture_guard,server}.py` — `py`
- `linux-port/docker/game/agent-client/m2_headless_client.{cpp,h}` — new primitives, owner VID tracking
- `linux-port/COMBO-CONTROLLER.md` — protocol doc (new)
- `.gitignore` — `*.fixture-credentials.json` entry
- `linux-port/reference-client-harness.py` — redaction allow-list for the CRC piece metadata