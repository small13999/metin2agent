# Headless normal-combo controller

Summary of the source-modeled normal melee combo path and historical live
status. Exact source and motion data are private inputs and are never committed;
the reviewed import was fingerprinted
`561d99ab635754175f30dd700b97900c6cef8bd689608ec33079df9c14af7c2a`.
Server dispatch, graphical observation, and exact reference-client comparison
remain separate evidence dimensions in `../agent-harness/capabilities.json`.

## 1. Old attack path (removed from production)

The previous implementation was a single-action shortcut:

```text
MCP metin_attack / AutoHunt attack_until
        -> SemanticActionLayer._attack_once
        -> native "attack" command
        -> HEADER_CG_CHARACTER_MOVE(bFunc=FUNC_ATTACK) + one HEADER_CG_ATTACK
```

Bypassed stages: normal client state machine (`InputComboAttackCommand`,
`__RunNextCombo`, `ComboAttack` motion start), the `FUNC_COMBO` motion argument
wire protocol, per-victim hit resolution (`__NormalAttackProcess`), motion
event attacks, pushed-victim collection and `HEADER_CG_SYNC_POSITION`
flushing, and combo index advancement/reset.

The native `attack` encoder still exists as a low-level packet encoder used by
tests only; the semantic layer can no longer reach it. Regression test:
`test_autohunt_cannot_reach_the_legacy_direct_attack_packet` asserts AutoHunt
never emits `attack`, only `combo_state` + `attack_victims` (+ `sync_victims`).

## 2. Derived normal combo sequence (exact source)

From `PythonPlayerEventHandler`, `CActorInstance`/`CInstanceBase`,
`PythonNetworkStreamPhaseGame` and the motion scripts:

1. Held attack (or press) -> `InputComboAttackCommand`.
2. `combo index == 0` -> `__RunNextCombo()`: index `++`, motion =
   `ComboIndexVector[index-1]` (server-enforced sequence below).
3. `ComboAttack(motionIndex, dir, 0.1f)` starts the motion and immediately
   fires `__OnAttack(motionIndex)`.
4. `__OnAttack` -> `SendCharacterStatePacket(pos, rot, FUNC_COMBO, motionArg)`
   - wire: `TPacketCGMove { header 7, bFunc 3, bArg motion, bRot, x, y, dwTime }`
5. Each hit window (`AttackingStartTime..AttackingEndTime` of the motion or a
   `MotionEventType 4` attacking event): every visible alive monster whose
   collision envelope intersects the rotated hit spheres is hit once per
   hit-data (`m_HitDataMap` dedup, per-combo max 16); `OnHit` sends one
   `HEADER_CG_ATTACK` per victim:
   - `TPacketCGAttack { header 2, bType, dwVID }` with the CRC pair;
   - two `GetProcessCRCMagicCubePiece()` calls per packet (bytes are
     cube[i] ^ xor[i], index wraps at 8).
6. Push: victims that are owned by the attacker, not door/stone/NPC/huge race,
   with `ExternalForce > 0` are pushed; `CPhysicsObject` integrates the force
   with `0.3` friction for at most 100 frames (force 5 → 39.2 units, force 8 →
   102.7, force 17 → 473.2), rather than multiplying force by 100.
7. `FlushVictimList` -> `HEADER_CG_SYNC_POSITION` (base + one element
   `{vid, x, y}` per pushed victim, at most 16) then ONE sequence byte.
8. Recovery until the motion ends; next combo stage when the client keeps the
   attack key held (input window `ComboInputData`), reset to stage 1 after the
   last combo motion when the key is released, and after any motion the
   sequence starts over (`combo index` wraps).

### Wire constants

| item | value |
|---|---|
| `HEADER_CG_CHARACTER_MOVE` | 7 |
| `FUNC_COMBO` | 3 (argument = motion index 14..21) |
| `HEADER_CG_ATTACK` | 2, `bType = 0` for normal combo |
| `HEADER_CG_SYNC_POSITION` | 8 (elements `{vid, 4b x, 4b y}`) |
| `HEADER_CG_TARGET` | 61 (rate-limited 1/s on target change) |
| combo vectors (server `ComboSequenceBySkillLevel`) | lvl0 `14,15,16,17` |

## 3. Support matrix

| Profile | Motion data | status |
|---|---|---|
| unmounted warrior, one-hand sword (fixture) | `data/pc/warrior/onehand_sword/combo_XX.msa` | current live `14→15→16→17` dispatch and current operator-observed sword combo/hit correspondence |
| mounted warrior, one-hand sword (fixture) | `data/pc/warrior/horse_onehand_sword/*` | current live `14→15/16` dispatch and current operator-observed mounted attacks |
| dagger / two-handed / bell / fan (unmounted) | same layout, different dirs | source-modeled, not current-live or graphically verified |
| bow | `attack.msa` only, no combo stages | unsupported_combat_profile |
| polymorph | server `bArg==13` path | unsupported_combat_profile |
| skills | server bType > 0 path | separate path (`FUNC_SKILL`), unsupported here |

Unsupported profiles raise `unsupported_combat_profile` and never fall back to
the old direct `HEADER_CG_ATTACK`.

Current validation re-exercised this existing controller; it did not replace or
reimplement the combat path. Accepted server dispatch and operator observation
remain independent scenario evidence. The graphical observer also found that
straight-line movement bypasses bridge and river-bank collision, and visible
revival failed; neither combat result implies navigation or revival correctness.
No exact Windows reference-client comparison ran. Every combat scenario remains
`client-protocol-unverified` and strict-benchmark ineligible.

## 4. Implementation files

- `docker/game/agent-client/m2_headless_client.cpp` -- native primitives:
  `combo_state` (FUNC_COMBO move), `attack_victims` (one CRC attack per
  victim), `sync_victims` (sync header 8 + elements + sequence). Actor owner
  VIDs tracked from `HEADER_GC_OWNERSHIP` (62).
- `docker/agent-mcp/motion_data.py` -- exact `.msa` parser (durations, combo
  input windows, hit windows, external force, special-attacking events).
- `docker/agent-mcp/combo_controller.py` -- the ComboController state machine,
  victim resolution, push prediction, staged packet emission, cancellation.
- `docker/agent-mcp/semantic_actions.py` -- `attack_once`/`attack_until`
  rebuilt on the controller; `combat_contact_range` gate.
- `docker/agent-mcp/autohunt.py` -- AutoHunt delegates combat to the shared
  controller; combo counters merged into job status.
- `docker/agent-mcp/fixture_guard.py` -- dedicated account identity assertions,
  per-account session lock, duplicate-login preemption classification.
- `docker/agent-mcp/live_combo_runner.py` -- isolated live validation runner.