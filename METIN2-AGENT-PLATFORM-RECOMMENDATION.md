Recommendation

Build a hybrid agent platform:

MCP as the semantic control plane exposed to the agents.
An instrumented copy of the exact Metin2 client as your reference implementation.
A protocol-level headless client for the majority of simulated players.
A small pool of full clients continuously checking that the headless implementation has not drifted from real client behavior.
Separate server-side telemetry for measuring the economy, without giving agents access to that privileged information.

Do not let the MCP call server combat functions, modify the database, or expose low-level methods such as SendAttackPacket. The MCP should express player intentions; a controlled driver should decide how those intentions enter the game.

The Linux port is unlikely to be the main compatibility problem. Its documentation says it preserves r40250 behavior and 32-bit wire layouts, with only a separately identified quest SQL feature added. It has also been tested with a real matching client. Protocol revision, packet sizes, encryption, compile flags, and client modifications are the relevant compatibility risks—not Linux versus FreeBSD.

1. What does “the same code path” mean?

There are several possible fidelity levels:

Agent action route   Same client gameplay path?   Same server input path?   Recommended use
Direct server function such as ch->Attack()   No   No   Never for simulated players
Direct database mutation   No   No   Administration/setup only
Calling a low-level client Send*Packet method   No   Usually yes   Headless implementation internals only
Calling the client’s input/player-controller layer   Yes, below physical mouse/keyboard input   Yes   Reference/golden client
Protocol-level headless client   No rendered client path   Yes   Bulk simulation
Actual keyboard/mouse plus screenshots   Yes   Yes   Small black-box validation pool

For an economy simulation, the important property is usually:

Every authoritative state change must pass through the same authenticated network packet handlers, validation, cooldown, inventory, shop, trade, quest, and combat logic used by normal players.

It is generally unnecessary for every simulated player to allocate textures, models, sounds, UI windows, and a GPU renderer. It is useful, however, to keep several full clients as conformance tests.

Why your direct attack() attempt is wrong

The representative Metin2 client source shows a multi-stage attack flow:

player intention
    ↓
CPythonPlayer input/controller logic
    ↓
target/range/movement/auto-attack decisions
    ↓
start combo/attack motion
    ↓
OnAttack animation event
    ↓
send character-state motion packet
    ↓
OnHit animation event
    ↓
send attack packet
    ↓
server CInputMain::Attack
    ↓
server ch->Attack(...)

The client input path checks whether the target is attackable, handles distance, reserves the action when the player is too far away, sets the auto-attack target, and invokes the attack-motion machinery. The motion code starts a normal or combo animation. OnAttack sends a character state containing the combo/motion information, while OnHit sends the actual attack packet.

The low-level attack packet sender also adds Metin2’s CRC “magic cube” fields before sending. A public r40250 server-source mirror shows the corresponding server handler reconstructing that CRC state, resolving the victim, performing checks, and only then calling ch->Attack. Attack is also registered as a sequence-bearing packet.

Therefore:

Calling server Attack() directly skips the entire client, network, packet sequencing, CRC handling, and server input-handler boundary.
Calling client SendAttackPacket() directly reaches much of the normal server path, but skips targeting, range handling, auto-approach, motion selection, animation timing, and the hit event.
Calling the client player-controller/input action is the correct reference path.

One caveat: I inspected a public Metin2 client-source mirror for that client-side chain. Your exact ClientVS22.zip should be treated as authoritative when function names or behavior differ.

2. Recommended architecture
┌──────────────────────┐
│ LLM / scripted agent │
└──────────┬───────────┘
           │ MCP semantic tools
           ▼
┌─────────────────────────────┐
│ Action orchestrator         │
│ - validates tool arguments  │
│ - owns action state machine │
│ - imposes legal sequencing  │
│ - records action traces     │
└──────────┬──────────────────┘
           │ PlayerDriver interface
      ┌────┴───────────────────────────┐
      ▼                                ▼
┌────────────────────┐        ┌────────────────────────┐
│ Instrumented exact │        │ Headless protocol      │
│ Metin2 client      │        │ client                 │
│ reference/canary   │        │ bulk simulation        │
└──────────┬─────────┘        └───────────┬────────────┘
           │ authenticated Metin2 protocol│
           └──────────────┬───────────────┘
                          ▼
                ┌────────────────────┐
                │ Unmodified r40250  │
                │ game/auth/db cores │
                └─────────┬──────────┘
                          │ read-only events
                          ▼
                ┌────────────────────┐
                │ Economy telemetry  │
                │ and experiment DB  │
                └────────────────────┘

