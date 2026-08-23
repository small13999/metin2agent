# Core Adventuring I live run — consumables-live-20260822T2043…

Run `consumables-live-20260822T204351Z` completed 2026-08-22 with **17/17 scenarios passing** on branch
`benchmark-truthfulness-foundation`. Each bundle under the ignored evidence
root carries client-visible action evidence, bounded server/client trace lanes
(non-empty, current), verifier summaries captured post-persistence, and sealed
phase manifests.

## Per-scenario outcomes

| scenario | outcome |
|---|---|
| knowledge_generation_load | pass |
| hp_delayed_use | pass |
| sp_delayed_use | pass |
| hp_full_reject | pass |
| sp_full_reject | pass |
| stale_consumable_handle | pass |
| nodelay_reuse_boundary | pass |
| delayed_recovery_boundary | pass |
| reserve_floor | pass |
| out_of_consumables | pass |
| affect_add_remove | pass |
| affect_expiry | pass |
| affect_death | pass |
| affect_map_preserve | pass |
| affect_reconnect_reset | pass |
| autohunt_recovery | pass |
| consumable_restart_persistence | pass |

## Evidence boundary

All passes are live-server dispatch via the authenticated encrypted headless
client through normal input handlers, with mechanical assertions over
packet-derived state. Graphical observation and exact r40250 reference-client
comparison remain not exercised for this tranche. Persisted-stack verification
is intentionally absent from `autohunt_recovery` (see handler comment); the
db-core cache flush is bounded to 15 s by configuration introduced in this
tranche.
