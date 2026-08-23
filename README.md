# Metin2 Server Suite

Tooling that turns a rented Linux server into a working **Metin2** server with a
web admin panel, without you having to understand Metin2 server files.

It is now four things that grew out of each other:

1. **A Linux port of the game server.** The original r40250 binaries only run on
   FreeBSD, which most cheap VPS providers do not offer. The source was ported —
   kqueue to epoll, signal handling, the 32-bit build, and a long list of smaller
   things — so it builds and runs on an ordinary Ubuntu or Debian box.
2. **Docker packaging.** The port is wrapped in a compose stack: game cores,
   MariaDB, the panel and a client builder. `docker compose up -d --build`, or
   one installer command that does everything including the firewall.
3. **A web admin panel** — Flask, in English, German and Turkish. Give items,
   yang and levels; set experience/drop/yang rates; put the game itself into any
   of fifteen languages; make somebody a game master; hand out password-reset
   links. Players use the same site to register and to download a client that
   already points at your server.
4. **An experimental player-protocol agent platform.** An MCP semantic control
   plane drives an authenticated native headless client over the encrypted game
   protocol. Movement, source-modeled foot and mounted combat, item use, pickup,
   revival, a bounded inventory/equipment foundation — packet-derived item
   observation with typed deltas, bounded waits, and one generation-checked
   move/equip/unequip/split/merge action — affect observation with typed
   add/change/remove events and waits, semantic consumable use resolved through
   a private exact-source knowledge artifact, a bounded recovery policy, and
   bounded AutoHunt are implemented; shops, quests, skills, chat and trading
   are not. The current evidence boundary is recorded in
   **[AGENT-ROADMAP.md](AGENT-ROADMAP.md)** and
   **[`agent-harness/capabilities.json`](agent-harness/capabilities.json)**.

This is a hobby project aimed at small private and single-player servers. It is
written to be honest about what does not work rather than to sell you anything;
where something has a catch, the docs say so.

The project used to carry a FreeBSD installer as well. That has been removed
from this repository — what is here now is Linux and Docker only.

## Agent platform status

The agent work is part of the server stack rather than a privileged admin bot.
Gameplay packets enter authenticated server input handlers and agent processes
have no database credentials. This proves the server-input path; it does not by
itself prove identical behavior to the exact Windows r40250 client.

Packet framing, semantic modeling, live server dispatch, graphical observation,
and exact reference-client comparison are separate claims recorded per scenario
in the machine-validated ledger, so unarmed melee cannot imply sword combos,
sword combos cannot imply mounted combat, and primitive combat cannot imply
AutoHunt. The delimited block below is generated from
[`agent-harness/capabilities.json`](agent-harness/capabilities.json) and is the
current claim boundary. It corrects two impressions older prose left behind:
primitive pickup now has current live-server dispatch evidence while its
graphical checkpoint stays not exercised, and collision-safe movement passed
both current live and graphical checks. Revival still carries a current
graphical failure — packet-derived success does not overrule an observed
visible failure.

Graphical validation is interactive and must be run one scenario at a time.
The operator starts one bounded scenario, stops, asks the observer for structured
feedback with the harness feedback tool, records that result, and only then
starts the next scenario. Do not batch graphical scenarios: the observer must
have enough time to follow the character and take notes. Treat observer-reported
clipping, collision bypass, disappearance, death, or failed revival as failed
graphical evidence even when packet-derived automation reports success.

The inventory/equipment foundation is documented under the same honesty rules.
The public player surface is `metin_state` domain filters, `metin_changes`
typed deltas over structured cursors, `metin_wait_for` bounded conditions, and
one `metin_item_action` that moves, equips, unequips, splits, or merges
through a generation-checked item handle. All eleven inventory scenarios are
implemented and unit-tested. Current live server dispatch passed ten; the
deliberately indistinguishable-item ambiguity case remains `not_exercised`
live rather than using a privileged mid-player mutation. One bounded
graphical checkpoint passed sword equip, unequip, and re-equip presentation.
Exact reference-client comparison has not run. The privileged Development Lab
and its verifier snapshots stay host-side and out of the public MCP. Trace
sessions stop the game writer, reset or rotate each bounded lane, and verify
readiness before any player action; raw JSONL lanes stay ignored, and only
redacted summaries are promoted into evidence. See
[`linux-port/LIVE-FINDINGS-20260821.md`](linux-port/LIVE-FINDINGS-20260821.md).