The key separation is:

Action plane: must behave like a player.
Telemetry plane: may instrument server internals, because it observes rather than acts.
Administrative plane: creates accounts, resets worlds, changes experiment configuration, and is never accessible to player agents.

A useful driver contract would be approximately:

interface PlayerDriver:
    connect(account, character)
    observe() -> PlayerView
    submit(intent) -> ActionHandle
    poll_events(cursor) -> EventBatch
    cancel(action_id)
    disconnect()

Implementations:

InstrumentedClientDriver
HeadlessProtocolDriver
ReplayDriver          // for deterministic regression tests

The MCP service should depend only on PlayerDriver. It should not know what a Metin2 packet looks like and should not import server code.

Enforce this structurally, not through prompting

Your agents were “lazy” because the system apparently allowed them to choose an easier internal route. Remove that choice:

Simulation agents receive only MCP tools.
The MCP process has no database credentials.
The MCP process cannot load server libraries.
The player-facing action service cannot reach admin endpoints.
There is no MCP tool named send_packet, attack_internal, set_position, give_item, or execute_sql.
Code-development agents and simulated-player agents are separate identities and environments.

That turns “please do not bypass the game” into an architectural invariant.

3. Use the exact client source for the reference driver

The target package includes a matching 1.29 GB Windows client and a separate ClientVS22.zip containing its C++ source. That is a major advantage: you do not need to infer the client behavior from a third-party bot or reverse-engineer an unrelated executable.

Add a compile-time mode such as:

#define ENABLE_AGENT_BRIDGE

The bridge should:

Listen only on a local named pipe, Unix socket, or loopback connection.
Put incoming commands onto the client game thread’s command queue.
Call high-level player/input-controller functions.
Return structured observations and action events.
Record client action, animation, and packet traces.
Never let the RPC thread manipulate client objects directly.

Conceptually:

AgentAttack(target_vid)
{
    // Executed on the normal game/update thread.
    // Resolve target exactly as the client would.
    // Enter the same press/click/auto-attack path.
    player.PressActorLikeNormalInput(target_vid);
}

Do not implement it as:

network.SendAttackPacket(...);  // too low

or:

server_character.Attack(...);   // completely wrong boundary

Useful high-level bridge operations include:

Press/click visible actor.
Click ground position.
Hold/release movement or attack input.
Click inventory slot.
Drag item between UI slots.
Interact with an NPC.
Select a quest dialog option.
Click a shop slot.
Create or modify a private shop.
Submit exchange state.
Select a character and enter the game.

For actions where the UI layer does nothing beyond validating a visible state and calling the network layer, you can factor that logic into a shared controller function. Avoid maintaining one implementation for UI users and another implementation for agents.

Reducing reference-client resources

For an instrumented client build, disable or stub:

Sound and music.
Particle effects.
Texture uploads.
UI drawing.
Text rendering.
Expensive world rendering.
Unnecessary asset preloading.

Retain:

Client update clock.
Network phases.
Actor state.
map collision and attributes where relevant.
motion scheduler.
animation events such as attack/hit.
targeting and interaction state.
inventory, shop, exchange, quest, and character models.

This is effectively a null-renderer client, not yet a purely protocol-level client. Because the original client uses many globals and singletons, initially keep one reference-client process per agent rather than trying to host hundreds of original client instances in one process.

4. Then build the scalable headless client

There are two sensible headless levels.

Protocol-only headless client

This client implements:

Handshake and time synchronization.
Key agreement/encryption.
Login/auth/game phases.
Character selection and game entry.
Incoming packet framing and parsing.
Entity, inventory, shop, exchange, quest, and character state.
Outgoing movement, combat, interaction, item, shop, exchange, and refine packets.
Sequence packets, timing restrictions, and connection lifecycle.

It exercises the same server code paths but does not execute the full Windows client’s targeting, animation, rendering, or collision code.

This is probably enough for most of your economy agents.

Client-core/null-renderer headless client

This additionally preserves:

Player-controller state machines.
Motion timing and animation events.
Local range and target checks.
collision/pathfinding behavior.
auto-attack and reserved-action behavior.

This is more faithful but considerably more work. Build it only where differential testing shows that protocol-only behavior creates material differences.

Headless attack behavior

