# Live-test findings — 2026-08-19/20

This file preserves historical observations from the headless combo-controller
fixture session and a later bounded graphical check against the foundation
checkpoint. Machine evidence came from bounded redacted server/client state;
visual observations were operator reports and are marked as such. Current claim
status is `../agent-harness/capabilities.json`. Server dispatch, graphical
observation, and exact r40250 reference-client comparison are separate
dimensions; this record does not establish the last of those.

## 2026-08-20 foundation-branch validation

This validation exercised the existing combo-controller and semantic-action
path; it did not reimplement combat. The runner used disposable dedicated
fixtures, a mode-0600 private credential file, the normal encrypted headless
client, the Compose-equivalent agent network/security boundary, and only the
public benchmark gameplay tools. Credential-taking lifecycle tools remained
hidden. Generated traces and fixture secrets remained ignored and untracked.

### Automatic current-branch evidence

The bounded reports recorded:

- foot sword combos repeatedly selecting stages `14,15,16,17`, with accepted
  attack windows, multi-victim swings, push synchronization, an HP-threshold
  stop, and clean client closure;
- foot AutoHunt completing one kill in 37 attacks with nine combo chains, six
  multi-victim swings, two finishers, 14 push synchronizations, return to its
  anchor, and a clean stop;
- mounted AutoHunt completing five kills with mounted `14/15/16` motion
  selection, three chains, return to its anchor, and a clean stop;
- packet-derived death followed by the normal `restart_here` command and a
  subsequent alive state; and
- a 300-second soak with 60 state reads, monotonically advancing view
  revisions, normal process exit, and no duplicate login. Its redacted trace
  contained 476 valid JSON events, no parser/malformed-packet report, and no
  fixture password.

One earlier bounded AutoHunt attempt ended in `attack_timeout`; it remains a
recorded failed attempt rather than being hidden by the later completed run.
The owned-drop attempt killed no target, produced no drop, and demonstrated no
pickup. Pickup is therefore a current failed scenario, not a passed claim.

### Operator-observed graphical evidence

The graphical observer reported the following scenario-specific results:

- the foot fixture stayed visible, held a sword, showed near-perfect sword
  combo animations, and had visible hits consistently follow the swings;
- the mounted fixture was visibly mounted and attacking; its combat looked
  credible apart from movement collision;
- the character's ordinary appearance was visible. There is no such claim as
  “Jinno-blue clothing”: base warrior outfit colour is independent of kingdom,
  and a different kingdom is indicated by a flag above the character;
- direct movement was visibly invalid. From approximately `(357,500)` at the
  middle of the spawn bridge to `(339,483)` at the river-bank cliff, the agent
  took a straight line through the bridge side and invisible river-bank
  barriers that block a graphical player. Movement packets are bounded but the
  controller has no obstacle-aware navigation;
- the level-1 foot fixture selected blue wolves it could not kill and died
  quickly. The later pickup attempt also aggroed blue wolves, killed none, and
  had no item to pick up;
- graphical revival failed: after death the corpse/minimap marker disappeared,
  and the character was not seen alive again. This failure overrides any claim
  that packet-derived revival proves visible revival equivalence; and
- no additional duplicate character, teleport, freeze, graphical-client crash,
  or observer disconnect was reported.

Graphical checks must now run one bounded scenario at a time: execute one test,
stop, collect structured observer feedback with the harness feedback tool,
record the result, and only then start another test. The batched sequence made
observation and note-taking unnecessarily difficult.

### Scenario boundary

Current automatic passes: warrior one-hand sword combo, mounted warrior
one-hand melee, multi-victim resolution, push synchronization, foot AutoHunt,
mounted AutoHunt, packet-derived revival, and the five-minute session soak.
Current owner-observed passes: sword combo animation/hit correspondence and
mounted state/attacks. Current graphical failures: obstacle-aware movement and
visible revival. Pickup failed in both the automatic outcome and graphical
observation because no owned drop became available. Unarmed melee remains
historical-only. Exact r40250 reference-client comparison was not run for any
scenario, and every strict-benchmark eligibility flag remains false.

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
- Plaintext credentials previously recorded in this tracked file remain
  compromised in Git history. Before the current sessions, the repository owner
  authorized and completed dedicated-fixture reset/rotation. Future sessions
  must provision fresh disposable credentials; removing historical values from
  the current tree never makes those old values safe.
- Current runner-provisioned credentials belong only under the ignored
  `linux-port/docker/.agent-private/` directory, mounted read-only in the agent
  container. The fixture file must be mode 0600 and owned by UID 2001.
- Positions were in the starting-bridge area of map 41 and were provisioned
  administratively before the gameplay run. Database fixture setup is not a
  player action and is not evidence of client perception.

### Historical showcase command

The original showcase used `live_combo_runner.py` with bounded kill and duration
arguments. Do not reuse credentials from that record. A future run requires a
fresh owner-authorized disposable-fixture reset and the one-scenario graphical
feedback sequence described above.

## 4. Preliminary human observations before the 2026-08-20 fixes

1. **The bot was sometimes simply not visible** even when online on the same
   map and game core (game2), with no operator error. It was twice reported
   absent while the headless client confirmed the expected coordinates. At
   least once it appeared with a red/orange base outfit, which was incorrectly
   interpreted as a Shinsoo/Jinno indicator. The operator later clarified that
   warrior base-outfit colour is independent of kingdom; other-kingdom players
   are identified by the flag above the character.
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

- Add obstacle-aware navigation or a collision-valid path source before claiming
  graphical-player-equivalent movement; bounded straight segments are not
  sufficient.
- Make live-run target policy level-appropriate so a level-1 fixture does not
  select blue wolves it cannot kill.
- Repeat pickup only when an owned drop is actually visible, as its own bounded
  graphical scenario with feedback collected before any next scenario.
- Diagnose why packet-derived `restart_here` reported an alive state while the
  graphical observer saw the corpse disappear and never saw the character
  return.
- Run the controlled exact r40250 reference-client comparison; neither current
  live dispatch nor graphical observation satisfies that gate.

## 6. Cleanup performed

- Every current hunt loop stopped, runner container exited, account lock
  released, and client session closed cleanly. The game stack remained up.
- Only disposable dedicated bot/observer fixtures were reset and used. No
  personal account or character participated in automation.

## 7. Files that changed in this session

- `linux-port/docker/agent-mcp/{motion_data,combo_controller,semantic_actions,autohunt,server,fixture_guard,live_combo_runner,motion_data}.py` — `py`
- `linux-port/docker/agent-mcp/test_{motion_data,combo_controller,semantic_actions,fixture_guard,server}.py` — `py`
- `linux-port/docker/game/agent-client/m2_headless_client.{cpp,h}` — new primitives, owner VID tracking
- `linux-port/COMBO-CONTROLLER.md` — protocol doc (new)
- `.gitignore` — `*.fixture-credentials.json` entry
- `linux-port/reference-client-harness.py` — redaction allow-list for the CRC piece metadata