Core Adventuring I adds a private static-knowledge lane under the same rules.
A host-side generator converts owned exact r40250 extracts into a mode-0600
JSON artifact whose provenance digests cover relative logical inputs and the
effective feature manifest — never host paths — and the runtime loads it only
from an explicitly configured path with an optional expected fingerprint,
failing closed on schema, digest, or fingerprint mismatch. The headless
client now observes affect packets, the Observatory publishes them as a
typed `affects` domain with waits, semantic consumable use succeeds only on
paired inventory-plus-point transitions (`consumed_without_point` otherwise,
with bounded settle evidence for delayed potions), and a bounded recovery
policy/executor enforces percentage triggers, reserve floors, and no-progress
limits. All of this is implemented and unit-tested; every Compose mount,
public tool exposure, AutoHunt hook-up, and live scenario for it remains
`not_run`, and the graphical lane has not observed any of it. The Lab
scenario matrix and conservative status language are in the toolkit document.

Doctrine for the agent work is normative in **[AGENTS.md](AGENTS.md)**, and the
frozen Observatory, Development Lab, verifier, and graphical-lane contracts are
in **[`agent-harness/DEVELOPMENT-TOOLKIT.md`](agent-harness/DEVELOPMENT-TOOLKIT.md)**.

This is not yet a generally playable interface. The next architecture review
must cover production loot policy, Metin stones, skills, live consumable and
recovery validation, inventory/equipment policy beyond the bounded item-action
foundation, NPC and menu interaction, shops and refining, quests, chat,
trading, an offline marketplace, navigation, multi-agent operation, and
reference-client conformance.

Start with **[AGENT-ROADMAP.md](AGENT-ROADMAP.md)** and
**[METIN2-AGENT-PLATFORM-RECOMMENDATION.md](METIN2-AGENT-PLATFORM-RECOMMENDATION.md)**.

<!-- agent-status:start -->
### Agent capability status

Machine-generated from [`agent-harness/capabilities.json`](agent-harness/capabilities.json)
(ledger schema 3, source commit `5f2f369539b7ee7cc395a0443d571791a354c823`,
generated 2026-08-23T06:45:42Z) by `python3 agent-harness/render_agent_status.py`.
Hand edits between the markers are overwritten and CI rejects stale bytes. Evidence and
strict-benchmark blockers stay in the ledger; this block copies stored statuses verbatim
and never derives or upgrades a claim.

Stored verdicts: 50 scenarios, 0 strict-benchmark eligible.

Dimension status counts (raw ledger statuses):

| status | implementation | unit_tests | live_server_dispatch | graphical_observer | exact_reference_client_comparison |
| ---  | ---: | ---: | ---: | ---: | ---: |
| implemented | 39 | 0 | 0 | 0 | 0 |
| not_implemented | 11 | 0 | 0 | 0 | 0 |
| passed | 0 | 39 | 33 | 7 | 0 |
| failed | 0 | 0 | 0 | 1 | 0 |
| blocked | 0 | 0 | 0 | 0 | 0 |
| not_exercised | 0 | 0 | 1 | 2 | 0 |
| not_run | 0 | 11 | 12 | 36 | 50 |
| historical_observation | 0 | 0 | 4 | 4 | 0 |

Per-scenario raw statuses. Codes: `impl` implemented, `not-impl` not_implemented,
`pass` passed, `FAIL` failed, `blocked` blocked, `not-ex` not_exercised,
`not-run` not_run, `hist` historical_observation; a trailing `*` marks stored
strict-benchmark eligibility.