A purely headless player has no local rendered animation. That is fine. It should nevertheless emit the same externally relevant sequence:

Turn/move/approach the target.
Send the appropriate character-state/combo motion.
Respect the motion’s hit timing.
Send the attack packet with the correct CRC fields and sequence state.
Process the resulting damage, death, movement, and target packets.

A normal spectator client should then render that headless player’s motion. Use a spectator as an acceptance test.

Do not send one CG_ATTACK packet repeatedly on a generic timer. That may technically cause damage but will model neither normal client behavior nor normal timing.

5. Design the MCP around intentions, not packets

The LLM should not have to make a tool call every frame or every 300 milliseconds. Give it bounded semantic actions whose executor composes normal player operations.

A compact tool set might be:

observe
move_to
interact
attack
use_item
manage_inventory
shop
private_shop
exchange
refine
choose_dialog
change_channel
wait_for

Examples:

move_to(
  destination={entity_id | x,y},
  tolerance,
  stop_on=["combat", "blocked", "map_changed"],
  max_game_seconds
)
attack(
  target_id,
  mode="auto_attack",
  stop_on=["target_dead", "low_hp", "inventory_full"],
  max_game_seconds
)
shop_buy(
  shop_session_id,
  slot,
  quantity,
  expected_item_vnum,
  expected_unit_price
)

Including the shop session and expected price prevents the executor from buying a different or repriced item from stale observations.

Every macro action should produce a trace:

intent accepted
→ primitive client actions
→ outgoing decoded packets
→ relevant incoming events
→ visible state changes
→ completion/failure reason

A macro is acceptable because it is merely repeatedly issuing legal player intentions. It must not collapse the operation into an authoritative state change.

Observation boundary

Agents should observe only information the normal client has received and that you have decided a player could reasonably use:

Their own character state.
Visible nearby entities.
Visible drops.
Inventory and equipment.
Open shop contents.
Current exchange state.
Quest/dialog information.
Chat and notifications.
Known map and navigation information.

Do not provide the agents with:

Global market database tables.
Hidden drop rolls.
Exact server-side NPC/mob state not sent to the client.
Other players’ inventories.
Future respawn information.
Experiment-wide economy metrics.

Those belong to the researcher/telemetry side, not the player side.

6. Reusing existing Metin2 bots
mt2-clientless

This is the most relevant starting point for the scalable driver. It already contains a clientless connection architecture oriented around authentication, handshake/key agreement, shop scanning, purchasing, exchange, money management, and packet parsing. It is MIT licensed.

However, it is not plug-and-play:

It was built for a specific Metin2009 private server.
It expects target-specific TEA keys, client version, HWID hash, item proto, ports, and packet definitions.
Its README explicitly warns that packet sizes differ between servers.
It requires a comprehensive incoming-packet length table because several Metin2 packets may arrive concatenated in one network read.
The provided outgoing packet set is heavily focused on handshake/login/exchange rather than being a complete movement and combat client.

I would reuse or study:

Its connection/session abstractions.
Socket buffering.
Packet framing.
Handshake/login phase organization.
Shop and exchange state machines.
Database separation.

I would replace:

All header IDs and packet sizes.
Encryption assumptions.
Authentication extensions.
Static packet tables.
Target-server constants.
Behavior/action layer.

Because you have the exact client and server source, you should derive these values from that source rather than dumping them from an executable.

OpenBot

OpenBot is an in-process C++/Python bot requiring eXLib.dll. It includes pathfinding, cross-map navigation, NPC interaction, farming, pickup, inventory management, shops, and buying/selling. It also includes teleport and exploit-oriented features, which are exactly the sort of shortcuts that would damage your simulation’s fidelity.

Use it as inspiration for:

Pathfinding algorithms.
Map-link representation.
NPC location data.
Farming state machines.
Inventory workflows.
High-level behavior decomposition.

Do not use its injection architecture as your player-driver architecture.

It is tied to a particular client executable, Python module surface, and eXLib.dll, and its README notes that configuration must change when critical client modules or functions change. I also did not find a root LICENSE file in the repository listing, so copying its code should be treated separately from merely studying its design.

Screenshot/computer-vision bots

Projects such as metinCV operate by screenshots and simulated input rather than injection. That gives strong black-box fidelity and broad server compatibility, but their visual templates, positions, masks, and timings are brittle. They also require a rendered client per agent.

They are useful for:

A few end-to-end validation agents.
Comparing structured observations with what is actually visible.
Detecting accidental advantages in your MCP observation interface.

