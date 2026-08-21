# Inventory and equipment findings — 2026-08-21

This checkpoint used the current working tree, the local r40250 Podman server,
a disposable Development Lab identity, and the benchmark-mode headless client.
Player evidence came only from client packets. Database reads and fixture writes
were verifier/administrative operations and never entered the public MCP state.
Raw protocol traces and credentials remained in ignored private storage and were
removed after the run.

Live server dispatch, graphical observation, and exact reference-client
comparison are independent evidence dimensions. This checkpoint did not run an
exact reference-client comparison.

## Current live mechanical results

Ten inventory scenarios completed against the live server:

- `inventory_snapshot_completeness`: the full canonical envelope and all six
  packet-derived domain provenance markers were present. A saturated fixture
  exposed exactly 90 ordinary inventory records and one normalized equipment
  record without treating wire cells 90–121 as ordinary inventory.
- `inventory_move`: inventory vnum 27002 moved from cell 2 to cell 10 and the
  semantic action converged on the matching packet-derived transition.
- `inventory_equip`: sword vnum 10 moved from ordinary inventory into normalized
  equipment slot 4.
- `inventory_unequip`: the same sword moved from slot 4 into a selected free
  ordinary-inventory cell.
- `inventory_split_stack`: a natural plain potion stack changed from five to
  three while a new count-two stack appeared; the action converged in 56 ms.
- `inventory_merge_stack`: the count-two stack merged back into the compatible
  count-three stack; the source disappeared and the destination returned to
  five, converging in 56 ms.
- `inventory_reject_incompatible_merge`: unlike vnums were rejected as
  `incompatible_stack` before intent acceptance with an empty packet summary.
- `inventory_full`: all 90 ordinary cells were visible; automatic unequip was
  rejected as `inventory_full` before intent acceptance with no packet sent.
- `inventory_stale_handle`: after the source moved, reuse of its old cell handle
  failed closed as `item_lost` before intent acceptance.
- `inventory_session_persistence`: after clean close and re-entry, the moved
  stack, stack counts, and normalized equipment slot persisted in a new client
  session generation.

`inventory_identical_ambiguity` remains `not_exercised` for current live-server
dispatch. Its deterministic protocol-driver scenario passes and proves the
fail-closed `ambiguous_item_identity` outcome. This live checkpoint did not
manufacture a simultaneous indistinguishable remove/add transition through a
privileged mid-player mutation, because that would invalidate player evidence.

## Failure/remediation loop

Two first runs failed and were retained here rather than hidden:

1. A correctly seeded `EQUIPMENT` row was absent from the first packet snapshot.
   Exact server source confirmed that database equipment positions are
   wear-relative (`4` for `WEAR_WEAPON`) while the client wire cell is absolute
   (`94`). The row was correct; the long-running DB process held an earlier item
   cache because the fixture had been mutated after a prior login. Classification:
   environment defect. Remediation: close the client, restart MariaDB and the
   game service at the fixture boundary, and rerun the exact snapshot. The rerun
   exposed sword vnum 10 as semantic `equipment[4]`.
2. Splitting a deliberately attributed potion changed the source count from 10
   to 7 and created a count-three destination, but the semantic action timed out.
   Exact r40250 `CHARACTER::MoveItem` copies sockets but not attributes when it
   creates a split stack. The fixture represented an unnatural attributed
   stackable item, so complete visible identity could not be conserved.
   Classification: fixture defect. Remediation: keep socket/attribute coverage on
   a separate weapon record and use a natural plain potion stack for split and
   merge. The exact split rerun then passed in 56 ms, followed by a passing merge.

The Lab `fill_inventory` helper also exposed an additive-seeding postcondition
bug during remediation: it compared the final total only with the newly inserted
row count. It now checks `previous total + inserted rows`; deterministic tests
cover partially occupied inventories.

## Graphical checkpoint

After the mechanical run, an operator observed one bounded sword presentation
sequence against the exact graphical client:

1. packet-derived equipment was empty and the visible character had no sword;
2. equip into normalized slot 4 completed and exactly one sword model appeared;
3. unequip completed, equipment became empty, and the sword model disappeared;
4. re-equip completed and exactly one sword model reappeared.

The operator reported no duplicate model or character, freeze, graphical-client
crash, or presentation drift during this sequence. This is current graphical
evidence for `inventory_equip` and `inventory_unequip` only. It does not imply a
graphical pass for stack changes, rejection cases, persistence, or ambiguity.

## Cleanup

Both disposable Lab accounts/characters, the private mode-0600 fixture file, and
the ad hoc raw client traces were removed. MariaDB and the game service were
restarted after cleanup so no direct fixture mutation remained behind a live DB
item cache.