| scenario | implementation | unit_tests | live_server_dispatch | graphical_observer | exact_reference_client_comparison |
| ---  | --- | --- | --- | --- | --- |
| active_toggle_passive_skills | not-impl | not-run | not-run | not-run | not-run |
| affect_lifecycle | impl | pass | pass | not-run | not-run |
| authentication_world_entry | impl | pass | hist | hist | not-run |
| autohunt_looting | impl | pass | pass | not-ex | not-run |
| autohunt_nested_recovery | impl | pass | pass | not-run | not-run |
| chat_whisper | not-impl | not-run | not-run | not-run | not-run |
| collision_safe_movement | impl | pass | pass | pass | not-run |
| consumable_cooldown_boundaries | impl | pass | pass | not-run | not-run |
| consumable_full_resource_rejection | impl | pass | pass | not-run | not-run |
| consumable_inventory_exhaustion | impl | pass | pass | not-run | not-run |
| consumable_restart_persistence | impl | pass | pass | not-run | not-run |
| consumable_stale_handle_rejection | impl | pass | pass | not-run | not-run |
| direct_exchange | not-impl | not-run | not-run | not-run | not-run |
| foot_autohunt | impl | pass | pass | hist | not-run |
| hp_consumable_use | impl | pass | pass | not-run | not-run |
| inventory_equip | impl | pass | pass | pass | not-run |
| inventory_full | impl | pass | pass | not-run | not-run |
| inventory_identical_ambiguity | impl | pass | not-ex | not-run | not-run |
| inventory_merge_stack | impl | pass | pass | not-run | not-run |
| inventory_move | impl | pass | pass | not-run | not-run |
| inventory_reject_incompatible_merge | impl | pass | pass | not-run | not-run |
| inventory_session_persistence | impl | pass | pass | not-run | not-run |
| inventory_snapshot_completeness | impl | pass | pass | not-run | not-run |
| inventory_split_stack | impl | pass | pass | not-run | not-run |
| inventory_stale_handle | impl | pass | pass | not-run | not-run |
| inventory_unequip | impl | pass | pass | pass | not-run |
| item_use | impl | pass | not-run | not-run | not-run |
| knowledge_artifact_generation_loading | impl | pass | pass | not-run | not-run |
| metin_stones | not-impl | not-run | not-run | not-run | not-run |
| mounted_autohunt | impl | pass | pass | pass | not-run |
| mounted_warrior_one_hand_melee | impl | pass | pass | pass | not-run |
| movement_stop | impl | pass | pass | pass | not-run |
| multi_session_orchestration | not-impl | not-run | not-run | not-run | not-run |
| multi_victim_resolution | impl | pass | pass | not-run | not-run |
| normal_private_shops | not-impl | not-run | not-run | not-run | not-run |
| npc_dialogs | not-impl | not-run | not-run | not-run | not-run |
| npc_shops | not-impl | not-run | not-run | not-run | not-run |
| offline_marketplace | not-impl | not-run | not-run | not-run | not-run |
| packet_derived_player_state | impl | pass | hist | not-run | not-run |
| pickup | impl | pass | pass | not-ex | not-run |
| push_synchronization | impl | pass | pass | not-run | not-run |
| quests | not-impl | not-run | not-run | not-run | not-run |
| reconnect | not-impl | not-run | not-run | not-run | not-run |
| reserve_floor_protection | impl | pass | pass | not-run | not-run |
| revival | impl | pass | pass | FAIL | not-run |
| session_soak | impl | pass | pass | not-run | not-run |
| sp_consumable_use | impl | pass | pass | not-run | not-run |
| target_selection | impl | pass | hist | hist | not-run |
| unarmed_normal_melee | impl | pass | hist | hist | not-run |
| warrior_one_hand_sword_combo | impl | pass | pass | pass | not-run |
<!-- agent-status:end -->

Public, source-independent checks:

```sh
python3 agent-harness/public_tree_secret_check.py
python3 agent-harness/check_shell_syntax.py
python3 agent-harness/validate_capabilities.py
python3 agent-harness/render_agent_status.py --check
python3 -m unittest discover -s agent-harness -p 'test_*.py'
python3 -m unittest discover -s linux-port -p 'test_*.py'
python3 -m unittest discover -s linux-port/docker/agent-mcp -p 'test_*.py'
```

The private Windows lane supplies the proprietary exact client/source inputs,
graphical observer, and live-server evidence that public CI intentionally skips.
Any fixture credentials ever published in plaintext must be rotated or deleted;
removing them from the current tree does not remove them from Git history.

---

## The legal situation, up front

**Metin2 belongs to Ymir Interactive and Webzen. It does not belong to this
project, and this project cannot give you permission to use it.**

This repository contains **only tooling** — the port, the packaging, the panel —
and that tooling is MIT licensed. It contains **no game files and no game
source**. Everything this project changes in the game server is a single 145 KB
patch touching 37 files; the code it patches is fetched at install time from its
own publisher's link.

Running a private server is very likely a copyright infringement wherever you
live. Small private servers are generally left alone; that is a risk you accept,
not a permission anyone here grants. Do not charge money for access and do not
present yourself as official. See [NOTICE.md](NOTICE.md) for the full breakdown
of what the licence covers.

---

## What you need