They are not a good foundation for hundreds of agents.

7. Why the Linux port should work with adapted bots

The port targets the exact r40250 reference package. Its documentation states that the port changes operating-system integration while preserving game behavior, and it intentionally keeps 32-bit layout because long, time_t, and packed packet/database structures are wire-format-sensitive. Static assertions were added to prevent accidental layout changes.

So compatibility is best classified this way:

Protocol/clientless bots: depend on packet protocol, encryption, sequencing, and server features. Server host OS is mostly irrelevant.
Injected bots: depend primarily on the exact Windows client executable, function addresses, Python bindings, and enabled client features.
Vision bots: depend on rendered UI and visual assets.
Server-internal integrations: highly dependent on exact server source, and inappropriate for your player simulation anyway.

For this r40250 distribution, verify:

Packet header IDs.
Fixed and dynamic packet sizes.
#pragma pack and 32-bit field widths.
Which packets require sequence bytes.
Handshake and time-sync behavior.
_IMPROVED_PACKET_ENCRYPTION_ and key agreement.
TEA or other cipher stages.
Attack CRC magic-cube fields.
Client version packets.
Any HWID or anti-cheat authentication requirements.
Enabled client/server feature flags.
Item proto, socket, attribute, currency, shop, and exchange layouts.

The client source shows optional improved key-agreement handling, hybrid crypt packets, ping, phase transitions, and handshake synchronization, while the r40250 packet registry marks many normal player packets—including attack, movement, shop, exchange, item use, and refine—as sequence-bearing.

8. Generate the protocol description from the exact source

Avoid copying packet constants manually into the headless project.

Build a small C++ utility against the exact client/server headers that emits a machine-readable manifest:

{
  "build_id": "r40250-exact-hash",
  "pointer_width": 32,
  "time_t_size": 4,
  "packets_cg": {
    "ATTACK": {
      "header": 2,
      "size": "...",
      "sequence": true,
      "fields": ["header", "type", "victim_vid", "..."]
    }
  }
}

At minimum, export:

Header name and numeric value.
sizeof(struct).
Dynamic versus fixed length.
Sequence requirement.
Field sizes and offsets.
Active compile flags.
Encryption mode.
Source/archive hash.

Use a compiled helper rather than regex parsing C++ because packing, conditional compilation, aliases, platform-dependent field widths, and nested structs can all produce incorrect results.

For serialization, prefer explicit field encoders in the headless client rather than casting arbitrary language structs directly onto the network. Compare encoded sizes against the generated manifest.

9. Differential conformance testing

Your instrumented full client becomes the oracle.

Record packets in decoded form immediately before encryption and immediately after decryption. Also record:

MCP intent.
Client controller action.
target and player state.
motion start.
attack/hit events.
outgoing packet types and decoded fields.
incoming responses.
resulting visible state.
resulting authoritative server state.

Then run the same scenario through the headless driver.

Good initial scenarios are:

Login, character select, enter game, idle and reconnect.
Walk to a coordinate and stop.
Attack an adjacent target.
Approach a distant target and attack.
Kill a mob and pick up the drop.
Buy and sell through an NPC shop.
Create and browse a private shop.
Buy from another simulated player.
Exchange items and yang between two players.
Refine an item, including failure.
Use consumables and equipment.
Complete a quest dialog.
Change map or channel.

Compare:

Ordered decoded packet classes.
Required relative timing windows.
sequence state.
motion/function values.
resulting HP, position, inventory, item ownership, yang, quest, and shop state.
server rejections for invalid actions.

Do not require encryption bytes, timestamps, nonces, or randomized values to match exactly.

Acceptance criteria should include:

No unknown packet header or parser desynchronization during a long mixed-action session.
No authoritative state difference between the full and headless clients for the same valid scenario.
The server rejects invalid headless actions in the same way as invalid full-client actions.
A spectator client renders believable movement and combat for headless players.
Every authoritative mutation can be traced back to an authenticated client packet.
10. Economy telemetry should be server-side and append-only

Adding observability to server mutation points does not violate your requirement, provided agents cannot use it to act.

Log events such as:

run_id
server_tick
timestamp
character_id
account_id
event_type
yang_delta
item_vnum
item_quantity
item_instance_id
counterparty_character_id
shop_type
map_index
source_or_sink
reason

Economy event types should include:

Mob and quest rewards.
NPC purchases and sales.
Private-shop listings, cancellations, and sales.
Player-to-player exchange.
Item drops and pickups.
Refining costs, successes, and destructions.
Consumable use.
Item creation and deletion.
Taxes and fees.
Yang creation and destruction.
Character progression and deaths.

This lets you calculate:

Total money supply.
Yang sources and sinks.
Money velocity.
Wealth distribution and Gini coefficient.
Item supply and destruction rates.
Price indices.
Bid/ask spread or listing dispersion.
Market depth and turnover.
Time-to-sale.
Progression distribution.
Concentration of economic power.
Dependency on particular farming loops.

Keep this telemetry out of the main synchronous game path where possible. An append-only JSONL stream, local message queue, or asynchronous logger is safer than adding frequent analytics writes to the gameplay database.

Benchmark the server separately

The port’s 250-client soak test validates its epoll/network layer; it is not a 250-player combat/economy benchmark. The playtest also found that putting 41 maps into one game core pushed its main loop beyond the client’s handshake tolerance, with that game process using approximately 818 MB. Retain the intended map/core split and measure real gameplay tick latency under agent load.

Measure per game core:

Tick duration percentiles.
Connected players.
Nearby entity counts.
Packets received/sent per second.
Combat events per second.
DB query and result queue lengths.
Main-loop stalls.
Memory growth.
Disconnects and phase timeouts.
11. Implementation order
Step 1: Freeze a reproducible baseline

Record hashes for:

r40250 source archive.
Linux port patch.
built game/auth/db binaries.
exact client source and executable.
client pack files.
active compile flags and packet manifest.

The Linux port is explicitly hash-checked against a specific source baseline, which is helpful here.

Step 2: Define the MCP and driver boundary

Implement the semantic PlayerDriver contract and forbid direct server, database, or packet access from MCP handlers.

Start with:

Observe.
Move.
Attack.
Pick up.
Interact.
Use item.
NPC buy/sell.
Step 3: Build the instrumented exact client

Add the local command queue, structured observation endpoint, event stream, and decoded packet recorder.

Prove that attack(target) visibly:

approaches when necessary,
begins the proper motion,
emits the motion state,
emits the attack packet at the hit event,
damages the target through the server.
Step 4: Add economy actions to the reference client

Implement:

NPC shops.
Private shops.
Exchanges.
Refining.
Quest dialogs.
Safebox where relevant.
Channel/map changes.
Step 5: Build the headless connection core

Implement and test:

Handshake.
Encryption.
Login.
Character select.
Game entry.
Complete inbound packet framing.
Idle/reconnect lifecycle.

Do not implement active gameplay until the headless client can remain connected and parse every received packet without falling out of alignment.

Step 6: Port actions one domain at a time

A sensible order is:

movement
→ targeting/combat
→ pickup
→ inventory/equipment
→ NPC interaction
→ NPC shops
→ private shops
→ exchange
→ refine
→ quests

Status as of 2026-08: movement, targeting/combat, pickup, and a bounded
inventory/equipment foundation (packet-derived observation with stable
handles, typed deltas, bounded waits, and one generation-safe
move/equip/unequip/split/merge action) are implemented; NPC interaction and
every domain after it in this list is not.

Each domain must pass differential tests before being considered complete.

Step 7: Run mixed populations

Use:

A large headless population.
A smaller instrumented-client canary population.
At least one spectator client.
Separate telemetry/analysis workers.

Fail or quarantine a headless build when its trace diverges from a canary scenario.

Bottom line

Your original MCP idea is sound, but the MCP should be an intent API, not an alternative game API.

The best path is:

Instrument the exact bundled client at its player-input/controller boundary for correctness, then implement a protocol-level headless driver for scale, validated continuously against that exact client.

Existing bots can accelerate parts of the work:

mt2-clientless is useful for clientless networking, login, packet framing, shop, and exchange architecture.
OpenBot is useful for behavioral ideas and pathfinding.
Vision bots are useful as black-box validation.

None should be accepted as the authoritative implementation for this server without protocol and behavior conformance tests.

The Linux port itself should generally play nicely with protocol clients written for matching r40250 behavior. The important work is matching the exact bundled client revision, not compensating for the server moving from FreeBSD to Linux.

Finally, the repository explicitly notes that its MIT license covers the tooling rather than the Metin2 game files/source, and warns that operating a private server may infringe copyright. Keeping the environment private, non-commercial, and limited to assets and source you are entitled to use is the safer research setup.