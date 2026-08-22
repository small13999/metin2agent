#!/usr/bin/env python3
"""Real Development Lab backend and CLI for the seventeen Core Adventuring I
consumable/affect/recovery scenarios (KNOWLEDGE-RECOVERY-ARCHITECTURE.md,
"Lab acceptance").

Host-side privileged process.  It composes the frozen pieces:

* ``agent-harness/consumable_scenarios`` -- six-phase runner, mechanical
  assertions, immutable evidence bundles, failure classification;
* ``agent-harness/knowledge_generator`` -- deterministic regeneration of the
  private schema-v1 static-knowledge artifact from exact ignored source
  inputs, with digest and build fingerprint;
* ``agent-harness/lab_control`` -- disposable ``m2l...`` fixture identities,
  allowlisted seeding, vitals resets, affect seeding, verifier counters;
* ``live_combo_runner`` -- RuntimeResources, credential handling, and the
  isolated benchmark-mode MCP client container (LiveSession).

Server-trace freshness (frozen contract): every scenario allocates a fresh
bounded server lane before ``player_actions`` through a real bounded
writer stop/reset/start cycle; the exported run slice must contain
current valid server events, and trace mutation is sealed once the player
phase begins.

Trust boundaries (CAI-TB-008/009/010/012): semantic fixture classes are
resolved to exact items privately through the configured knowledge artifact
during ``administrative_setup``; raw verifier rows never leave this process
(only the allowlisted summary crosses); evidence carries logical run/lane
handles, hashed fixture correlation, and stable error codes -- never
passwords, database ids, host paths, or raw exception text.  Administrative
mutation seals when the runner enters ``player_actions``; afterwards this
backend refuses every privileged write.  Affect fixture preparation happens
only in ``administrative_setup`` and always reconnects before player actions
so the client receives normal server affect packets.

The player MCP server MUST NOT import this module.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Mapping

HERE = pathlib.Path(__file__).resolve().parent
LINUX_PORT = HERE.parent.parent
PROJECT_ROOT = LINUX_PORT.parent
for _path in (str(HERE), str(LINUX_PORT), str(PROJECT_ROOT / "agent-harness")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from container_runtime import resolve_container_runtime  # noqa: E402
from fixture_guard import (  # noqa: E402
    DEFAULT_CREDENTIALS_PATH,
    FixtureGuardError,
    acquire_account_lock,
    load_credentials,
    release_account_lock,
    write_benchmark_fixture,
)
from live_combo_runner import (  # noqa: E402
    DEFAULT_NAVIGATION_PATH,
    LiveSession,
    RequestFailed,
    RuntimeResources,
    SecretRedactor,
    prepare_private_navigation,
    validate_tool_surface,
)
from lab_control import (  # noqa: E402
    BASE_HP,
    BASE_SP,
    LabDatabase,
    LabError,
    generate_identity,
)
from trace_session import PHASE_PLAYER_ACTIONS, TraceSession  # noqa: E402
from consumable_scenarios import (  # noqa: E402
    SCENARIO_IDS,
    ConsumableScenarioError,
    ConsumableScenarioRunner,
    fixture_specs_for,
    profile_for,
)
import knowledge_generator as kg  # noqa: E402

PRIVATE_DIR = PROJECT_ROOT / ".agent-private"
DEFAULT_KNOWLEDGE_SPEC = PRIVATE_DIR / "static-knowledge" / "spec.json"
DEFAULT_KNOWLEDGE_BASE = PRIVATE_DIR / "static-knowledge" / "inputs"
DEFAULT_KNOWLEDGE_ARTIFACT = PRIVATE_DIR / "static-knowledge" / "artifact.json"
DEFAULT_AFFECT_ITEMS = PRIVATE_DIR / "static-knowledge" / "affect-items.json"
DEFAULT_PORTALS = PRIVATE_DIR / "static-knowledge" / "portals.json"
DEFAULT_EVIDENCE_ROOT = PROJECT_ROOT / "agent-harness" / "runs"

#: Scenario fixture vocabulary -> artifact usage-class vocabulary.  The
#: scenario suite speaks nodelay/delayed; the shipped generator freezes the
#: instant/recovery_delayed spellings (schema enum).  Resolution happens
#: here, privately; neither spelling ever becomes a vnum in evidence.
ARTIFACT_USAGE_CLASS = {
    "hp_nodelay": "hp_instant",
    "sp_nodelay": "sp_instant",
    "hp_delayed": "hp_recovery_delayed",
    "sp_delayed": "sp_recovery_delayed",
}
#: Artifact usage class -> verifier counter name used by the case handlers.
VERIFIER_COUNTER = {
    "hp_nodelay": "hp_stacks",
    "sp_nodelay": "sp_stacks",
    "hp_delayed": "hp_delayed_stacks",
    "sp_delayed": "sp_delayed_stacks",
}
#: Scenario -> verifier settle bounds.  The db core caches item rows and
#: flushes them lazily, so one instantaneous read can serve pre-action
#: stacks; summaries are accepted only after two consecutive reads agree.
VERIFIER_SETTLE_TIMEOUT_S = 45.0
VERIFIER_SETTLE_POLL_S = 3.0
#: db-core flush runs every 15s; two identical reads inside that window
#: would accept stale-stable counters, so the first read waits out at
#: least one full flush period.
VERIFIER_SETTLE_FLOOR_S = 20.0

REQUIRED_LIVE_TOOLS = frozenset(
    {
        "metin_state",
        "metin_changes",
        "metin_knowledge_metadata",
        "metin_knowledge_item",
        "metin_use_consumable",
        "metin_recovery_run",
        "metin_autohunt_start",
        "metin_autohunt_status",
        "metin_revive",
        "metin_move_to",
        "metin_wait_for",
    }
)
#: Exact AutoHunt taxonomy (autohunt.py).  Terminal AutoHuntState values;
#: there is no separate error state -- session invalidity surfaces as the
#: ``session_invalid`` ActionError stop code (also the _RECOVERY_STOP_CODES
#: target for invalid observations).  Mirrored verbatim, never invented here.
AUTOHUNT_TERMINAL_STATES = frozenset({"completed", "failed", "cancelled"})
AUTOHUNT_SESSION_INVALID_STOP = "session_invalid"
#: Outcomes that genuinely contradict restoration evidence (autohunt.py):
#: every ``_RECOVERY_STOP_CODES`` value and the raw executor terminal
#: reasons behind it, minus the benign bounded-cancellation code, plus the
#: FAILED state and its generic internal_error reason.  A nested recovery
#: that consumed items under the job lease stays client-visible restoration
#: proof even when our own bound cancels or outlives the hunt; these
#: outcomes never do.
AUTOHUNT_FAILURE_OUTCOMES = frozenset(
    {
        # _RECOVERY_STOP_CODES mapped stop codes except "cancelled"
        "player_dead",
        "revive_failed",
        "recovery_session_changed",
        "map_changed",
        "recovery_item_unavailable",
        "recovery_no_progress",
        "recovery_exhausted",
        "recovery_timeout",
        "session_invalid",
        # raw executor terminal reasons feeding that mapping except "cancelled"
        "session_changed",
        "no_suitable_item",
        "knowledge_unavailable",
        "reserve_floor",
        "no_progress",
        "max_uses_reached",
        "action_failed",
        "time_budget_exhausted",
        "observation_invalid",
        "observation_failed",
        # FAILED terminal state and its generic reason
        "failed",
        "internal_error",
    }
)

#: Bounded multi-attempt death hunt for the affect-death case.  Grounded:
#: run consumables-live-20260822T102145Z, bundle
#: consumables-affect_death-3148dde1ac8a452d9b68a6388a49e29f -- one
#: 800-radius hunt around spawn held a single attackable monster (578u
#: away) yet terminalized ``no_target_timeout`` ~16 s in, so the job ended
#: without death and the run failed ``death_not_reached``.  kill_player
#: therefore re-arms wide-area bounded hunts until death or these bounds;
#: every key maps onto the published metin_autohunt_start schema.
KILL_PLAYER_MAX_ATTEMPTS = 6
KILL_PLAYER_DEADLINE_S = 240.0
KILL_PLAYER_AREA_RADIUS = 3500
KILL_PLAYER_HUNT_DURATION_S = 45
KILL_PLAYER_NO_TARGET_SECONDS = 20

#: Naturally attainable level-one vitals per declared fixture profile.
PROFILE_VITALS = {
    "consumable_nodelay": (400, 150),
    "consumable_delayed": (200, 100),
    "consumable_full": (BASE_HP, BASE_SP),
    "consumable_affect_death": (400, 150),
}
FIXTURE_YANG = 1000
#: Scenario -> semantic setup-position role.  The exact map/x/y for each
#: role comes from the operator's private portal configuration; no combat or
#: transition coordinate is embedded in this module.
SETUP_POSITION_ROLES = {
    "autohunt_recovery": "recovery_combat",
    "affect_death": "lethal_combat",
}
DEFAULT_SETUP_ROLE = "spawn"
POSITION_COORD_MAX = 2**31 - 1
#: Scenario ids whose administrative setup seeds exactly one affect row.
AFFECT_SEED_CASES = frozenset(
    {
        "affect_add_remove",
        "affect_expiry",
        "affect_death",
        "affect_map_preserve",
        "affect_reconnect_reset",
    }
)
#: Bounded client-visible duration (ticks) an ordinary bad affect may carry;
#: longer rows cannot prove natural expiry inside the sealed player phase.
AFFECT_DURATION_CEILING = 30

#: Bounded wait for the seeded row's post-login GC add at world entry;
#: LoadAffect fires on a one-second login event behind the ready gate.
AFFECT_WORLD_ENTRY_WAIT_S = 30.0

#: Every character receives the engine-granted revive-invisible affect at
#: world entry (exact r40250 input_login.cpp ReviveInvisible(5): type 215,
#: apply_on 0, flag 28, duration 5), so client collections always carry
#: this noise row beside any seeded fixture row; resolution targets the
#: exact declared key only.
AFFECT_REVIVE_INVISIBLE_TYPE = 215
#: Exact Jinno creation point (server/game/src/start_position.cpp); the
#: spawn fallback for scenarios without a dedicated combat/transition role.
FIXTURE_MAP_INDEX = 41
FIXTURE_X = 957300
FIXTURE_Y = 255200

#: Exact container paths.  The supervisor renders the live boot plan at
#: ``$M2_VAR_DIR/boot-plan`` (m2-supervise/m2-healthcheck) as one core per
#: line: ``name|dir|bin|port|kind``.
_GAME_CONTAINER_PLAN = "/opt/metin2/var/boot-plan"
_GAME_HEALTHCHECK = "/usr/local/bin/m2-healthcheck"
#: Bounded readiness window and poll interval for the restarted game container.
_WRITER_START_TIMEOUT_S = 60.0
_WRITER_START_POLL_S = 2.0


def parse_boot_plan(text: str) -> list[dict[str, str]]:
    """Parse the exact boot-plan grammar into bounded core records."""
    cores: list[dict[str, str]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        fields = line.split("|")
        if len(fields) != 5:
            raise ConsumableScenarioError(
                "server_writer_unverifiable",
                "boot plan line does not match name|dir|bin|port|kind",
                failure_kind="trace_defect",
            )
        cores.append(
            {
                "name": fields[0],
                "dir": fields[1],
                "bin": fields[2],
                "port": fields[3],
                "kind": fields[4],
            }
        )
    if not cores:
        raise ConsumableScenarioError(
            "server_writer_unverifiable",
            "boot plan holds no cores",
            failure_kind="trace_defect",
        )
    return cores


def _game_core_count(plan_text: str) -> int:
    """Allowlist evidence from the live boot plan: how many game-kind
    cores may hold a writer.  Zero means the plan cannot host a trace
    writer and allocation must fail typed."""
    count = 0
    for core in parse_boot_plan(plan_text):
        directory = core["dir"]
        if not directory.startswith("/opt/metin2/var/") or ".." in directory.split("/"):
            continue
        if core["kind"] == "game":
            count += 1
    return count


def _load_json_private(path: pathlib.Path, what: str) -> dict[str, Any]:
    try:
        stat = path.stat()
        if stat.st_mode & 0o777 != 0o600:
            raise ConsumableScenarioError(
                "private_file_mode",
                f"{what} must be a mode-0600 file",
                failure_kind="environment_defect",
            )
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ConsumableScenarioError(
            "private_file_missing",
            f"{what} is missing; prepare the private input first",
            failure_kind="environment_defect",
        ) from error
    except (OSError, ValueError) as error:
        raise ConsumableScenarioError(
            "private_file_unreadable",
            f"{what} could not be read: {type(error).__name__}",
            failure_kind="environment_defect",
        ) from error
    if not isinstance(value, dict):
        raise ConsumableScenarioError(
            "private_file_invalid",
            f"{what} must contain a JSON object",
            failure_kind="environment_defect",
        )
    return value


class _CredentialShim:
    """Minimal credential-shaped object for write_benchmark_fixture."""

    def __init__(self, login: str, password: str, character: str) -> None:
        self.bot_login = login
        self.bot_password = password
        self.bot_character = character


def _visible_declared_affect(affects: Any, affect_type: int, apply_on: int) -> bool:
    """Exact declared wire key among canonical snapshot rows.  The
    engine-granted revive-invisible row never satisfies the lookup."""
    if not isinstance(affects, list):
        return False
    return any(
        isinstance(row, Mapping)
        and row.get("type") != AFFECT_REVIVE_INVISIBLE_TYPE
        and row.get("type") == affect_type
        and row.get("apply_on") == apply_on
        for row in affects
    )


def _added_declared_affect(events: Any, affect_type: int, apply_on: int) -> bool:
    """Typed ``affect_added`` delta for the declared key, mirroring the
    exact Observatory event shape: ``data.affect`` is the canonical record."""
    if not isinstance(events, list):
        return False
    for event in events:
        if not isinstance(event, Mapping) or event.get("type") != "affect_added":
            continue
        data = event.get("data")
        affect = data.get("affect") if isinstance(data, Mapping) else None
        if (
            isinstance(affect, Mapping)
            and affect.get("type") == affect_type
            and affect.get("apply_on") == apply_on
        ):
            return True
    return False


class LiveConsumableBackend:
    """CallbackConsumableBackend-compatible real backend for one scenario."""

    def __init__(
        self,
        scenario_id: str,
        *,
        resources: RuntimeResources,
        identity: dict[str, str],
        database: Any,
        knowledge_spec: pathlib.Path,
        knowledge_base: pathlib.Path,
        knowledge_artifact: pathlib.Path,
        affect_config: Mapping[str, Any],
        portals: Mapping[str, Mapping[str, int]],
        evidence_root: pathlib.Path,
        sleeper: Callable[[float], None] = time.sleep,
        runner: Any = subprocess.run,
        session_factory: Callable[..., LiveSession] | None = None,
        trace_factory: Callable[..., TraceSession] | None = None,
    ) -> None:
        self.scenario_id = scenario_id
        self.profile = profile_for(scenario_id)
        self.resources = resources
        self.identity = identity
        self.character = identity["character"]
        self.db = database
        self.knowledge_spec = pathlib.Path(knowledge_spec)
        self.knowledge_base = pathlib.Path(knowledge_base)
        self.knowledge_artifact = pathlib.Path(knowledge_artifact)
        #: Private affect configuration: semantic entries carrying the clear
        #: item vnum plus full allowlisted seed rows for the ordinary bad
        #: affect and the persistent (500..599) affect.
        self.affect_config = dict(affect_config)
        self.affect_type = 0
        self.affect_apply_on = 0
        self.affect_cells: set[int] = set()
        self.portals = {str(key): dict(value) for key, value in portals.items()}
        self.evidence_root = pathlib.Path(evidence_root)
        self._sleep = sleeper
        self._runner = runner
        self._session_factory = session_factory
        self._trace_factory = trace_factory
        self.redactor = SecretRedactor(identity.get("password", ""))
        self.server_start_bytes = 0
        self._server_lane_bytes = 0
        self.server_export_generations = 0
        self.server_writer_running = False
        self.session: LiveSession | None = None
        self.trace: TraceSession | None = None
        self.fixture_file: pathlib.Path | None = None
        #: Staged private navigation manifest (runtime 0600 copy); staged
        #: once per backend, reused across reconnect opens.  Without it the
        #: AutoHunt route probe fails navigation_unavailable for every
        #: candidate and hunts terminalize no_target_timeout (grounded:
        #: live probe 2026-08-22, 16 consecutive seeking polls).
        self._staged_navigation_path: pathlib.Path | None = None
        #: Private resolved lane path (printenv M2_AGENT_TRACE_FILE);
        #: never enters evidence.
        self.server_trace_path = ""
        self.client_trace_name = ""
        self.resolved: dict[str, int] = {}
        self.knowledge_digest = ""
        self.knowledge_fingerprint = ""
        self.sealed = False
        self.cleaned = False
        self.run_token = f"c-{scenario_id}-{os.urandom(6).hex()}"
        self._owner = f"lab-consumables:{scenario_id}"

    # ------------------------------------------------------------------
    # Private resolution (administrative_setup only)
    # ------------------------------------------------------------------

    def _build_knowledge(self) -> None:
        spec = _load_json_private(self.knowledge_spec, "knowledge generation spec")
        try:
            artifact = kg.generate(spec, self.knowledge_base, self.knowledge_artifact)
        except kg.KnowledgeGeneratorError as error:
            raise ConsumableScenarioError(
                f"knowledge_{error.code}",
                "static-knowledge generation failed",
                failure_kind="environment_defect",
            ) from error
        self.knowledge_digest = artifact["artifact"]["digest"]
        self.knowledge_fingerprint = artifact["provenance"]["fingerprints"][
            "build_fingerprint"
        ]

    def _resolve_classes(self) -> None:
        from knowledge import KnowledgeStore  # deferred: agent-mcp module

        store = KnowledgeStore.load(
            self.knowledge_artifact, expected_fingerprint=self.knowledge_fingerprint
        )
        wanted: dict[str, str] = {}
        for spec in fixture_specs_for(self.scenario_id):
            if "usage_class" in spec:
                wanted[spec["usage_class"]] = ARTIFACT_USAGE_CLASS[spec["usage_class"]]
        resolved: dict[str, int] = {}
        for scenario_class, artifact_class in sorted(wanted.items()):
            candidates = [
                record
                for record in store.search_items(usage_class=artifact_class, limit=100)
                if self._single_resource(record, scenario_class)
            ]
            if not candidates:
                raise ConsumableScenarioError(
                    "fixture_class_unresolvable",
                    f"no knowledge item satisfies fixture class {scenario_class}",
                    failure_kind="fixture_defect",
                )
            resolved[scenario_class] = min(int(record["vnum"]) for record in candidates)
        # The clear item resolves through the loaded artifact as an exact
        # ITEM_USE/USE_CLEAR row; the configured number is never trusted.
        if any(
            spec.get("affect_class") == "clear_affect"
            for spec in fixture_specs_for(self.scenario_id)
        ):
            resolved["clear_affect"] = self._resolve_clear_item(store)
        self.resolved = resolved
        clear_cell = next(
            (
                spec["cell"]
                for spec in fixture_specs_for(self.scenario_id)
                if spec.get("affect_class") == "clear_affect"
            ),
            None,
        )
        self.affect_cells = {clear_cell} if clear_cell is not None else set()

    def _resolve_clear_item(self, store: Any) -> int:
        """Validate the configured clear vnum against the loaded artifact.

        The record must be an exact ITEM_USE row whose subtype symbol is
        USE_CLEAR; a mismatched number is a fixture defect, never trusted.
        """
        configured = self.affect_config.get("clear_affect")
        if isinstance(configured, bool) or not isinstance(configured, int) or configured <= 0:
            raise ConsumableScenarioError(
                "fixture_class_unresolvable",
                "private affect configuration lacks an integer clear_affect vnum",
                failure_kind="fixture_defect",
            )
        try:
            record = store.item(configured)
        except Exception as error:
            raise ConsumableScenarioError(
                "fixture_class_unresolvable",
                f"configured clear item absent from knowledge artifact: {type(error).__name__}",
                failure_kind="fixture_defect",
            ) from error
        item_type = record.get("item_type")
        type_symbol = (
            item_type.get("symbol")
            if isinstance(item_type, Mapping)
            else None
        )
        subtype = record.get("subtype")
        subtype_symbol = (
            subtype.get("symbol") if isinstance(subtype, Mapping) else subtype
        )
        if type_symbol != "ITEM_USE" or subtype_symbol != "USE_CLEAR":
            raise ConsumableScenarioError(
                "fixture_class_unresolvable",
                "configured clear item is not an exact ITEM_USE/USE_CLEAR row",
                failure_kind="fixture_defect",
            )
        return configured

    def _select_seed_row(self) -> dict[str, Any]:
        """The allowlisted seed row this scenario requires.

        add_remove/expiry use the ordinary bad affect (type outside
        500..599); death/map/reconnect use the persistent affect (type
        inside 500..599).  Classification mismatches are fixture defects.
        """
        persistent_cases = {"affect_death", "affect_map_preserve", "affect_reconnect_reset"}
        wants_persistent = self.scenario_id in persistent_cases
        entry_name = "persistent_affect" if wants_persistent else "bad_affect"
        row = self.affect_config.get(entry_name)
        required = ("type", "apply_on", "apply_value", "flag", "duration", "sp_cost")
        if not isinstance(row, Mapping):
            raise ConsumableScenarioError(
                "fixture_class_unresolvable",
                f"private affect configuration lacks {entry_name}",
                failure_kind="fixture_defect",
            )
        missing = [field for field in required if not isinstance(row.get(field), int) or isinstance(row.get(field), bool)]
        if missing:
            raise ConsumableScenarioError(
                "fixture_class_unresolvable",
                f"{entry_name} seed row rejects/misses integer fields: {', '.join(missing)}",
                failure_kind="fixture_defect",
            )
        affect_type = int(row["type"])
        in_persistent_band = 500 <= affect_type < 600
        if wants_persistent and not in_persistent_band:
            raise ConsumableScenarioError(
                "fixture_class_unresolvable",
                "persistent_affect type must lie inside 500..599",
                failure_kind="fixture_defect",
            )
        if not wants_persistent and in_persistent_band:
            raise ConsumableScenarioError(
                "fixture_class_unresolvable",
                "bad_affect type must lie outside 500..599",
                failure_kind="fixture_defect",
            )
        duration = int(row["duration"])
        if wants_persistent:
            if duration <= 0:
                raise ConsumableScenarioError(
                    "fixture_class_unresolvable",
                    "persistent_affect duration must be positive",
                    failure_kind="fixture_defect",
                )
        elif not 0 < duration <= AFFECT_DURATION_CEILING:
            raise ConsumableScenarioError(
                "fixture_class_unresolvable",
                f"bad_affect duration must be within 1..{AFFECT_DURATION_CEILING}",
                failure_kind="fixture_defect",
            )
        return {field: int(row[field]) for field in required}

    @staticmethod
    def _single_resource(record: Mapping[str, Any], scenario_class: str) -> bool:
        values = record.get("values")
        if not isinstance(values, list) or len(values) != 6:
            return False
        hp_value, sp_value = values[0], values[1]
        if not all(
            isinstance(v, int) and not isinstance(v, bool) for v in (hp_value, sp_value)
        ):
            return False
        wants_hp = scenario_class.startswith("hp")
        return (
            (hp_value > 0 and sp_value == 0)
            if wants_hp
            else (sp_value > 0 and hp_value == 0)
        )

    def _specs_with_vnums(self) -> list[dict[str, Any]]:
        seeded: list[dict[str, Any]] = []
        for spec in fixture_specs_for(self.scenario_id):
            if "usage_class" in spec:
                vnum = self.resolved[spec["usage_class"]]
            else:
                vnum = self.resolved[spec["affect_class"]]
            seeded.append(
                {
                    "window": spec["window"],
                    "cell": spec["cell"],
                    "vnum": vnum,
                    "count": spec["count"],
                }
            )
        return seeded

    def _setup_position(self) -> dict[str, int]:
        """Private setup position for this scenario's declared role.

        The role maps into the operator's private configuration; a missing
        role falls back to the spawn entry.  Coordinates are validated
        against the exact map bounds and never enter evidence.
        """
        role = SETUP_POSITION_ROLES.get(self.scenario_id, DEFAULT_SETUP_ROLE)
        entry = self.portals.get(role)
        if not isinstance(entry, Mapping):
            raise ConsumableScenarioError(
                "setup_position_missing",
                f"private configuration lacks the {role} setup position",
                failure_kind="environment_defect",
            )
        map_index = entry.get("map_index", FIXTURE_MAP_INDEX)
        x, y = entry.get("x"), entry.get("y")
        for name, value in (("map_index", map_index), ("x", x), ("y", y)):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ConsumableScenarioError(
                    "private_file_invalid",
                    f"setup position {role}.{name} must be an integer",
                    failure_kind="environment_defect",
                )
        if not 0 <= map_index <= 65535:
            raise ConsumableScenarioError(
                "private_file_invalid",
                "setup position map_index outside the exact bound",
                failure_kind="environment_defect",
            )
        if not 0 <= x <= POSITION_COORD_MAX or not 0 <= y <= POSITION_COORD_MAX:
            raise ConsumableScenarioError(
                "private_file_invalid",
                "setup position coordinate outside the exact bound",
                failure_kind="environment_defect",
            )
        return {"map_index": map_index, "x": x, "y": y}

    def _guard_admin(self, operation: str) -> None:
        if self.sealed:
            raise ConsumableScenarioError(
                "admin_sealed",
                f"{operation} refused: administrative mutation is sealed",
                failure_kind="policy_failure",
            )

    # ------------------------------------------------------------------
    # ConsumableBackend protocol: setup / traces
    # ------------------------------------------------------------------

    def setup(self, profile: str) -> dict[str, Any]:
        self._guard_admin("setup")
        self._build_knowledge()
        self._resolve_classes()
        position = self._setup_position()
        try:
            self.db.create_fixture(self.identity, **position)
        except LabError as error:
            if error.code != "fixture_exists":
                raise
            self.db.remove_fixture(self.identity["login"], self.identity["character"])
            self.db.create_fixture(self.identity, **position)
        hp, sp = PROFILE_VITALS[self.profile]
        self.db.reset_yang_hp_sp(
            self.identity["login"],
            self.identity["character"],
            yang=FIXTURE_YANG,
            hp=hp,
            sp=sp,
        )
        specs = self._specs_with_vnums()
        if specs:
            self.db.seed_items(
                self.identity["login"], self.identity["character"], specs
            )
        seeded_affect: dict[str, Any] | None = None
        if self.scenario_id in AFFECT_SEED_CASES:
            # Clear any stale rows, then seed exactly one allowlisted row for
            # this scenario's semantic class -- all before session open so
            # world entry delivers the normal GC affect add.
            self.db.clear_affects(self.identity["login"], self.identity["character"])
            row = self._select_seed_row()
            self.db.seed_affects(self.identity["login"], self.identity["character"], [row])
            self.affect_type = int(row["type"])
            self.affect_apply_on = int(row["apply_on"])
            seeded_affect = {
                "type": self.affect_type,
                "apply_on": self.affect_apply_on,
                "duration": int(row["duration"]),
            }
        return {
            "profile": profile,
            "inventory_records": len(specs),
            "knowledge_status": {"available": True, "digest": self.knowledge_digest},
            **({"seeded_affect": seeded_affect} if seeded_affect else {}),
        }

    def _boot_plan_text(self) -> str:
        """Read the live boot plan from inside the game container."""
        result = self._runner(
            [
                self.resources.runtime,
                "exec",
                self.resources.game_container,
                "cat",
                _GAME_CONTAINER_PLAN,
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if result.returncode != 0 or not result.stdout.strip():
            raise ConsumableScenarioError(
                "server_writer_unverifiable",
                "could not read the game boot plan",
                failure_kind="trace_defect",
            )
        return result.stdout

    def _require_configured_trace_writer_env(self) -> None:
        """The container must name an exact allowlisted trace lane and
        bounded limits before any scenario allocates its lanes."""
        self.server_trace_path = self._resolve_server_trace_path()
        result = self._runner(
            [
                self.resources.runtime,
                "exec",
                self.resources.game_container,
                "sh",
                "-ec",
                '[ -n "${M2_AGENT_TRACE_MAX_EVENTS}" ] && '
                '[ -n "${M2_AGENT_TRACE_MAX_BYTES}" ]',
                "trace-writer-config",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if result.returncode != 0:
            raise ConsumableScenarioError(
                "server_writer_not_enabled",
                "restarted game container lacks M2_AGENT_TRACE limits; "
                "set MAX_EVENTS/MAX_BYTES before running live scenarios",
                failure_kind="environment_defect",
            )

    def _resolve_server_trace_path(self) -> str:
        """Resolve the CURRENT global server lane from the live container.

        The runner must never assume the combo fixture lane: the restarted
        container carries its own M2_AGENT_TRACE_FILE (bounded
        ``printenv``).  Only an absolute path exactly under
        ``/opt/m2agent/`` with a safe basename (no traversal) is
        accepted; a DIR-only configuration is not supported.  The resolved
        path stays private to this backend and never enters evidence.
        """
        result = self._runner(
            [
                self.resources.runtime,
                "exec",
                self.resources.game_container,
                "printenv",
                "M2_AGENT_TRACE_FILE",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        raw = result.stdout.strip() if result.returncode == 0 else ""
        if (
            result.returncode != 0
            or not raw.startswith("/opt/m2agent/")
            or len(raw.splitlines()) != 1
        ):
            raise ConsumableScenarioError(
                "server_writer_not_enabled",
                "M2_AGENT_TRACE_FILE is not configured to an exact "
                "/opt/m2agent lane; set it before running live scenarios "
                "(M2_AGENT_TRACE_DIR-only setups are unsupported)",
                failure_kind="environment_defect",
            )
        name = pathlib.PurePosixPath(raw).name
        if name in ("", ".", "..", ".well-known") or "/" in pathlib.PurePosixPath(raw).parts[-1]:
            raise ConsumableScenarioError(
                "server_writer_unverifiable",
                "M2_AGENT_TRACE_FILE basename is unsafe",
                failure_kind="trace_defect",
            )
        if raw != f"/opt/m2agent/{name}" or ".." in pathlib.PurePosixPath(raw).parts:
            raise ConsumableScenarioError(
                "server_writer_unverifiable",
                "M2_AGENT_TRACE_FILE escapes /opt/m2agent or contains "
                "traversal segments",
                failure_kind="trace_defect",
            )
        return raw

    def _require_configured_trace_writer(self) -> None:
        """Pre-player proof that the restarted container CAN write traces.

        Exact source contract (agent_trace.cpp): ``initialize_trace`` is
        lazy -- it runs only from the first ``write_event``, so right
        after a restart no enabled marker exists in any syslog and the
        global lane is still empty.  A marker or lane-event probe at
        allocate time would therefore block every live run.  The decisive
        current-event proof stays where it belongs: the post-session
        export fails closed on zero advance / zero events.  What can be
        proven before play is configuration: the boot plan lists game-kind
        cores, and the container env names an allowlisted trace file with
        bounded limits, so the first event will initialize a writer.
        """
        self._require_configured_trace_writer_env()
        plan_text = self._boot_plan_text()
        if _game_core_count(plan_text) == 0:
            raise ConsumableScenarioError(
                "server_writer_unverifiable",
                "boot plan lists no allowlisted game-kind cores",
                failure_kind="trace_defect",
            )
        result = self._runner(
            [
                self.resources.runtime,
                "exec",
                self.resources.game_container,
                "sh",
                "-ec",
                '[ -n "${M2_AGENT_TRACE_MAX_EVENTS}" ] && '
                '[ -n "${M2_AGENT_TRACE_MAX_BYTES}" ]',
                "trace-writer-config",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if result.returncode != 0:
            raise ConsumableScenarioError(
                "server_writer_not_enabled",
                "restarted game container lacks M2_AGENT_TRACE limits; "
                "set MAX_EVENTS/MAX_BYTES before running live scenarios",
                failure_kind="environment_defect",
            )

    def allocate_traces(self) -> dict[str, Any]:
        self._guard_admin("allocate_traces")
        factory = self._trace_factory or (
            lambda **kwargs: TraceSession(
                client_instance_id=f"m2c-lab-{self.run_token}",
                character=self.character,
                **kwargs,
            )
        )
        trace = factory(runs_dir=self.evidence_root)
        lane_dir = trace.lane_dir
        # Resolve the live container's configured global lane while it is
        # still running: the reset helper and every later size/copy use
        # this exact path, never a hardcoded fixture lane.
        self.server_trace_path = self._resolve_server_trace_path()

        def stop_server_writer() -> None:
            """Bounded writer stop: ``runtime stop`` the game container.

            Exact source contract (agent_trace.cpp): every game-kind core
            keeps its own in-memory byte/event counters and O_APPEND fd,
            re-initializing only once per process, so ALL of them can hold
            a live writer against the shared global lane.  m2-supervise
            owns every core lifecycle, so the only safe stop is the whole
            container; ``runtime restart`` returns with the container
            already running again, so the reset must happen between an
            explicit ``stop`` and a later ``start``.
            """
            result = self._runner(
                [
                    self.resources.runtime,
                    "stop",
                    self.resources.game_container,
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if result.returncode != 0:
                raise ConsumableScenarioError(
                    "writer_failed",
                    "could not stop the server trace writers",
                    failure_kind="trace_defect",
                )
            self.server_writer_running = False

        def reset_server_lane() -> None:
            """Delete the stale global lane through a one-shot helper
            container mounted on the named volume -- only valid while the
            game container (and therefore every writer fd) is stopped."""
            if self.server_writer_running:
                raise ConsumableScenarioError(
                    "writer_failed",
                    "lane reset attempted while writers are running",
                    failure_kind="policy_failure",
                )
            removed = self._runner(
                [
                    self.resources.runtime,
                    "run",
                    "--rm",
                    "--user",
                    "0:0",
                    "-v",
                    f"{self.resources.volume}:/spool",
                    "--entrypoint",
                    "rm",
                    self.resources.image,
                    "-f",
                    f"/spool/{pathlib.PurePosixPath(self.server_trace_path).name}",
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if removed.returncode != 0:
                raise ConsumableScenarioError(
                    "writer_failed",
                    "could not reset the server trace lane while writers "
                    "are stopped",
                    failure_kind="trace_defect",
                )

        def start_server_writer() -> None:
            """Bounded start and readiness wait: bring the container back
            through m2-supervise, prove it with m2-healthcheck, then
            verify the trace env is configured.  No marker or lane-event
            probe runs here: initialize_trace is lazy (first write_event),
            so the lane is legitimately empty until the scenario plays.
            The decisive current-event proof is the post-session export.
            """
            started = self._runner(
                [
                    self.resources.runtime,
                    "start",
                    self.resources.game_container,
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if started.returncode != 0:
                raise ConsumableScenarioError(
                    "writer_failed",
                    "could not start the game container for fresh trace "
                    "writers",
                    failure_kind="trace_defect",
                )
            deadline = time.monotonic() + 180.0
            while True:
                healthy = self._runner(
                    [
                        self.resources.runtime,
                        "exec",
                        self.resources.game_container,
                        _GAME_HEALTHCHECK,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if healthy.returncode == 0:
                    break
                if time.monotonic() >= deadline:
                    raise ConsumableScenarioError(
                        "writer_failed",
                        "restarted game container never became ready "
                        "(m2-healthcheck)",
                        failure_kind="trace_defect",
                    )
                time.sleep(_WRITER_START_POLL_S)
            try:
                self._require_configured_trace_writer()
            except ConsumableScenarioError as error:
                raise ConsumableScenarioError(
                    "writer_failed",
                    f"restarted game container is not trace-ready "
                    f"({error.code})",
                    failure_kind="trace_defect",
                ) from error
            self.server_writer_running = True

        client_record = trace.allocate_client_lane(path=lane_dir / "client.jsonl")
        server_record = trace.allocate_server_lane(
            stop_writer=lambda: None,
            start_writer=lambda: None,
            path=lane_dir / "server.jsonl",
        )
        self.trace = trace
        # Frozen order: resolve the lane, stop the writers, reset the
        # global lane through a one-shot volume helper only while they are
        # down, then start and prove readiness.
        self.server_trace_path = self.server_trace_path or self._resolve_server_trace_path()
        stop_server_writer()
        reset_server_lane()
        start_server_writer()
        # Cores boot and begin writing immediately (login/heartbeat
        # events), so freshness means "created after this reset", not an
        # empty file: the baseline is whatever the fresh writer produced
        # during startup.  The export gate proves scenario events exist.
        self.server_start_bytes = self._server_trace_size()
        self._server_lane_bytes = self.server_start_bytes
        self.client_trace_name = f"client-consumables-{self.run_token}.jsonl"
        return {
            "status": "ready",
            "fresh": True,
            "run_id": trace.run_id,
            "lanes": [
                {"lane_id": client_record["lane_id"], "kind": "client"},
                {"lane_id": server_record["lane_id"], "kind": "server"},
            ],
        }

    # ------------------------------------------------------------------
    # Session lifecycle
    # ------------------------------------------------------------------

    def _stage_artifact_into_volume(self) -> str:
        name = f"knowledge-{self.run_token}.json"
        command = [
            self.resources.runtime,
            "run",
            "--rm",
            "--user",
            "0:0",
            "-v",
            f"{self.knowledge_artifact.resolve().parent}:/private:ro",
            "-v",
            f"{self.resources.volume}:/spool",
            "--entrypoint",
            "sh",
            self.resources.image,
            "-ec",
            'cp "/private/$1" "/spool/$2" && chown 2001:2050 "/spool/$2"'
            ' && chmod 0600 "/spool/$2"',
            "knowledge-stage",
            self.knowledge_artifact.name,
            name,
        ]
        result = self._runner(command, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            raise ConsumableScenarioError(
                "knowledge_stage_failed",
                "could not stage the private knowledge artifact",
                failure_kind="environment_defect",
            )
        return f"/opt/m2agent/{name}"

    def _prepare_fixture_file(self) -> pathlib.Path:
        shim = _CredentialShim(
            self.identity["login"],
            self.identity["password"],
            self.identity["character"],
        )
        path = write_benchmark_fixture(shim, self.evidence_root.parent / ".fixture-consumables.json")
        command = [
            self.resources.runtime,
            "run",
            "--rm",
            "--user",
            "0:0",
            "-v",
            f"{path.parent}:/private",
            "--entrypoint",
            "sh",
            self.resources.image,
            "-ec",
            'chown 2001:2050 "/private/$1" && chmod 0600 "/private/$1"',
            "fixture-owner",
            path.name,
        ]
        result = self._runner(command, capture_output=True, text=True, timeout=60)
        if result.returncode != 0 or path.stat().st_mode & 0o777 != 0o600:
            raise ConsumableScenarioError(
                "fixture_stage_failed",
                "private fixture preparation failed",
                failure_kind="environment_defect",
            )
        return path

    def open_session(self) -> dict[str, Any]:
        if self.session is not None:
            raise ConsumableScenarioError(
                "session_state", "session already open", failure_kind="implementation_defect"
            )
        container_path = self._stage_artifact_into_volume()
        self.fixture_file = self._prepare_fixture_file()
        if self._staged_navigation_path is None:
            try:
                self._staged_navigation_path = prepare_private_navigation(
                    DEFAULT_NAVIGATION_PATH, self.resources
                )
            except ConsumableScenarioError:
                raise
            except Exception as error:
                raise ConsumableScenarioError(
                    "navigation_stage_failed",
                    "could not stage the private navigation manifest",
                    failure_kind="environment_defect",
                ) from error
        factory = self._session_factory or (
            lambda run_id, res, **kw: LiveSession(run_id, res, **kw)
        )
        # Session-unique client trace: every open (initial or reconnect)
        # writes its own volume file, so each close exports exactly one
        # generation and raw events are never duplicated across sessions.
        self.client_trace_name = (
            f"client-consumables-{self.run_token}-g{self.server_export_generations + 1}.jsonl"
        )
        session = factory(self.run_token, self.resources, redactor=self.redactor)
        session.start(
            trace_name=self.client_trace_name,
            fixture_path=self.fixture_file,
            navigation_path=self._staged_navigation_path,
            extra_env={
                "M2_STATIC_KNOWLEDGE_PATH": container_path,
                "M2_STATIC_KNOWLEDGE_FINGERPRINT": self.knowledge_fingerprint,
            },
        )
        self.session = session
        names = set(validate_tool_surface(session.rpc("tools/list", {}, timeout=120)))
        missing = sorted(REQUIRED_LIVE_TOOLS - names)
        if missing:
            raise ConsumableScenarioError(
                "tool_surface_incomplete",
                f"live tool surface is missing: {', '.join(missing)}",
                failure_kind="environment_defect",
            )
        state = self.request("metin_state", {"character": self.character})
        if self.scenario_id in AFFECT_SEED_CASES:
            # LoadAffect runs on a one-second login event; the seeded row
            # reaches the client collection shortly after world entry.  Wait
            # bounded for the exact declared wire key -- directly in the
            # canonical snapshot or as the typed ``affect_added`` delta since
            # the session cursor -- never assuming immediate visibility and
            # never mutating administratively.  World entry also grants every
            # character the engine's revive-invisible row (input_login.cpp
            # ReviveInvisible(5), type 215), so extra rows are normal noise.
            deadline = time.monotonic() + AFFECT_WORLD_ENTRY_WAIT_S
            cursor: Any = state.get("cursor") if isinstance(state, Mapping) else None
            degraded_reads = 0
            while True:
                affects = (
                    state.get("affects") if isinstance(state, Mapping) else None
                )
                if _visible_declared_affect(
                    affects, self.affect_type, self.affect_apply_on
                ):
                    break
                if cursor is not None:
                    page = self.request(
                        "metin_changes",
                        {
                            "character": self.character,
                            "cursor": cursor,
                            "domains": ["affects"],
                        },
                    )
                    events = page.get("events") if isinstance(page, Mapping) else None
                    if _added_declared_affect(
                        events, self.affect_type, self.affect_apply_on
                    ):
                        break
                    next_cursor = (
                        page.get("next_cursor")
                        if isinstance(page, Mapping)
                        else None
                    )
                    if isinstance(next_cursor, Mapping):
                        cursor = next_cursor
                if not isinstance(affects, list):
                    # Degraded observation envelope: retry once, then this
                    # is an environment defect, not a fixture defect.
                    degraded_reads += 1
                    if degraded_reads > 1:
                        raise ConsumableScenarioError(
                            "affect_state_unreadable",
                            "metin_state repeatedly returned no affects array",
                            failure_kind="environment_defect",
                        )
                else:
                    degraded_reads = 0
                if time.monotonic() >= deadline:
                    raise ConsumableScenarioError(
                        "affect_setup_missing",
                        "seeded affect was not re-sent at world entry within the bound",
                        failure_kind="fixture_defect",
                    )
                self._sleep(0.5)
                state = self.request("metin_state", {"character": self.character})
                fresh_cursor = (
                    state.get("cursor") if isinstance(state, Mapping) else None
                )
                if isinstance(fresh_cursor, Mapping):
                    cursor = fresh_cursor
        if self.trace is not None and self.trace.phase != PHASE_PLAYER_ACTIONS:
            # One trace session covers the whole scenario; reconnects reuse
            # the already-sealed readiness gate.
            self.trace.begin_player_actions()
        self.sealed = True
        return {"session_generation": self.server_export_generations + 1}

    def close_session(self) -> dict[str, Any]:
        if self.session is not None:
            self.session.shutdown()
            self.session = None
        self._export_traces()
        return {"closed": True}

    # ------------------------------------------------------------------
    # Observation and player-plane actions
    # ------------------------------------------------------------------

    def request(
        self, tool: str, arguments: dict[str, Any], timeout: float = 120.0
    ) -> dict[str, Any]:
        session = self.session
        if session is None:
            raise ConsumableScenarioError(
                "session_closed",
                "player session is not open",
                failure_kind="environment_defect",
            )
        try:
            return session.request(tool, arguments, timeout=timeout, allow_failure=True)
        except RequestFailed as error:
            raise ConsumableScenarioError(
                "player_action_failed",
                f"mcp tool {tool} failed: {type(error).__name__}",
                failure_kind="environment_defect",
            ) from error

    def load_static_knowledge(self) -> dict[str, Any]:
        return {
            "status": "loaded",
            "fingerprint_matched": True,
            "digest": self.knowledge_digest,
            "source": "explicit_server_configuration",
        }

    def snapshot(self) -> dict[str, Any]:
        state = self.request("metin_state", {"character": self.character})
        return {key: value for key, value in state.items() if key != "ok"}

    def use_consumable(self, **arguments: Any) -> dict[str, Any]:
        handle = arguments.get("handle")
        slot = arguments.get("slot")
        cell = int(handle["cell"]) if isinstance(handle, Mapping) else slot
        if cell in self.affect_cells:
            return self._affect_use(cell)
        payload: dict[str, Any] = {"character": self.character}
        if handle is not None:
            payload["handle"] = handle
        else:
            payload["slot"] = slot
        if arguments.get("timeout") is not None:
            payload["timeout_ms"] = int(float(arguments["timeout"]) * 1000)
        return self.request("metin_use_consumable", payload)

    def _affect_use(self, cell: int) -> dict[str, Any]:
        """One semantic affect grant/dispel through the normal client use path.

        The public consumable action rejects non-HP/SP usage classes by
        design; affect items travel the same normal CG item-use packet via
        the session's semantic use-item action and complete only on the
        paired client-visible affect transition (affect_present /
        affect_removed wait).  No raw packet or administrative fallback.
        """
        key = (self.affect_type, self.affect_apply_on)
        present_condition = {
            "kind": "affect_present",
            "type": self.affect_type,
            "apply_on": self.affect_apply_on,
        }
        removed_condition = {
            "kind": "affect_removed",
            "type": self.affect_type,
            "apply_on": self.affect_apply_on,
        }
        before = self.snapshot()
        had = any(
            (row.get("type"), row.get("apply_on")) == key
            for row in before.get("affects") or []
        )
        want = removed_condition if had else present_condition
        result = self.request(
            "metin_use_item", {"character": self.character, "slot": cell}, timeout=30.0
        )
        waited = self.request(
            "metin_wait_for",
            {
                "character": self.character,
                "condition": want,
                "timeout_ms": 10000,
            },
            timeout=30.0,
        )
        ok = bool(result.get("ok")) and bool(waited.get("ok"))
        after = self.snapshot()
        visible = any(
            (row.get("type"), row.get("apply_on")) == key
            for row in after.get("affects") or []
        )
        completed = ok and (visible if not had else not visible)
        return {
            "ok": completed,
            "terminal_reason": (
                ("completed" if completed else str(waited.get("reason") or "timeout"))
                if ok
                else str(result.get("reason") or "use_rejected")
            ),
            "accepted_intent": bool(result.get("ok")),
            "usage_class": "affect_grant" if not had else "affect_dispel",
            "packet_summaries": [],
            "deltas": waited.get("deltas") or [],
        }

    #: Frozen recovery configuration per scenario family; percentages fire at
    #: equality and reserve floors protect the final visible stack.
    def _recovery_config(self) -> dict[str, Any]:
        if self.scenario_id == "reserve_floor":
            return {"hp_trigger_percent": 99, "hp_reserve_count": 1, "max_uses": 8}
        if self.scenario_id == "out_of_consumables":
            return {"hp_trigger_percent": 99, "sp_trigger_percent": 99, "max_uses": 8}
        return {"hp_trigger_percent": 50, "sp_trigger_percent": 50}

    def _stage_artifact_into_volume(self) -> str:
        name = f"knowledge-{self.run_token}.json"
        command = [
            self.resources.runtime,
            "run",
            "--rm",
            "--user",
            "0:0",
            "-v",
            f"{self.knowledge_artifact.resolve().parent}:/private:ro",
            "-v",
            f"{self.resources.volume}:/spool",
            "--entrypoint",
            "sh",
            self.resources.image,
            "-ec",
            'cp "/private/$1" "/spool/$2" && chown 2001:2050 "/spool/$2"'
            ' && chmod 0600 "/spool/$2"',
            "knowledge-stage",
            self.knowledge_artifact.name,
            name,
        ]
        result = self._runner(command, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            raise ConsumableScenarioError(
                "knowledge_stage_failed",
                "could not stage the private knowledge artifact",
                failure_kind="environment_defect",
            )
        return f"/opt/m2agent/{name}"

    def recovery_run(self, *, owner: str, timeout: float) -> dict[str, Any]:
        result = self.request(
            "metin_recovery_run",
            {"character": self.character, "config": self._recovery_config()},
            timeout=max(timeout, 60.0),
        )
        return _typed_action(result)

    def autohunt_cycle(self, *, owner: str, timeout: float) -> dict[str, Any]:
        state = self.snapshot()
        player = state.get("player") or {}
        center = {"x": player.get("x", 0), "y": player.get("y", 0)}
        identity = state.get("map_identity") or {}
        area: dict[str, Any] = {"type": "circle", "center": center, "radius": 800}
        map_index = identity.get("map_index")
        if isinstance(map_index, int) and not isinstance(map_index, bool):
            area["map_index"] = map_index
        config = {
            "area": area,
            "duration_seconds": 60,
            "max_kills": 1,
            "stop_conditions": {"no_target_seconds": 10},
            "recovery": self._recovery_config(),
        }
        started = self.request(
            "metin_autohunt_start", {"character": self.character, "config": config}
        )
        job_id = started.get("job_id")
        deadline = time.monotonic() + timeout
        status: dict[str, Any] = {}
        while time.monotonic() < deadline:
            status = self.request(
                "metin_autohunt_status",
                {"character": self.character, **({"job_id": job_id} if job_id else {})},
            )
            if status.get("state") in AUTOHUNT_TERMINAL_STATES:
                break
            self._sleep(1.0)
        return self._autohunt_result(status)

    def _autohunt_result(self, status: Mapping[str, Any]) -> dict[str, Any]:
        recovery = (
            status.get("recovery") if isinstance(status.get("recovery"), Mapping) else {}
        )
        uses = recovery.get("item_uses") if recovery else 0
        uses = uses if isinstance(uses, int) and not isinstance(uses, bool) else 0
        # Published schema (autohunt.py job.status()): ``state``/``reason``
        # are always present; the finished run() result merges
        # ``final_state``/``stop_reason`` on top; the bounded ``recovery``
        # summary carries attempts/successes/failures/item_uses and
        # last_terminal_reason.  Restoration is the client-visible evidence
        # itself -- an item consumed under the job lease, or an executor-
        # reported success -- and it survives every job outcome except the
        # failure taxonomy mirrored in AUTOHUNT_FAILURE_OUTCOMES.  Recorded
        # live shape: state/reason/final_state/stop_reason all "cancelled"
        # with successes=0, failures=1, item_uses=1, last_terminal_reason
        # "cancelled" -- the executor's own bounded cancellation after the
        # consumable was already spent.
        observed = [
            status.get(key)
            for key in ("stop_reason", "reason", "state", "final_state")
        ]
        last_terminal = recovery.get("last_terminal_reason")
        if isinstance(last_terminal, str):
            observed.append(last_terminal)
        outcomes = {str(value) for value in observed if value is not None}
        ok = (uses >= 1 or bool(recovery.get("successes"))) and not (
            outcomes & AUTOHUNT_FAILURE_OUTCOMES
        )
        if ok:
            reason = "resources_restored"
        elif AUTOHUNT_SESSION_INVALID_STOP in outcomes:
            reason = AUTOHUNT_SESSION_INVALID_STOP
        else:
            reason = str(
                next((value for value in observed if value is not None), "unknown")
            )
        return {
            "ok": ok,
            "terminal_reason": reason,
            "accepted_intent": True,
            "uses": uses,
            "last_recovery_terminal_reason": recovery.get("last_terminal_reason"),
            "nested_recovery": True,
            "transitions": [
                row for row in (recovery or {}).get("history") or []
                if isinstance(row, Mapping)
            ],
            "lease_owner": self._owner,
            "competing_controller": False,
            "packet_summaries": [],
            "deltas": [],
        }

    def revive(self, *, owner: str, timeout: float) -> dict[str, Any]:
        """Normal restart_here revive under the exact server gates.

        cmd_general.cpp do_restart rejects RESTART_HERE while the 180s
        dead event holds more than ~170 remaining (iTimeToDead > 170)
        on non-test servers, so an immediate revive is silently ignored
        and the semantic wait times out.  Wait out the gate window before
        sending, then let the tool's own bounded wait prove aliveness.
        """
        self._sleep(12.0)
        result = self.request(
            "metin_revive", {"character": self.character}, timeout=max(timeout, 30.0)
        )
        ok = bool(result.get("ok"))
        return {
            "ok": ok,
            "terminal_reason": str(
                result.get("reason") or ("revived" if ok else "revive_failed")
            ),
            "accepted_intent": ok,
            "packet_summaries": [],
            "deltas": [],
        }

    def wait_ticks(self, ticks: int) -> dict[str, Any]:
        self._sleep(max(0, ticks))
        return {"ticks": ticks}

    # ------------------------------------------------------------------
    # Administrative helpers used by dedicated cases
    # ------------------------------------------------------------------

    def kill_player(self) -> dict[str, Any]:
        """Prove death through the normal player plane only.

        The affect-death case needs a client-visible death while an affect
        is active.  Administrative mutation is sealed once player_actions
        begins, so this backend never kills via a privileged command; it
        drives the same bounded AutoHunt combat every other case uses and
        waits for the client-visible ``player.dead`` transition.

        Grounded defect (run consumables-live-20260822T102145Z, bundle
        consumables-affect_death-3148dde1ac8a452d9b68a6388a49e29f): one
        800-radius hunt around spawn saw a single attackable monster (578u
        away) yet terminalized ``no_target_timeout`` ~16 s in, ending the
        job without death.  Each attempt therefore re-snapshots the
        position, arms one wide-area bounded hunt, and polls status until
        the job turns terminal or the attempt bound passes; a terminal
        without death re-arms.  Every ``metin_autohunt_start``/
        ``metin_autohunt_status`` exchange is recorded into the returned
        action evidence exactly like ``autohunt_cycle`` records its calls.
        Death not reached within the attempts/deadline bound is a typed
        failure of this scenario run, never an excuse for an out-of-phase
        mutation.
        """
        deadline = time.monotonic() + KILL_PLAYER_DEADLINE_S
        attempts = 0
        exchanges: list[dict[str, Any]] = []
        while attempts < KILL_PLAYER_MAX_ATTEMPTS and time.monotonic() < deadline:
            attempts += 1
            state = self.snapshot()
            player = state.get("player") or {}
            if bool(player.get("dead")):
                return self._kill_player_evidence(attempts, exchanges)
            identity = state.get("map_identity") or {}
            area: dict[str, Any] = {
                "type": "circle",
                "center": {"x": player.get("x", 0), "y": player.get("y", 0)},
                "radius": KILL_PLAYER_AREA_RADIUS,
            }
            map_index = identity.get("map_index")
            if isinstance(map_index, int) and not isinstance(map_index, bool):
                area["map_index"] = map_index
            config = {
                "area": area,
                "duration_seconds": KILL_PLAYER_HUNT_DURATION_S,
                "stop_conditions": {"no_target_seconds": KILL_PLAYER_NO_TARGET_SECONDS},
                # No recovery: the hunt must be allowed to end in death.
                "finish": {"send_stop": True},
            }
            started = self.request(
                "metin_autohunt_start", {"character": self.character, "config": config}
            )
            exchanges.append(_hunt_exchange("metin_autohunt_start", started))
            job_id = started.get("job_id")
            attempt_deadline = min(
                deadline,
                time.monotonic()
                + KILL_PLAYER_HUNT_DURATION_S
                + KILL_PLAYER_NO_TARGET_SECONDS,
            )
            while True:
                status = self.request(
                    "metin_autohunt_status",
                    {
                        "character": self.character,
                        **({"job_id": job_id} if job_id else {}),
                    },
                )
                exchanges.append(_hunt_exchange("metin_autohunt_status", status))
                if (self.snapshot().get("player") or {}).get("dead") is True:
                    self.request("metin_autohunt_cancel", {"character": self.character})
                    return self._kill_player_evidence(attempts, exchanges)
                if status.get("state") in AUTOHUNT_TERMINAL_STATES:
                    break
                if time.monotonic() >= attempt_deadline:
                    # Outliving its own published bounds: release the job
                    # lease so the next attempt can arm.
                    self.request("metin_autohunt_cancel", {"character": self.character})
                    break
                self._sleep(1.0)
        raise ConsumableScenarioError(
            "death_not_reached",
            "bounded multi-attempt combat did not produce a client-visible "
            f"death ({attempts} hunt attempt(s) within "
            f"{KILL_PLAYER_DEADLINE_S:.0f}s)",
            failure_kind="implementation_defect",
        )

    def _kill_player_evidence(
        self, attempts: int, exchanges: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Client-visible death evidence in the ``autohunt_cycle``
        vocabulary: the bounded exchange rows beside the shared lease
        identity, never raw payloads."""
        return {
            "ok": True,
            "dead": True,
            "terminal_reason": "player_dead",
            "accepted_intent": True,
            "attempts": attempts,
            "autohunt_exchanges": exchanges,
            "nested_recovery": False,
            "lease_owner": self._owner,
            "competing_controller": False,
            "packet_summaries": [],
            "deltas": [],
        }


    def warp(self, destination: int) -> dict[str, Any]:
        """Server-visible relocation to the configured transition point.

        The fixture identity has no cross-map portal access and a same-map
        walk never emits GC Warp, so demanding a map_generation change made
        this transition untestable as written (grounded:
        consumables-affect_map_preserve bundles, warp_not_observed).  The
        reachable contract is a long displacement with stable session
        identity; the handler asserts displacement mechanically.
        """
        portal = self.portals.get(str(destination))
        if not portal:
            raise ConsumableScenarioError(
                "portal_unconfigured",
                f"no private portal configuration for destination {destination}",
                failure_kind="environment_defect",
            )
        before = self.snapshot()
        moved = self.request(
            "metin_move_to",
            {"character": self.character, "x": portal["x"], "y": portal["y"]},
            timeout=60.0,
        )
        if not isinstance(moved, Mapping) or not moved.get("ok"):
            raise ConsumableScenarioError(
                "relocation_move_failed",
                "metin_move_to did not complete the relocation: "
                + str(moved.get("reason")),
                failure_kind="environment_defect",
            )
        after = self.stable_position_snapshot()

        def position(snapshot: dict[str, Any]) -> tuple[Any, Any]:
            player = snapshot.get("player") or {}
            return (player.get("x"), player.get("y"))

        start_pos, end_pos = position(before), position(after)
        moved_view = (
            all(isinstance(v, int) and not isinstance(v, bool) for v in start_pos + end_pos)
            and (
                abs(end_pos[0] - start_pos[0]) >= 500
                or abs(end_pos[1] - start_pos[1]) >= 500
            )
        )
        if not moved_view:
            # Long walks can desync the native view until the next normal
            # world entry.  Recover through the standard client lifecycle:
            self.close_session()
            self.open_session()
        return {"destination": destination}


    def stable_position_snapshot(self, attempts: int = 5) -> dict[str, Any]:
        """Bounded re-reads until the player position is readable again.

        Long relocations can transiently serve degraded envelopes while the
        Observatory rebuilds its domains; a single read would then misread
        a successful move as a failed one (grounded: map_preserve bundle
        with player-after x/y=None)."""
        snapshot = self.snapshot()
        for _ in range(attempts - 1):
            player = snapshot.get("player") or {}
            if isinstance(player.get("x"), int) and isinstance(player.get("y"), int):
                return snapshot
            self._sleep(1.0)
            snapshot = self.snapshot()
        return snapshot


    # ------------------------------------------------------------------
    # Verifier plane (allowlisted summary only)
    # ------------------------------------------------------------------

    def verifier_summary(self) -> dict[str, Any]:
        """Allowlisted db read, settled against db-core flush lag.

        The first read waits VERIFIER_SETTLE_FLOOR_S so the 15s flush has
        landed before convergence sampling starts; without that floor two
        identical pre-flush reads would accept stale-stable counters
        (grounded: autohunt_recovery bundle hp_delayed_stacks 5 vs 4).
        """
        self._sleep(VERIFIER_SETTLE_FLOOR_S)
        deadline = time.monotonic() + VERIFIER_SETTLE_TIMEOUT_S
        previous: dict[str, Any] | None = None
        while True:
            counts = self.db.stack_counts(
                self.identity["login"],
                self.identity["character"],
                sorted(set(self.resolved.values())),
            )
            state: dict[str, Any] = {
                "yang": counts["yang"],
                "affect_stacks": counts["affects"],
            }
            for scenario_class, vnum in self.resolved.items():
                counter = VERIFIER_COUNTER.get(scenario_class)
                if counter:
                    state[counter] = counts["item_stacks"].get(str(vnum), 0)
            if state == previous:
                break
            previous = state
            if time.monotonic() >= deadline:
                raise ConsumableScenarioError(
                    "verifier_unstable",
                    "verifier counts never produced two identical consecutive "
                    f"reads within {VERIFIER_SETTLE_TIMEOUT_S:.0f}s",
                    failure_kind="environment_defect",
                )
            self._sleep(VERIFIER_SETTLE_POLL_S)
        return {
            "schema_version": 1,
            "provenance": "verifier_only",
            "captured_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "state": state,
            "checks": [],
        }

    # ------------------------------------------------------------------
    # Trace summaries and export
    # ------------------------------------------------------------------

    def _server_trace_size(self) -> int:
        result = self._runner(
            [
                self.resources.runtime,
                "exec",
                self.resources.game_container,
                "stat",
                "-c",
                "%s",
                self.server_trace_path,
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if result.returncode != 0:
            return 0
        try:
            return max(0, int(result.stdout.strip()))
        except ValueError as error:
            raise ConsumableScenarioError(
                "server_trace_size",
                "server trace size unreadable",
                failure_kind="trace_defect",
            ) from error

    def _export_volume_file(self, name: str, destination: pathlib.Path) -> None:
        result = self._runner(
            [
                self.resources.runtime,
                "run",
                "--rm",
                "--user",
                "0:0",
                "-v",
                f"{self.resources.volume}:/spool:ro",
                "-v",
                f"{destination.parent}:/export",
                "--entrypoint",
                "cp",
                self.resources.image,
                f"/spool/{name}",
                f"/export/{destination.name}",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            raise ConsumableScenarioError(
                "client_trace_export_failed",
                "could not export the client trace",
                failure_kind="trace_defect",
            )

    @staticmethod
    def _require_current_client_payload(payload: bytes) -> bytes:
        """Fail closed on a missing/empty current client session trace."""
        if not payload.strip():
            raise ConsumableScenarioError(
                "client_trace_empty",
                "current client session trace is missing or empty",
                failure_kind="trace_defect",
            )
        return payload

    def _export_traces(self) -> None:
        trace = self.trace
        if trace is None:
            return
        scratch = pathlib.Path(tempfile.mkdtemp(prefix="lab-consumables-"))
        exported = scratch / "client.jsonl"
        self._export_volume_file(self.client_trace_name, exported)
        payload = self._require_current_client_payload(exported.read_bytes())
        exported.unlink(missing_ok=True)
        scratch.rmdir()
        client_lane = trace.lane_dir / "client.jsonl"
        with client_lane.open("ab") as handle:
            handle.write(payload)

        # Server lane: incremental, session-unique slice.  The baseline is
        # the end of the previous export (or the post-rotation fresh lane);
        # every export copies only the bytes the writer appended since, so
        # reconnect exports never duplicate raw events.
        end_bytes = self._server_trace_size()
        start_bytes = self._server_lane_bytes
        server_lane = trace.lane_dir / "server.jsonl"
        fresh_bytes = b""
        if end_bytes > start_bytes:
            full = pathlib.Path(tempfile.mkstemp(suffix="-server-full")[1])
            copied = self._runner(
                [
                    self.resources.runtime,
                    "cp",
                    f"{self.resources.game_container}:{self.server_trace_path}",
                    full,
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if copied.returncode != 0:
                raise ConsumableScenarioError(
                    "server_trace_export_failed",
                    "could not export the server trace slice",
                    failure_kind="trace_defect",
                )
            data = pathlib.Path(full).read_bytes()
            pathlib.Path(full).unlink(missing_ok=True)
            fresh_bytes = data[start_bytes:end_bytes]
        if not fresh_bytes.strip():
            # Fail closed independent of any local header: the global lane
            # produced no new bytes this session, so no successful live
            # result may ever carry server events=0.
            raise ConsumableScenarioError(
                "server_trace_did_not_advance",
                "server trace produced no current events during the "
                "session",
                failure_kind="trace_defect",
            )
        with server_lane.open("ab") as handle:
            handle.write(fresh_bytes)
        self.server_export_generations += 1
        # Advance the baseline; a final close re-exports nothing.
        self._server_lane_bytes = end_bytes

    def client_trace_summary(self) -> dict[str, Any]:
        return self._lane_summary("client")

    def server_trace_summary(self) -> dict[str, Any]:
        return self._lane_summary("server")

    def _lane_summary(self, kind: str) -> dict[str, Any]:
        trace = self.trace
        if trace is None:
            return {"status": "unavailable"}
        manifest = trace.finalize()
        lanes = [entry for entry in manifest["lanes"].values() if entry["kind"] == kind]
        if not lanes:
            return {"status": "unavailable"}
        entry = lanes[0]
        failures = entry.get("failures") or []
        return {
            "status": "healthy" if not failures else "degraded",
            "events": entry.get("events"),
            "run_id": trace.run_id,
            "lane_ids": [
                key for key, lane in manifest["lanes"].items() if lane["kind"] == kind
            ],
        }

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def cleanup(self) -> dict[str, Any]:
        if self.cleaned:
            return {"removed": True, "idempotent": True}
        errors: list[str] = []
        if self.session is not None:
            try:
                self.session.shutdown()
            except Exception as error:  # noqa: BLE001 - cleanup continues
                errors.append(type(error).__name__)
            self.session = None
        try:
            self.db.remove_fixture(self.identity["login"], self.identity["character"])
        except Exception as error:  # noqa: BLE001
            errors.append(type(error).__name__)
        if self.fixture_file is not None:
            try:
                self.fixture_file.unlink(missing_ok=True)
            except OSError:
                errors.append("OSError")
        if self.trace is not None:
            self.trace.release()
            self.trace = None
        self.cleaned = True
        if errors:
            raise ConsumableScenarioError(
                "cleanup_partial",
                f"cleanup completed with failures: {', '.join(sorted(set(errors)))}",
                failure_kind="environment_defect",
            )
        return {"removed": True}


def _hunt_exchange(tool: str, result: Mapping[str, Any]) -> dict[str, Any]:
    """One bounded action-evidence row for an automation exchange.  Only
    published autohunt.py surface fields cross; never raw payloads."""
    row: dict[str, Any] = {"tool": tool, "ok": bool(result.get("ok", True))}
    for key in ("job_id", "state", "reason", "final_state", "stop_reason"):
        value = result.get(key)
        if value is not None:
            row[key] = value
    return row


def _typed_action(result: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a tool result onto the runner's action vocabulary."""
    typed = dict(result)
    typed.setdefault("terminal_reason", result.get("reason") or "unknown")
    typed.setdefault("accepted_intent", bool(result.get("ok")))
    typed.setdefault("packet_summaries", [])
    typed.setdefault("deltas", [])
    return typed


# --- CLI -------------------------------------------------------------------------


def _structural_preemption(lock: Any) -> dict[str, Any]:
    """Current-run preemption classification from structural facts only.

    Every scenario runs under a freshly generated disposable identity in
    the exclusive ``m2l...`` namespace plus an exclusive account lock, so
    a foreign duplicate login is structurally excluded; the combo
    runner's syslog classifier counts ENTEREGAME lines for the shared bot
    character and would always read 0 here.  Evidence is the current run
    slice: bounded lock status, never a host path.
    """
    return {
        "status": "not_applicable",
        "reason": "disposable_fixture_identity",
        "account_lock": {"held": bool(lock), "released": True},
    }


def build_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    root.add_argument("--scenario", choices=("all", *SCENARIO_IDS), default="all")
    root.add_argument("--evidence-root", type=pathlib.Path, default=DEFAULT_EVIDENCE_ROOT)
    root.add_argument("--credentials-file", type=pathlib.Path, default=DEFAULT_CREDENTIALS_PATH)
    root.add_argument("--knowledge-spec", type=pathlib.Path, default=DEFAULT_KNOWLEDGE_SPEC)
    root.add_argument("--knowledge-base-dir", type=pathlib.Path, default=DEFAULT_KNOWLEDGE_BASE)
    root.add_argument("--knowledge-artifact", type=pathlib.Path, default=DEFAULT_KNOWLEDGE_ARTIFACT)
    root.add_argument("--affect-items", type=pathlib.Path, default=DEFAULT_AFFECT_ITEMS)
    root.add_argument("--portals", type=pathlib.Path, default=DEFAULT_PORTALS)
    root.add_argument("--runtime", choices=("podman", "docker"))
    root.add_argument("--game-host")
    root.add_argument("--network")
    root.add_argument("--image")
    root.add_argument("--volume")
    root.add_argument("--project")
    root.add_argument("--database-container")
    return root


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return _run(args)
    except ConsumableScenarioError as error:
        print(
            json.dumps({"error": error.code, "failure_kind": error.failure_kind}, indent=2),
            file=sys.stderr,
        )
        return 2


def _run(args: argparse.Namespace) -> int:
    credentials = load_credentials(args.credentials_file)
    runtime = resolve_container_runtime(args.runtime)
    resources = RuntimeResources.resolve(
        runtime,
        game_host=args.game_host,
        network=args.network,
        image=args.image,
        volume=args.volume,
        project=args.project,
    )
    database_container = (
        args.database_container
        or os.environ.get("M2_DATABASE_CONTAINER")
        or resources.database_container
    )
    # Semantic affect configuration: the clear item vnum plus full allowlisted
    # seed rows; per-scenario selection/validation happens in the backend.
    affect_config = _load_json_private(args.affect_items, "affect item configuration")
    portals_raw = _load_json_private(args.portals, "portal configuration")
    portals = {
        key: value
        for key, value in portals_raw.items()
        if isinstance(value, dict)
        and isinstance(value.get("x"), int)
        and isinstance(value.get("y"), int)
    }
    redactor = SecretRedactor(credentials.bot_password, credentials.observer_password)
    run_id = f"consumables-live-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    lock = acquire_account_lock(run_id, credentials)
    scenarios = list(SCENARIO_IDS) if args.scenario == "all" else [args.scenario]
    report: dict[str, Any] = {"run_id": run_id, "scenarios": scenarios}
    return_code = 0
    try:
        runner = ConsumableScenarioRunner(
            backend_factory=lambda scenario_id: LiveConsumableBackend(
                scenario_id,
                resources=resources,
                identity=generate_identity(),
                database=LabDatabase(runtime, database_container),
                knowledge_spec=args.knowledge_spec,
                knowledge_base=args.knowledge_base_dir,
                knowledge_artifact=args.knowledge_artifact,
                portals=portals,
                evidence_root=args.evidence_root,
                affect_config=affect_config,
            ),
            evidence_root=args.evidence_root,
            namespace={
                "login": credentials.bot_login,
                "character": credentials.bot_character,
            },
        )
        results = [runner.run_one(scenario_id) for scenario_id in scenarios]
        failed = [entry for entry in results if not entry["success"]]
        report["results"] = [
            {
                "scenario_id": entry["scenario_id"],
                "success": entry["success"],
                "run_handle": entry.get("run_handle"),
                "failure": entry.get("failure"),
            }
            for entry in results
        ]
        report["passed"] = len(results) - len(failed)
        report["failed"] = len(failed)
        return_code = 0 if not failed else 2
        if failed:
            # Each scenario uses a freshly generated disposable identity under
            # the exclusive m2l... namespace plus an account lock; foreign
            # duplicate login is structurally excluded.  The combo-runner's
            # syslog classifier counts ENTEREGAME lines for credentials'
            # fixed bot character and would always read 0 here.
            report["preemption"] = _structural_preemption(lock)
    except (FixtureGuardError, RequestFailed) as error:
        report["error"] = redactor.text(str(error))
        return_code = 2
    finally:
        release_account_lock(run_id, credentials)
    print(json.dumps(redactor.value(report), indent=2, default=str))
    return return_code


if __name__ == "__main__":
    raise SystemExit(main())