| | |
|---|---|
| **Host** | Ubuntu 22.04/24.04 or Debian 12/13, root access. Windows 10/11 with Docker Desktop works for a local-only server. |
| **Architecture** | **x86 (Intel/AMD)**. The game server is 32-bit x86 code from 2014 and cannot run on ARM. |
| **Resources** | 4 GB RAM, 40 GB disk (8 GB RAM during the first build) |
| **Address** | **an IPv4 address** — Metin2 is from 2004 and cannot work over IPv6 alone |
| **Setup time** | 10–25 minutes for the first build, seconds after |
| **Prior knowledge** | none |

You also need a **Windows machine to play on**. The game client is Windows-only.

The server files themselves (roughly 2 GB, containing the game server source and
the Windows client) are **not in this repository** — see
[Why the game files are not here](#why-the-game-files-are-not-here). The install
scripts fetch them for you, when the share they come from is willing.

---

## Getting started

The step-by-step version for someone who has never done this is
**[TUTORIAL.md](TUTORIAL.md)**, and if you ever want to wipe the machine and
begin again, **[UNINSTALL.md](UNINSTALL.md)**. The short version:

### Linux — one command

```sh
curl -fsSL https://raw.githubusercontent.com/AzzlackSyndicate/metin2-singleplayer-serverfiles-linux/main/installer/install.sh | sudo sh
```

Checks the machine, installs Docker, assembles the server, builds it, starts it,
opens the firewall, and prints the panel address and a generated password. Safe
to run twice. With `--domain` and `--email` it also gets a Let's Encrypt
certificate and puts the panel on HTTPS.

### Windows — one command

```powershell
irm https://raw.githubusercontent.com/AzzlackSyndicate/metin2-singleplayer-serverfiles-linux/main/installer/install.ps1 | iex
```

The same thing, but everything binds to `127.0.0.1`: no port is opened, no
firewall rule is created, and nobody else can join. It is for playing alone.

### Or by hand, from a checkout

```sh
curl -fsSL https://get.docker.com | sh      # Docker's official installer
./linux-port/fetch-sources.sh               # fetch upstream, apply the port, stage the context
cd linux-port/docker
cp .env.example .env && nano .env           # public IP + two passwords
docker compose up -d --build
```

Full walkthrough: **[linux-port/docker/README.md](linux-port/docker/README.md)**.

### Then

Open `http://YOUR-SERVER-IP:7788` for the panel. If you gave the installer a
domain, it is on HTTPS at that name instead.

---

## How this repository is laid out

```
files/                  THE SHARED MATERIAL — panel, item index, server-files profile
  admin_panel.py          the web admin panel, one Flask file
  items.json favicon.png  panel assets
  packs/tmp4-r40250.pack  the server-files profile: rate maths and client preparation
  web_admin_schema.sql    the two database tables the panel adds
  web_admin.quest         the in-game side of the panel — compiled into the game image
  speed_boost.quest       a standalone server-wide speed buff — NOT installed by anything here
  README.md               what is in here and how the panel is configured
  PACKS.md                the pack-profile format
  ADD_SQL_BINDING.md      mysql_direct_query: the one feature in the port patch
  ADDING_SHOP_ITEMS.md    how NPC shop prices actually work

installer/              THE ONE-COMMAND INSTALLERS
  install.sh              Linux. Publishes the game ports and opens the firewall.
  install.ps1             Windows. Binds 127.0.0.1 only; creates no firewall rule.

linux-port/             THE PORT — write-ups, the patch, then packaging
  patches/0001-r40250-linux-port.patch    the port, plus one labelled feature: 119 KB, 30 files
  fetch-sources.sh        fetch the upstream package, apply the patch, stage the context
  README.md               why, how, and how far it got
  PORT40250.md            what the port does to the source, and why
  RUNTIME.md              preparing the runtime tree and database, by hand
  FDWATCH-BUG.md          the kqueue-to-epoll work, in detail
  PLAYTEST.md             the first real client login
  VPS-DEPLOYMENT.md       a sanitised worked example of a real deployment
  client/serverinfo.py    client-side config template
  docker/                 the compose stack (its own README, its own .env.example)

LICENSE  NOTICE.md  CONTRIBUTING.md  TUTORIAL.md
UPDATING.md             taking a new version
UNINSTALL.md            removing it completely, and starting over
```

**`files/` is not a leftover.** The Docker build copies out of it —
`linux-port/docker/prepare-context.sh` reads `files/admin_panel.py`,
`files/items.json`, `files/favicon.png`, `files/web_admin_schema.sql` and
`files/packs/tmp4-r40250.pack` directly, and fails if the first is missing.
There is exactly one copy of the panel and exactly one copy of the rate
arithmetic. That is deliberate: the same pack file is in use on a production
server outside this repository, so nothing can drift if there is nothing to
drift.

The directory name is historical and mildly misleading, but **nothing in it may
be renamed or moved without changing `prepare-context.sh` in the same commit.**

---

## Why the game files are not here

`Client/`, `Source/` and `FreeBSD/` will appear in your working copy once you
have the full server-file package, but they are `.gitignore`d and never
committed.

The reason is licensing first: those are Webzen's game assets and a
redistributed third-party server package. They are not ours to publish. Size
confirms it — `Client/` alone is 1.6 GB, four individual files are over GitHub's
100 MB hard limit, and the total is well past what Git LFS's free tier can carry.

So there is **no release archive of this project containing the game, and there
never will be one.** The repository holds the port and the tooling. Everything
else is assembled on your machine at install time by
`linux-port/fetch-sources.sh`, which downloads the upstream r40250 package,
verifies it against a recorded SHA-256 baseline, applies the patch and fills in
the Docker build context. If you already have the archive, point
`M2_SRC_ARCHIVE` at it and nothing is downloaded.

### The download is currently failing

The upstream package is published as a MEGA share, and **that share is over its
bandwidth quota right now**. MEGA answers `509 (over quota)` and the download
does not complete. `fetch-sources.sh` recognises this and says so plainly
instead of retrying forever, but it cannot work around it.

Until the quota resets or the link is replaced, you need the archive by other
means and must supply it yourself:

```sh
M2_SRC_ARCHIVE=/path/to/serverfiles.zip ./linux-port/fetch-sources.sh
```

This is the normal condition of an anonymous file share, not a temporary
accident, and one day the link will stop working for good.

---

## Supported server files

| Profile | What it is |
|---|---|
| `packs/tmp4-r40250.pack` | **[40250] Reference Serverfile** by TMP4 — a reconstruction of the official 2014 r40250 files. This is the only package this project targets. |

The port is a patch against that exact source tree, checked against a recorded
hash before it is applied, so a different package would need its own port rather
than just its own profile. [files/PACKS.md](files/PACKS.md) describes the profile
format.

---

## Known limits

Stated here rather than buried, because they change whether this is useful to
you:

- **Teleport and running speed only work while the character is in game.** Both
  work by writing a row into `web_admin_queue` for an in-game quest to pick up.
  The quest is compiled into the game image and the `mysql_direct_query` binding
  it needs is in the port patch, so the chain is there — but neither action can
  be faked in the database for a character who is offline, so for those the
  panel refuses and says why rather than queueing something nobody will run.
  Items, yang and levels work either way. See
  [files/ADD_SQL_BINDING.md](files/ADD_SQL_BINDING.md), including how to check
  the in-game helper is alive without a game client.
- **Teleport is the one action nobody has confirmed from a game client.** Items,
  yang, levels and running speed have been exercised on a live server and do
  what they say. The teleport path is the same one they take and the cores show
  it running, but "the character ended up over there" has been reasoned about,
  not watched.
- **Game master ranks: granting is instant, removing is not.** A rank is a row
  in `common.gmlist`, which the game reads when it boots. The panel writes the
  row and then asks the game container to make the server re-read the table, so
  a grant reaches a character who is already logged in. A removal does not: the
  server re-applies ranks only for the characters still in the list, so anybody
  just taken out of it keeps the commands until their next login.
- **The panel runs on Flask's development server.** Fine for the few people
  administering a private server; not a public web server. The Linux installer
  puts nginx in front of it when you give it a domain, which takes the worst
  edges off.
- **Changing server rates restarts the game.** The game reads them once at
  startup. Anyone playing is dropped for well under a minute.
- **The port is 32-bit.** The server builds `-m32`, as the original does. Moving
  to 64-bit is tempting and risky for 2014-era code.
- **x86 only.** No ARM, for the same reason. The installers check and stop early
  with an explanation.
- **IPv6-only hosts will not work.** The game protocol predates IPv6 support.
- **The upstream download is unreliable** — see above.

---

## Contributing

There is a production server on one side and a container stack on the other, so
"how do I change something without breaking either" has a real answer:
[CONTRIBUTING.md](CONTRIBUTING.md).

## Licence

MIT for the tooling — [LICENSE](LICENSE). The game is not covered and is not
ours — [NOTICE.md](NOTICE.md). Read that before you fork.
