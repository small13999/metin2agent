# Exploration: Shop NPCs and Blacksmith upgrading

Early feasibility pass over the owned exact r40250 sources. Verdict up front:
**both systems are simple-to-medium** for our stack — the protocols are small,
server-authoritative values (prices, costs, success chance) arrive in
parseable packets, and outcomes are already observable through existing
Observatory domains. The work is plumbing: three new native commands, two new
observer parses, and thin MCP semantic tools.

## Shops

### Protocol map (exact r40250)

| step | packet | shape | source |
|---|---|---|---|
| click shopkeeper | `HEADER_CG_ON_CLICK` (26) | `{header, DWORD vid}` | packet.h:32,772-776 |
| server opens shop | `HEADER_GC_SHOP` (38) sized | subheaders `START / START_EX / END / UPDATE_ITEM / UPDATE_PRICE / OK / NOT_ENOUGH_MONEY / SOLDOUT / INVENTORY_FULL / INVALID_POS` | packet.h:1219-1233 |
| item list entry | `packet_shop_item` | `{vnum, price, count, display_pos, sockets[3], attrs[7]}` — buy prices are server truth | packet.h:1240-1256 |
| buy | `CG_SHOP` sub `BUY` | `{pos}` (+count byte variant) | input_main.cpp:1052-1064 |
| sell | `CG_SHOP` sub `SELL / SELL2` | `{pos}` / `{pos,count}` | input_main.cpp:1066-1086 |
| close | `CG_SHOP` sub `END` | — | input_main.cpp:1046 |

### Mechanics that matter

- Click path: `CInputMain::OnClick` → `CHARACTER::OnClick` → quest `Click()` or
  trigger `OnClickShop` → `CShopManager::StartShopping`
  (trigger.cpp:41-45, shop_manager.cpp:104).
- **Sell price formula**: `item->GetShopBuyPrice() * count / 5`, minus the
  map/shop tax percentage (shop_manager.cpp:297-330). Sellable = not equipped,
  not locked, no `ITEM_ANTIFLAG_SELL`, within 2000 u of the owner.
- Buy/sell failure modes are explicit GC subheaders (`NOT_ENOUGH_MONEY`,
  `SOLDOUT`, `INVENTORY_FULL`, `INVALID_POS`) — mechanical assertions write
  themselves; no string parsing.
- Distance gates: seller within 2000 u of owner; keep the agent parked next to
  the NPC (our collision movement already handles this).

## Blacksmith upgrading

The r40250 refine system is **scroll/item-use driven**, and every value the UI
would show is delivered by the server:

- Using a tuning-type item on a target puts the pair into refine mode and the
  server pushes `HEADER_GC_REFINE_INFORMATION` (119):
  `{type, pos, src_vnum, result_vnum, material_count, cost, prob, materials[]}`
  — **cost and success probability are server-provided**, zero guessing
  (packet.h:1975-1988; char_item.cpp:1260-1345 builds it from the item's
  refine-set table, `ComputeRefineFee(prt->cost)`).
- Attempt: `HEADER_CG_REFINE` (96) `{pos, type}` → `DoRefine` /
  `DoRefineWithScroll` (input_main.cpp:3374; char_item.cpp:802, 980). Roll is
  `number(1,100)` against the table `prob` (char_item.cpp:910 area).
- Outcome is fully client-visible through domains we already publish:
  inventory count/vnum delta (success upgrades to `result_vnum`; failure
  consumes/downgrades per table), Yang delta for the fee, and the typed
  affect-free item update events. Nothing new to observe — only the
  REFINE_INFORMATION packet itself needs parsing so the agent can *read cost +
  chance before deciding*.
- Entry points confirmed in source: MUSIN/HYUNIRON/BDRAGON/scroll variants via
  `RefineItem` (char_item.cpp:1355-1385); `REFINE_TYPE_MONEY_ONLY` is gated on
  a deviltower quest flag and irrelevant for towns.

Note: there is **no NPC-click blacksmith** in this fork — upgrading is
scroll-on-item. Any "blacksmith" NPC experience decomposes into: have scroll,
use it on the weapon, read the server's cost/chance packet, send CG_REFINE.

## Native headless-client gaps (the real work)

Current command surface ends at `use_item/move_item/revive/ride/stop…`
(m2_headless_client.cpp:2554-2706). Needed:

1. `on_click <vid>` — emit `TPacketCGOnClick` (~10 LOC).
2. `shop buy <pos> [count] / sell <cell> [count] / end` — emit CG_SHOP
   subpackets (~30 LOC).
3. `refine <pos> <type>` + registry entries for `HEADER_GC_REFINE_INFORMATION`
   (119) sized-frame parsing (~20 LOC).
4. Observer: fold GC_SHOP START/EX into a `shop` view domain (owner vid +
   item list with prices) and REFINE_INFORMATION into a `refine_offer` record;
   both are fixed-shape packets, same pattern as the affects domain.

Registry check: `HEADER_GC_SHOP` is already registered (sized,
m2_headless_client.cpp:270); REFINE_INFORMATION and the CG emitters are the
additions.

## MCP / scenario layer

- Semantic actions: `npc_click(vid)`, `shop_browse` (returns parsed offer
  list), `shop_buy(pos, count)`, `shop_sell(cell, count)` with paired-
  transition proofs (Yang/inventory deltas + GC OK subheader), and
  `refine_prepare/use` returning the offer record before an attempt.
- Public tools mirror the existing consumable pattern; knowledge artifact can
  later annotate sell-price expectations, but the server packet is the truth.
- Failure taxonomy comes free from GC subheaders.

## Effort estimate

Comparable to the affects tranche, likely less: no native math/protocol
discovery beyond framing, no probability modelling (server tells us), and
outcome observation reuses existing domains. Roughly: native ≈ 60-80 LOC,
observer/domain ≈ 150, semantic + tools ≈ 250, plus focused tests — a single
slice with today's pipeline.

## Recommended slice order

1. `on_click` + GC_SHOP parsing → `metin_shop_browse` (read-only milestone:
   see Storekeeper offers with prices).
2. Buy/sell semantics + verifier conservation checks (Yang conserved minus
   price; stack counts move).
3. Refine offer parse + `metin_refine` attempt with before/after comparison,
   cost/prob recorded from the server packet.
4. Lab scenarios: browse-and-buy, sell-and-verify, upgrade-attempt lifecycle.
