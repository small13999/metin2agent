"""Transport-independent Agent Observatory for one authenticated client session.

The Observatory consumes successive packet-derived native views (the driver
contract ``observe_raw() -> dict``) and owns the canonical player-plane state:
schema-v1 snapshots, deterministic typed deltas, a bounded event history with
structured cursors, whitelisted structured conditions, bounded waits, and
reusable action-evidence construction.  It opens no sockets, reads no
database, provisions no fixtures, and never accepts verifier-only or
administrative fields.

Frozen contracts live in ``agent-harness/DEVELOPMENT-TOOLKIT.md``; root
``AGENTS.md`` is normative.  The snapshot envelope, delta vocabulary, cursor
semantics, condition kinds, and stable failure codes below are frozen there.
Item cell generations and visible signatures are owned here: raw views never
contribute identity, and no database item ID exists anywhere in this module.

Bounds (all explicit): history is a bounded deque, change reads have finite
limits, waits use monotonic time with finite timeout/poll/quiet windows and a
bounded collected-delta buffer, evidence clamps deltas/transitions/packet
summaries, and signatures are fixed-length digests.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

SCHEMA_VERSION = 1
SNAPSHOT_SOURCE = "client_packets"
DOMAIN_PROVENANCE = "client_packets"

MAP_DOMAIN = "map_identity"
PLAYER_DOMAIN = "player"
ENTITIES_DOMAIN = "entities"
GROUND_ITEMS_DOMAIN = "ground_items"
INVENTORY_DOMAIN = "inventory"
EQUIPMENT_DOMAIN = "equipment"
AFFECTS_DOMAIN = "affects"
#: Open-shop snapshot domain (slice 1): passthrough of the native view's
#: GC_SHOP START offer list; no delta events yet.
SHOP_DOMAIN = "shop"

SNAPSHOT_DOMAINS = (
    MAP_DOMAIN,
    PLAYER_DOMAIN,
    INVENTORY_DOMAIN,
    EQUIPMENT_DOMAIN,
    GROUND_ITEMS_DOMAIN,
    ENTITIES_DOMAIN,
    AFFECTS_DOMAIN,
    SHOP_DOMAIN,
)
# Deterministic delta ordering: map, player, entities, ground items,
# inventory, equipment, affects; within a domain by canonical key then event
# type.  Affects append after equipment (rank 6) so every pre-existing rank
# and same-capture ordering is preserved.
DELTA_DOMAIN_RANK = {
    MAP_DOMAIN: 0,
    PLAYER_DOMAIN: 1,
    ENTITIES_DOMAIN: 2,
    GROUND_ITEMS_DOMAIN: 3,
    INVENTORY_DOMAIN: 4,
    EQUIPMENT_DOMAIN: 5,
    AFFECTS_DOMAIN: 6,
}
RANK_DELTA_DOMAIN = {rank: domain for domain, rank in DELTA_DOMAIN_RANK.items()}
DOMAIN_ALIASES = {"world_actors": ENTITIES_DOMAIN}

INVENTORY_WINDOW = "inventory"
EQUIPMENT_WINDOW = "equipment"
DRAGON_SOUL_WINDOW = "dragon_soul"
DRAGON_SOUL_EQUIP_WINDOW = "dragon_soul_equip"
BELT_WINDOW = "belt"
ITEM_WINDOWS = (
    INVENTORY_WINDOW,
    EQUIPMENT_WINDOW,
    DRAGON_SOUL_WINDOW,
    DRAGON_SOUL_EQUIP_WINDOW,
    BELT_WINDOW,
)
WINDOW_CELL_BOUNDS = {
    INVENTORY_WINDOW: (0, 89),
    EQUIPMENT_WINDOW: (0, 31),
    DRAGON_SOUL_WINDOW: (0, 959),
    DRAGON_SOUL_EQUIP_WINDOW: (122, 151),
    BELT_WINDOW: (152, 167),
}
# Wire cells 90..121 are the shared-namespace positions of normalized
# equipment cells 0..31.  Conversion belongs to the native transport alone;
# this module validates public cells only.
EQUIPMENT_WIRE_CELL_BASE = 90
STACK_MAX = 200
SOCKET_COUNT = 3
NATIVE_ATTRIBUTE_COUNT = 7
SIGNED_32_MIN = -(2**31)
SIGNED_32_MAX = 2**31 - 1

# Exact r40250 GC affect wire fields (packed ABI, headers 126/127): type is
# DWORD, apply_on BYTE, and apply_value/flag/duration/sp_cost follow
# TPacketAffectElement (long is 32-bit under the mandated -m32 build).
AFFECT_FIELDS = ("type", "apply_on", "apply_value", "flag", "duration", "sp_cost")
AFFECT_TYPE_MAX = 2**32 - 1
AFFECT_APPLY_ON_MAX = 255
_AFFECT_FIELD_BOUNDS = {
    "type": (0, AFFECT_TYPE_MAX),
    "apply_on": (0, AFFECT_APPLY_ON_MAX),
    "apply_value": (SIGNED_32_MIN, SIGNED_32_MAX),
    "flag": (0, AFFECT_TYPE_MAX),
    "duration": (SIGNED_32_MIN, SIGNED_32_MAX),
    "sp_cost": (SIGNED_32_MIN, SIGNED_32_MAX),
}
# Defensive serialization bound: the public checkout exposes no exact
# client/server affect-capacity constant, so the tracker caps records and
# fails closed on malformed entries instead of guessing a source limit.
MAX_AFFECT_RECORDS = 256
SIGNED_16_MIN = -(2**15)
SIGNED_16_MAX = 2**15 - 1

EVENT_TYPES = frozenset(
    {
        "player_point_changed",
        "player_position_changed",
        "map_changed",
        "entity_appeared",
        "entity_disappeared",
        "entity_changed",
        "ground_item_appeared",
        "ground_item_disappeared",
        "ground_item_ownership_changed",
        "inventory_item_added",
        "inventory_item_removed",
        "inventory_item_moved",
        "inventory_count_changed",
        "inventory_socket_changed",
        "inventory_attribute_changed",
        "item_equipped",
        "item_unequipped",
        "yang_changed",
        "affect_added",
        "affect_changed",
        "affect_removed",
    }
)

# Client-visible points including the delayed-recovery accumulators
# (exact point IDs 35/36); they flow through the ordinary
# player_point_changed path and stay outside the threshold whitelist.
PLAYER_POINT_FIELDS = (
    "hp", "max_hp", "sp", "max_sp", "exp", "level", "hp_recovery", "sp_recovery",
)
POSITION_FIELDS = ("x", "y", "z")
ENTITY_DIFF_FIELDS = ("race", "name", "entity_type", "x", "y", "z", "level", "hp_percent", "dead")

DEFAULT_HISTORY_LIMIT = 512
MAX_HISTORY_LIMIT = 4096
DEFAULT_CHANGE_LIMIT = 200
MAX_CHANGE_LIMIT = 1000
DEFAULT_POLL_INTERVAL_MS = 100
MIN_POLL_INTERVAL_MS = 1
MAX_POLL_INTERVAL_MS = 5000
MAX_WAIT_TIMEOUT_MS = 600000
MAX_QUIET_MS = 120000
MAX_WAIT_DELTAS = 256
MAX_EVIDENCE_DELTAS = 64
MAX_EVIDENCE_TRANSITIONS = 64
MAX_PACKET_SUMMARIES = 8
SIGNATURE_LENGTH = 16
MAX_ID_LENGTH = 128

CONDITION_KINDS = frozenset(
    {
        "item_exists",
        "item_count_changed",
        "item_moved",
        "equipment_slot_changed",
        "ground_item_disappeared",
        "yang_changed",
        "actor_disappeared_or_dead",
        "affect_present",
        "affect_removed",
        "player_point_threshold",
        "map_generation_changed",
        "player_position_displaced",
        "no_relevant_state_changed",
    }
)
_CONDITION_FIELDS = {
    "item_exists": {"window", "cell", "generation", "signature", "vnum", "count_min"},
    "item_count_changed": {"window", "cell", "from_count", "to_count"},
    "item_moved": {"window", "cell", "generation", "signature", "to_window", "to_cell"},
    "equipment_slot_changed": {"slot"},
    "ground_item_disappeared": {"vid", "vnum"},
    "yang_changed": {"from_gold", "to_gold"},
    "actor_disappeared_or_dead": {"vid"},
    "affect_present": {"type", "apply_on", "generation"},
    "affect_removed": {"type", "apply_on"},
    "player_point_threshold": {"point", "threshold_percent", "at_most", "at_least"},
    "map_generation_changed": {"from_map_generation"},
    "no_relevant_state_changed": {"quiet_ms", "domains"},
}
_CONDITION_REQUIRED = {
    "item_exists": {"window", "cell", "generation", "signature"},
    "item_count_changed": set(),
    "item_moved": {"window", "cell"},
    "equipment_slot_changed": set(),
    "ground_item_disappeared": set(),
    "yang_changed": set(),
    "actor_disappeared_or_dead": {"vid"},
    "affect_present": {"type", "apply_on"},
    "affect_removed": {"type", "apply_on"},
    "player_point_threshold": {"point"},
    "map_generation_changed": set(),
    "no_relevant_state_changed": {"quiet_ms"},
}
THRESHOLD_POINTS = ("hp", "sp", "gold", "exp")
THRESHOLD_PERCENT_POINTS = {"hp": "max_hp", "sp": "max_sp"}
# Conditions invalidated wholesale by a map transition (map-scoped handles).
MAP_SCOPED_CONDITIONS = frozenset({"ground_item_disappeared", "actor_disappeared_or_dead"})

AMBIGUOUS_ITEM_IDENTITY = "ambiguous_item_identity"
ACTION_COMPLETED = "completed"
ITEM_FAILURE_REASONS = frozenset(
    {
        "item_lost",
        "item_replaced",
        "source_changed",
        "destination_occupied",
        "destination_invalid",
        "quantity_invalid",
        "item_not_equippable",
        "equipment_slot_invalid",
        "inventory_full",
        "incompatible_stack",
        AMBIGUOUS_ITEM_IDENTITY,
        "server_rejected",
        "state_not_converged",
        "session_changed",
        "cancelled",
        "timeout",
    }
)

FORBIDDEN_KEYS = frozenset(
    {
        "verifier",
        "verifier_only",
        "verifier_state",
        "verifier_snapshot",
        "verifier_telemetry",
        "admin",
        "administrative",
        "administrative_setup",
        "gm",
        "gm_command",
        "gm_level",
        "sql",
        "query",
        "raw_packet",
        "raw_packets",
        "packet_bytes",
        "packet_payload",
        "cipher",
        "cipher_material",
        "secret",
        "secrets",
        "password",
        "token",
        "db_id",
        "database_id",
        "db_key",
        "item_id",
        "owner_id",
        "hidden_flag",
        "server_flag",
    }
)


class ObservationError(RuntimeError):
    """Structured observation failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str | None = None, **details: Any) -> None:
        self.code = code
        self.details = dict(details)
        super().__init__(message or code)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _reject_forbidden(value: Any, depth: int = 0) -> None:
    """Fail closed on verifier/admin/secret/database-identity fields."""
    if depth > 8:
        return
    if isinstance(value, Mapping):
        for key in value.keys():
            if isinstance(key, str) and key.lower() in FORBIDDEN_KEYS:
                raise ObservationError(
                    "verifier_field_rejected",
                    f"field {key!r} is not accepted by the player plane",
                    field=key,
                )
            _reject_forbidden(value[key], depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_forbidden(item, depth + 1)


def _utc_timestamp(clock: Callable[[], float] | None) -> str:
    now = clock() if clock is not None else time.time()
    moment = datetime.fromtimestamp(float(now), tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _visible_signature(window: str, vnum: int, sockets: list[int], attributes: list[dict[str, int]], flags: dict[str, Any]) -> str:
    """Bounded digest over cell-independent visible identity (never count)."""
    payload = json.dumps(
        {
            "window": window,
            "vnum": vnum,
            "sockets": list(sockets),
            "attributes": [dict(entry) for entry in attributes],
            "flags": dict(flags),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:SIGNATURE_LENGTH]


def _item_identity(record: Mapping[str, Any]) -> str:
    """Complete visible record identity used for conservative move pairing."""
    payload = json.dumps(
        {
            "vnum": record["vnum"],
            "count": record["count"],
            "sockets": list(record["sockets"]),
            "attributes": [dict(entry) for entry in record["attributes"]],
            "flags": dict(record["flags"]),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _unknown_map_identity() -> dict[str, Any]:
    return {"source": "unknown", "map_index": None, "map_name": None}


def _canonical_player(raw_player: Mapping[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    name = raw_player.get("name")
    if name is not None:
        if not isinstance(name, str):
            raise ObservationError("invalid_view", "player name must be a string")
        result["name"] = name
    dead = raw_player.get("dead")
    if dead is not None:
        if not isinstance(dead, bool):
            raise ObservationError("invalid_view", "player dead flag must be boolean")
        result["dead"] = dead
    for field in (
        "vid", "race", "x", "y", "z", "hp", "max_hp", "sp", "max_sp",
        "gold", "exp", "level", "mount_vnum", "hp_recovery", "sp_recovery",
    ):
        value = raw_player.get(field)
        if value is None:
            continue
        if not _is_int(value):
            raise ObservationError("invalid_view", f"player field {field} must be an integer", field=field)
        result[field] = value
    return result


class Observatory:
    """Canonical snapshots, deltas, cursors, conditions, and action evidence.

    One instance serves exactly one client session generation.  Successive
    ``capture()`` calls consume packet-derived views; revisions must be
    monotonically non-decreasing within the session or capture fails closed.
    """

    def __init__(
        self,
        client_instance_id: str,
        session_generation: int,
        history_limit: int = DEFAULT_HISTORY_LIMIT,
    ) -> None:
        if not isinstance(client_instance_id, str) or not client_instance_id or len(client_instance_id) > MAX_ID_LENGTH:
            raise ObservationError("invalid_argument", "client_instance_id must be a non-empty string")
        if not _is_int(session_generation) or session_generation < 0:
            raise ObservationError("invalid_argument", "session_generation must be a non-negative integer")
        if not _is_int(history_limit) or not 1 <= history_limit <= MAX_HISTORY_LIMIT:
            raise ObservationError(
                "invalid_argument",
                f"history_limit must be an integer in 1..{MAX_HISTORY_LIMIT}",
            )
        self._client_instance_id = client_instance_id
        self._session_generation = session_generation
        self._lock = threading.RLock()
        self._events: deque[dict[str, Any]] = deque(maxlen=history_limit)
        self._next_event_id = 1
        self._total_events = 0
        self._evicted = False
        self._last_revision: int | None = None
        self._map_generation: int | None = None
        self._snapshot: dict[str, Any] | None = None
        self._state: dict[str, Any] | None = None
        self._last_capture_events: list[dict[str, Any]] = []
        # Per-(window, cell) lineage: generation increments when the visible
        # signature changes or the cell is reused after becoming empty.
        self._cell_lineage: dict[tuple[str, int], dict[str, Any]] = {}
        self._entity_lineage: dict[int, dict[str, Any]] = {}
        self._ground_lineage: dict[int, dict[str, Any]] = {}
        self._affect_lineage: dict[tuple[int, int], dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # Capture and canonical snapshots
    # ------------------------------------------------------------------

    def capture(self, raw_view: Mapping[str, Any]) -> dict[str, Any]:
        """Consume one raw packet-derived view and return its snapshot."""
        with self._lock:
            if not isinstance(raw_view, Mapping):
                raise ObservationError("invalid_view", "raw view must be a mapping")
            if raw_view.get("ok") is False:
                raise ObservationError("invalid_view", "raw view reported failure", phase=raw_view.get("phase"))
            _reject_forbidden(raw_view)
            revision = raw_view.get("sequence")
            if not _is_int(revision) or revision < 0:
                raise ObservationError("invalid_view", "sequence must be a non-negative integer")
            if self._last_revision is not None and revision < self._last_revision:
                raise ObservationError(
                    "revision_regressed",
                    "view revision regressed within the session",
                    previous_revision=self._last_revision,
                    rejected_revision=revision,
                )
            map_generation = raw_view.get("map_generation")
            if not _is_int(map_generation) or map_generation < 0:
                raise ObservationError("invalid_view", "map_generation must be a non-negative integer")
            view_session = raw_view.get("session_generation")
            if view_session is not None:
                if not _is_int(view_session):
                    raise ObservationError("invalid_view", "session_generation must be an integer")
                if view_session != self._session_generation:
                    raise ObservationError(
                        "session_changed",
                        "raw view belongs to another session generation",
                        expected_session_generation=self._session_generation,
                        observed_session_generation=view_session,
                    )
            raw_player = raw_view.get("player")
            if not isinstance(raw_player, Mapping):
                raise ObservationError("invalid_view", "raw view requires a player mapping")
            raw_inventory = raw_view.get("inventory", [])
            raw_equipment = raw_view.get("equipment", [])
            raw_entities = raw_view.get("entities", [])
            raw_ground = raw_view.get("ground_items", [])
            raw_affects = raw_view.get("affects", [])
            raw_shop = raw_view.get("shop")
            for name, value in (
                ("inventory", raw_inventory),
                ("equipment", raw_equipment),
                ("entities", raw_entities),
                ("ground_items", raw_ground),
                ("affects", raw_affects),
            ):
                if not isinstance(value, list):
                    raise ObservationError("invalid_view", f"{name} must be an array")
            map_identity = raw_view.get("map_identity")
            if not isinstance(map_identity, Mapping):
                map_identity = _unknown_map_identity()

            observed_at = _utc_timestamp(None)
            monotonic_ms = time.monotonic_ns() // 1_000_000
            player = _canonical_player(raw_player)
            items = self._canonical_items(list(raw_inventory) + list(raw_equipment), revision)
            entities = self._canonical_entities(raw_entities, revision, map_generation)
            ground_items = self._canonical_ground_items(raw_ground, revision, map_generation)
            affects = self._canonical_affects(raw_affects, revision)
            shop = self._canonical_shop(raw_shop)
            previous = self._state

            current = {
                "revision": revision,
                "map_generation": map_generation,
                "player": player,
                "items": items,
                "entities": entities,
                "ground": ground_items,
                "affects": affects,
                "shop": shop,
            }
            rows = self._compute_event_rows(previous, current)
            events = self._finalize_events(rows, previous, current, observed_at, monotonic_ms)

            inventory_records = sorted(
                (record for (window, _cell), record in items.items() if window != EQUIPMENT_WINDOW),
                key=lambda record: (record["handle"]["window"], record["handle"]["cell"]),
            )
            equipment_records = sorted(
                (record for (window, _cell), record in items.items() if window == EQUIPMENT_WINDOW),
                key=lambda record: record["handle"]["cell"],
            )
            entity_records = [entities[vid] for vid in sorted(entities)]
            ground_records = [ground_items[vid] for vid in sorted(ground_items)]
            envelope = {
                "schema_version": SCHEMA_VERSION,
                "client_instance_id": self._client_instance_id,
                "session_generation": self._session_generation,
                "view_revision": revision,
                "map_generation": map_generation,
                "captured_at_utc": observed_at,
                "monotonic_ms": monotonic_ms,
                "source": SNAPSHOT_SOURCE,
                "map_identity": dict(map_identity),
                "player": player,
                "inventory": inventory_records,
                "equipment": equipment_records,
                "ground_items": ground_records,
                "entities": entity_records,
                "affects": [affects[key] for key in sorted(affects)],
                "shop": shop,
                "domain_provenance": {
                    MAP_DOMAIN: DOMAIN_PROVENANCE,
                    PLAYER_DOMAIN: DOMAIN_PROVENANCE,
                    INVENTORY_DOMAIN: DOMAIN_PROVENANCE,
                    EQUIPMENT_DOMAIN: DOMAIN_PROVENANCE,
                    GROUND_ITEMS_DOMAIN: DOMAIN_PROVENANCE,
                    ENTITIES_DOMAIN: DOMAIN_PROVENANCE,
                    AFFECTS_DOMAIN: DOMAIN_PROVENANCE,
                    **({SHOP_DOMAIN: DOMAIN_PROVENANCE} if shop is not None else {}),
                },
            }
            self._snapshot = envelope
            self._state = current
            self._last_revision = revision
            self._map_generation = map_generation
            self._last_capture_events = events
            return copy.deepcopy(envelope)

    def snapshot(self, domains: Any = None) -> dict[str, Any]:
        """Return the latest canonical snapshot, optionally domain-filtered."""
        with self._lock:
            if self._snapshot is None:
                raise ObservationError("no_snapshot", "no view has been captured yet")
            selected = self._normalize_domains(domains)
            envelope = copy.deepcopy(self._snapshot)
            if selected is None:
                return envelope
            filtered = {key: value for key, value in envelope.items() if key not in SNAPSHOT_DOMAINS}
            for domain in SNAPSHOT_DOMAINS:
                if domain in selected:
                    filtered[domain] = envelope[domain]
            filtered["domain_provenance"] = {
                domain: provenance
                for domain, provenance in envelope["domain_provenance"].items()
                if domain in selected
            }
            return filtered

    def cursor(self) -> dict[str, Any]:
        """Current structured cursor (schema version, scope, last event id)."""
        with self._lock:
            return self._make_cursor()

    # ------------------------------------------------------------------
    # Canonicalization helpers
    # ------------------------------------------------------------------

    def _canonical_items(
        self, raw_records: list[Any], revision: int
    ) -> dict[tuple[str, int], dict[str, Any]]:
        items: dict[tuple[str, int], dict[str, Any]] = {}
        for raw in raw_records:
            if not isinstance(raw, Mapping):
                raise ObservationError("invalid_view", "item records must be mappings")
            window = raw.get("window", INVENTORY_WINDOW)
            if not isinstance(window, str) or window not in ITEM_WINDOWS:
                raise ObservationError("invalid_view", f"unknown item window {window!r}")
            cell = raw.get("cell", raw.get("slot"))
            if not _is_int(cell):
                raise ObservationError("invalid_view", "item cell must be an integer", window=window)
            if (window, cell) in items:
                raise ObservationError(
                    "invalid_view",
                    "duplicate item record for one normalized window/cell",
                    window=window,
                    cell=cell,
                )
            low, high = WINDOW_CELL_BOUNDS[window]
            if not low <= cell <= high:
                raise ObservationError(
                    "invalid_view",
                    f"cell {cell} outside {window} bounds {low}..{high}",
                    window=window,
                    cell=cell,
                )
            vnum = raw.get("vnum")
            if not _is_int(vnum) or vnum < 0:
                raise ObservationError("invalid_view", "item vnum must be a non-negative integer")
            count = raw.get("count")
            if not _is_int(count) or count < 0 or count > STACK_MAX:
                raise ObservationError(
                    "invalid_view",
                    f"item count must be an integer in 0..{STACK_MAX}",
                    vnum=vnum,
                )
            if count == 0:
                continue
            sockets_value = raw.get("sockets", [0, 0, 0])
            if not isinstance(sockets_value, list) or len(sockets_value) != SOCKET_COUNT:
                raise ObservationError("invalid_view", f"sockets must hold exactly {SOCKET_COUNT} entries")
            sockets: list[int] = []
            for socket in sockets_value:
                if not _is_int(socket) or not SIGNED_32_MIN <= socket <= SIGNED_32_MAX:
                    raise ObservationError("invalid_view", "socket values must be signed 32-bit integers")
                sockets.append(socket)
            attributes_value = raw.get("attributes", [])
            if not isinstance(attributes_value, list) or len(attributes_value) > NATIVE_ATTRIBUTE_COUNT:
                raise ObservationError(
                    "invalid_view",
                    f"attributes must hold at most {NATIVE_ATTRIBUTE_COUNT} entries",
                )
            attributes: list[dict[str, int]] = []
            for entry in attributes_value:
                if not isinstance(entry, Mapping) or set(entry) != {"type", "value"}:
                    raise ObservationError("invalid_view", "attribute entries require type and value")
                attr_type = entry["type"]
                attr_value = entry["value"]
                if not _is_int(attr_type) or not 0 <= attr_type <= 255:
                    raise ObservationError("invalid_view", "attribute type must be an integer in 0..255")
                if not _is_int(attr_value) or not SIGNED_16_MIN <= attr_value <= SIGNED_16_MAX:
                    raise ObservationError("invalid_view", "attribute values must be signed 16-bit integers")
                if attr_type != 0:
                    attributes.append({"type": attr_type, "value": attr_value})
            flags_value = raw.get("flags", {})
            if not isinstance(flags_value, Mapping) or set(flags_value) - {"item", "anti", "highlight"}:
                raise ObservationError("invalid_view", "flags accept only item, anti, highlight")
            flags = {
                "item": flags_value.get("item", 0),
                "anti": flags_value.get("anti", 0),
                "highlight": flags_value.get("highlight", False),
            }
            for name in ("item", "anti"):
                if not _is_int(flags[name]) or flags[name] < 0:
                    raise ObservationError("invalid_view", f"flag {name} must be a non-negative integer")
            if not isinstance(flags["highlight"], bool):
                raise ObservationError("invalid_view", "flag highlight must be boolean")
            equipped_present = raw.get("equipped")
            if equipped_present is not None and not isinstance(equipped_present, bool):
                raise ObservationError("invalid_view", "equipped must be boolean")
            record_provenance = raw.get("provenance")
            if record_provenance is not None and record_provenance != DOMAIN_PROVENANCE:
                raise ObservationError(
                    "invalid_view",
                    "item provenance must be client_packets",
                    window=window,
                    cell=cell,
                )
            signature = _visible_signature(window, vnum, sockets, attributes, flags)
            lineage = self._cell_lineage.get((window, cell))
            if lineage is None:
                generation, first_seen = 1, revision
            elif lineage["signature"] is None or lineage["signature"] != signature:
                generation = lineage["generation"] + 1
                first_seen = revision
            else:
                generation, first_seen = lineage["generation"], lineage["first_seen"]
            self._cell_lineage[(window, cell)] = {
                "generation": generation,
                "signature": signature,
                "first_seen": first_seen,
            }
            handle = {
                "window": window,
                "cell": cell,
                "generation": generation,
                "first_seen_revision": first_seen,
                "view_revision": revision,
                "session_generation": self._session_generation,
                "signature": signature,
            }
            items[(window, cell)] = {
                "handle": handle,
                "vnum": vnum,
                "count": count,
                "sockets": sockets,
                "attributes": attributes,
                "flags": flags,
                "equipped": window == EQUIPMENT_WINDOW,
                "provenance": DOMAIN_PROVENANCE,
            }
        # Cells that became empty keep their generation for reuse detection.
        occupied = set(items)
        for key, lineage in self._cell_lineage.items():
            if key not in occupied and lineage["signature"] is not None:
                lineage["signature"] = None
        return items

    def _canonical_entities(
        self, raw_entities: list[Any], revision: int, map_generation: int
    ) -> dict[int, dict[str, Any]]:
        entities: dict[int, dict[str, Any]] = {}
        for raw in raw_entities:
            if not isinstance(raw, Mapping):
                continue
            vid = raw.get("vid")
            if not _is_int(vid) or vid <= 0:
                continue
            position = {}
            valid = True
            for field in POSITION_FIELDS:
                value = raw.get(field)
                if not _is_int(value):
                    valid = False
                    break
                position[field] = value
            if not valid:
                continue
            race = raw.get("race", 0)
            if not _is_int(race) or race < 0:
                race = 0
            kind = raw.get("kind", raw.get("entity_type", "character"))
            if not isinstance(kind, str) or not kind:
                kind = "character"
            name = raw.get("name", "")
            if not isinstance(name, str):
                name = ""
            level = raw.get("level")
            if level is not None and not _is_int(level):
                level = None
            hp_percent = raw.get("hp_percent")
            if hp_percent is not None and not _is_int(hp_percent):
                hp_percent = None
            owner_vid = raw.get("owner_vid")
            if owner_vid is not None and not _is_int(owner_vid):
                owner_vid = None
            dead = bool(raw.get("dead", False))
            signature = (race, kind, name)
            lineage = self._entity_lineage.get(vid)
            if lineage is None or lineage["signature"] != signature:
                generation, first_seen = (lineage["generation"] + 1 if lineage else 1), revision
            else:
                generation, first_seen = lineage["generation"], lineage["first_seen"]
            self._entity_lineage[vid] = {"generation": generation, "signature": signature, "first_seen": first_seen}
            entities[vid] = {
                "vid": vid,
                "race": race,
                "name": name,
                "entity_type": kind,
                **position,
                "level": level,
                "hp_percent": hp_percent,
                "owner_vid": owner_vid,
                "dead": dead,
                "attackable": kind == "monster" and not dead,
                "handle": {
                    "vid": vid,
                    "generation": generation,
                    "first_seen_revision": first_seen,
                    "view_revision": revision,
                    "session_generation": self._session_generation,
                    "map_generation": map_generation,
                },
            }
        return entities

    def _canonical_ground_items(
        self, raw_items: list[Any], revision: int, map_generation: int
    ) -> dict[int, dict[str, Any]]:
        ground: dict[int, dict[str, Any]] = {}
        for raw in raw_items:
            if not isinstance(raw, Mapping):
                continue
            vid = raw.get("vid")
            vnum = raw.get("vnum")
            count = raw.get("count", 1)
            if not _is_int(vid) or vid <= 0 or not _is_int(vnum) or vnum < 0:
                continue
            if not _is_int(count) or count <= 0:
                continue
            position = {}
            valid = True
            for field in POSITION_FIELDS:
                value = raw.get(field)
                if not _is_int(value):
                    valid = False
                    break
                position[field] = value
            if not valid:
                continue
            owner = raw.get("owner", "")
            if not isinstance(owner, str):
                owner = ""
            signature = (vnum, owner)
            lineage = self._ground_lineage.get(vid)
            if lineage is None or lineage["signature"] != signature:
                generation, first_seen = (lineage["generation"] + 1 if lineage else 1), revision
            else:
                generation, first_seen = lineage["generation"], lineage["first_seen"]
            self._ground_lineage[vid] = {"generation": generation, "signature": signature, "first_seen": first_seen}
            ground[vid] = {
                "vid": vid,
                "vnum": vnum,
                "count": count,
                **position,
                "owner": owner,
                "handle": {
                    "vid": vid,
                    "generation": generation,
                    "first_seen_revision": first_seen,
                    "view_revision": revision,
                    "session_generation": self._session_generation,
                    "map_generation": map_generation,
                },
            }
        return ground

    def _canonical_shop(self, raw_shop: Any) -> dict[str, Any] | None:
        """Pass through the native open-shop offer verbatim.

        The native bridge already drops empty vnum-0 slots and publishes
        server-authoritative prices; the Observatory adds no identity of
        its own.  A closed shop is ``null`` in the raw view and stays
        ``None`` here so the domain disappears from provenance rather than
        advertising an empty store.
        """
        if raw_shop is None:
            return None
        if not isinstance(raw_shop, Mapping):
            raise ObservationError("invalid_view", "shop must be an object or null")
        owner_vid = raw_shop.get("owner_vid")
        items = raw_shop.get("items", [])
        if not _is_int(owner_vid) or owner_vid <= 0:
            raise ObservationError("invalid_view", "shop owner_vid must be positive")
        if not isinstance(items, list):
            raise ObservationError("invalid_view", "shop items must be an array")
        canonical_items = []
        for item in items:
            if not isinstance(item, Mapping):
                raise ObservationError("invalid_view", "shop item must be an object")
            vnum = item.get("vnum")
            price = item.get("price")
            count = item.get("count")
            display_pos = item.get("display_pos")
            if not all(_is_int(value) and value >= 0 for value in (vnum, price)):
                raise ObservationError("invalid_view", "shop item vnum/price invalid")
            if not _is_int(count) or not _is_int(display_pos):
                raise ObservationError("invalid_view", "shop item count/pos invalid")
            canonical_items.append(
                {
                    "vnum": int(vnum),
                    "price": int(price),
                    "count": int(count),
                    "display_pos": int(display_pos),
                }
            )
        return {"owner_vid": int(owner_vid), "items": canonical_items}

    def _canonical_affects(
        self, raw_affects: list[Any], revision: int
    ) -> dict[tuple[int, int], dict[str, Any]]:
        """Canonicalize packet-shaped affects keyed by (type, apply_on).

        The native bridge stores the client-visible collection under exactly
        this protocol-expressible pair: an add inserts or replaces the key
        and a remove deletes it.  Duplicate server affects that collapse onto
        one wire key are therefore indistinguishable client-side; no
        occurrence identity is manufactured here.
        """
        affects: dict[tuple[int, int], dict[str, Any]] = {}
        for raw in raw_affects:
            if not isinstance(raw, Mapping):
                raise ObservationError("invalid_view", "affect records must be mappings")
            unknown = set(raw) - set(AFFECT_FIELDS)
            if unknown:
                raise ObservationError(
                    "invalid_view",
                    f"affect record rejects fields {sorted(str(field) for field in unknown)}",
                    fields=sorted(str(field) for field in unknown),
                )
            missing = set(AFFECT_FIELDS) - set(raw)
            if missing:
                raise ObservationError(
                    "invalid_view",
                    f"affect record requires fields {sorted(missing)}",
                    fields=sorted(missing),
                )
            values: dict[str, int] = {}
            for field in AFFECT_FIELDS:
                value = raw[field]
                low, high = _AFFECT_FIELD_BOUNDS[field]
                if not _is_int(value) or not low <= value <= high:
                    raise ObservationError(
                        "invalid_view",
                        f"affect field {field} outside exact wire bounds {low}..{high}",
                        field=field,
                    )
                values[field] = value
            key = (values["type"], values["apply_on"])
            if key in affects:
                raise ObservationError(
                    "invalid_view",
                    "duplicate affect record for one (type, apply_on) wire key",
                    type=values["type"],
                    apply_on=values["apply_on"],
                )
            if len(affects) >= MAX_AFFECT_RECORDS:
                raise ObservationError(
                    "invalid_view",
                    f"affect collection exceeds the bounded record cap of {MAX_AFFECT_RECORDS}",
                )
            signature = tuple(values[field] for field in AFFECT_FIELDS[2:])
            lineage = self._affect_lineage.get(key)
            if lineage is None or lineage["signature"] != signature:
                generation, first_seen = (lineage["generation"] + 1 if lineage else 1), revision
            else:
                generation, first_seen = lineage["generation"], lineage["first_seen"]
            self._affect_lineage[key] = {"generation": generation, "signature": signature, "first_seen": first_seen}
            affects[key] = {
                "type": values["type"],
                "apply_on": values["apply_on"],
                "apply_value": values["apply_value"],
                "flag": values["flag"],
                "duration": values["duration"],
                "sp_cost": values["sp_cost"],
                "handle": {
                    "type": values["type"],
                    "apply_on": values["apply_on"],
                    "generation": generation,
                    "first_seen_revision": first_seen,
                    "view_revision": revision,
                    "session_generation": self._session_generation,
                },
                "provenance": DOMAIN_PROVENANCE,
            }
        # Keys that disappeared keep their lineage; a later re-add is a new
        # occurrence and must not inherit the previous generation.
        occupied = set(affects)
        for key, lineage in self._affect_lineage.items():
            if key not in occupied and lineage["signature"] is not None:
                lineage["signature"] = None
        return affects

    def _affect_rows(self, rows, prev_affects, curr_affects) -> None:
        rank = DELTA_DOMAIN_RANK[AFFECTS_DOMAIN]
        for key in sorted(set(prev_affects) - set(curr_affects)):
            gone = prev_affects[key]
            rows.append(
                (
                    rank,
                    ("affect",) + key,
                    "affect_removed",
                    (),
                    {
                        "type": gone["type"],
                        "apply_on": gone["apply_on"],
                        "generation": gone["handle"]["generation"],
                    },
                )
            )
        for key in sorted(set(curr_affects) - set(prev_affects)):
            rows.append((rank, ("affect",) + key, "affect_added", (), {"affect": curr_affects[key]}))
        for key in sorted(set(prev_affects) & set(curr_affects)):
            before = prev_affects[key]
            after = curr_affects[key]
            changes = {}
            for field in AFFECT_FIELDS[2:]:
                if before[field] != after[field]:
                    changes[field] = {"from": before[field], "to": after[field]}
            if changes:
                rows.append(
                    (
                        rank,
                        ("affect",) + key,
                        "affect_changed",
                        (),
                        {
                            "type": after["type"],
                            "apply_on": after["apply_on"],
                            "generation": after["handle"]["generation"],
                            "changes": changes,
                        },
                    )
                )

    # ------------------------------------------------------------------
    # Deterministic typed deltas
    # ------------------------------------------------------------------

    def _compute_event_rows(
        self, previous: dict[str, Any] | None, current: dict[str, Any]
    ) -> list[tuple[int, tuple, str, tuple, dict[str, Any]]]:
        rows: list[tuple[int, tuple, str, tuple, dict[str, Any]]] = []
        if previous is None:
            return rows
        prev_map = previous["map_generation"]
        curr_map = current["map_generation"]
        if prev_map != curr_map:
            rows.append(
                (
                    DELTA_DOMAIN_RANK[MAP_DOMAIN],
                    (),
                    "map_changed",
                    (),
                    {"from_map_generation": prev_map, "to_map_generation": curr_map},
                )
            )
            # Map-scoped actor and ground-item scopes reset wholesale with the
            # map_changed event; per-entity events would restate the reset.
        else:
            self._entity_rows(rows, previous["entities"], current["entities"])
            self._ground_rows(rows, previous["ground"], current["ground"])
        self._player_rows(rows, previous["player"], current["player"])
        self._item_rows(rows, previous["items"], current["items"])
        self._affect_rows(rows, previous["affects"], current["affects"])
        return rows

    def _player_rows(self, rows, prev_player, curr_player) -> None:
        rank = DELTA_DOMAIN_RANK[PLAYER_DOMAIN]
        prev_pos = {field: prev_player[field] for field in POSITION_FIELDS if field in prev_player}
        curr_pos = {field: curr_player[field] for field in POSITION_FIELDS if field in curr_player}
        if prev_pos and curr_pos and prev_pos != curr_pos:
            rows.append(
                (
                    rank,
                    ("position",),
                    "player_position_changed",
                    (),
                    {"from": prev_pos, "to": curr_pos},
                )
            )
        for point in PLAYER_POINT_FIELDS:
            if point in prev_player and point in curr_player and prev_player[point] != curr_player[point]:
                rows.append(
                    (
                        rank,
                        (point,),
                        "player_point_changed",
                        (),
                        {"point": point, "from": prev_player[point], "to": curr_player[point]},
                    )
                )
        if "gold" in prev_player and "gold" in curr_player and prev_player["gold"] != curr_player["gold"]:
            rows.append(
                (
                    rank,
                    ("gold",),
                    "yang_changed",
                    (),
                    {
                        "from_gold": prev_player["gold"],
                        "to_gold": curr_player["gold"],
                        "delta": curr_player["gold"] - prev_player["gold"],
                    },
                )
            )

    def _entity_rows(self, rows, prev_entities, curr_entities) -> None:
        rank = DELTA_DOMAIN_RANK[ENTITIES_DOMAIN]
        for vid in sorted(set(prev_entities) - set(curr_entities)):
            gone = prev_entities[vid]
            rows.append(
                (
                    rank,
                    (vid,),
                    "entity_disappeared",
                    (),
                    {
                        "vid": vid,
                        "generation": gone["handle"]["generation"],
                        "race": gone["race"],
                        "entity_type": gone["entity_type"],
                    },
                )
            )
        for vid in sorted(set(curr_entities) - set(prev_entities)):
            rows.append((rank, (vid,), "entity_appeared", (), {"entity": curr_entities[vid]}))
        for vid in sorted(set(prev_entities) & set(curr_entities)):
            before = prev_entities[vid]
            after = curr_entities[vid]
            changes = {}
            for field in ENTITY_DIFF_FIELDS:
                if before.get(field) != after.get(field):
                    changes[field] = {"from": before.get(field), "to": after.get(field)}
            if changes:
                rows.append((rank, (vid,), "entity_changed", (), {"vid": vid, "changes": changes}))

    def _ground_rows(self, rows, prev_ground, curr_ground) -> None:
        rank = DELTA_DOMAIN_RANK[GROUND_ITEMS_DOMAIN]
        for vid in sorted(set(prev_ground) - set(curr_ground)):
            gone = prev_ground[vid]
            rows.append(
                (
                    rank,
                    (vid,),
                    "ground_item_disappeared",
                    (),
                    {
                        "vid": vid,
                        "vnum": gone["vnum"],
                        "count": gone["count"],
                        "generation": gone["handle"]["generation"],
                    },
                )
            )
        for vid in sorted(set(curr_ground) - set(prev_ground)):
            rows.append((rank, (vid,), "ground_item_appeared", (), {"item": curr_ground[vid]}))
        for vid in sorted(set(prev_ground) & set(curr_ground)):
            before = prev_ground[vid]
            after = curr_ground[vid]
            same_visible = before["vnum"] == after["vnum"] and before["count"] == after["count"]
            if same_visible and before["owner"] != after["owner"]:
                rows.append(
                    (
                        rank,
                        (vid,),
                        "ground_item_ownership_changed",
                        (),
                        {
                            "vid": vid,
                            "from_owner": before["owner"],
                            "to_owner": after["owner"],
                            "generation": after["handle"]["generation"],
                        },
                    )
                )
            elif not same_visible:
                rows.append(
                    (
                        rank,
                        (vid,),
                        "ground_item_disappeared",
                        (),
                        {
                            "vid": vid,
                            "vnum": before["vnum"],
                            "count": before["count"],
                            "generation": before["handle"]["generation"],
                        },
                    )
                )
                rows.append((rank, (vid,), "ground_item_appeared", (), {"item": after}))

    def _item_rows(self, rows, prev_items, curr_items) -> None:
        removed_keys: list[tuple[str, int]] = []
        added_keys: list[tuple[str, int]] = []
        for key in sorted(set(prev_items) & set(curr_items)):
            before = prev_items[key]
            after = curr_items[key]
            if before["vnum"] != after["vnum"] or before["flags"] != after["flags"]:
                # Identity replaced in place: no typed sub-field event applies.
                removed_keys.append(key)
                added_keys.append(key)
                continue
            window, cell = key
            domain = EQUIPMENT_DOMAIN if window == EQUIPMENT_WINDOW else INVENTORY_DOMAIN
            rank = DELTA_DOMAIN_RANK[domain]
            generation = after["handle"]["generation"]
            if before["count"] != after["count"]:
                rows.append(
                    (
                        rank,
                        (window, cell),
                        "inventory_count_changed",
                        (),
                        {
                            "window": window,
                            "cell": cell,
                            "generation": generation,
                            "vnum": after["vnum"],
                            "from_count": before["count"],
                            "to_count": after["count"],
                        },
                    )
                )
            for index, (old_socket, new_socket) in enumerate(zip(before["sockets"], after["sockets"])):
                if old_socket != new_socket:
                    rows.append(
                        (
                            rank,
                            (window, cell),
                            "inventory_socket_changed",
                            (index,),
                            {
                                "window": window,
                                "cell": cell,
                                "generation": generation,
                                "vnum": after["vnum"],
                                "index": index,
                                "from": old_socket,
                                "to": new_socket,
                            },
                        )
                    )
            old_attributes = {entry["type"]: entry["value"] for entry in before["attributes"]}
            new_attributes = {entry["type"]: entry["value"] for entry in after["attributes"]}
            for attr_type in sorted(set(old_attributes) | set(new_attributes)):
                old_value = old_attributes.get(attr_type, 0)
                new_value = new_attributes.get(attr_type, 0)
                if old_value != new_value:
                    rows.append(
                        (
                            rank,
                            (window, cell),
                            "inventory_attribute_changed",
                            (attr_type,),
                            {
                                "window": window,
                                "cell": cell,
                                "generation": generation,
                                "vnum": after["vnum"],
                                "type": attr_type,
                                "from_value": old_value,
                                "to_value": new_value,
                            },
                        )
                    )
        removed_keys.extend(sorted(set(prev_items) - set(curr_items)))
        added_keys.extend(sorted(set(curr_items) - set(prev_items)))

        groups_removed: dict[str, list[tuple[str, int]]] = {}
        groups_added: dict[str, list[tuple[str, int]]] = {}
        for key in removed_keys:
            groups_removed.setdefault(_item_identity(prev_items[key]), []).append(key)
        for key in added_keys:
            groups_added.setdefault(_item_identity(curr_items[key]), []).append(key)
        correlated: dict[tuple[str, int], tuple[str, int]] = {}
        for identity, sources in groups_removed.items():
            destinations = groups_added.get(identity)
            # Conservative correlation: exactly one source may pair with
            # exactly one identical destination; anything ambiguous stays an
            # explicit removal/addition and never claims item identity.
            if destinations is not None and len(sources) == 1 and len(destinations) == 1:
                correlated[sources[0]] = destinations[0]

        uncorrelated_removed = [key for key in removed_keys if key not in correlated]
        uncorrelated_added = [key for key in added_keys if key not in correlated.values()]
        for key in uncorrelated_removed:
            record = prev_items[key]
            window = key[0]
            domain = EQUIPMENT_DOMAIN if window == EQUIPMENT_WINDOW else INVENTORY_DOMAIN
            rows.append(
                (
                    DELTA_DOMAIN_RANK[domain],
                    key,
                    "inventory_item_removed",
                    (),
                    {"record": record},
                )
            )
        for key in uncorrelated_added:
            record = curr_items[key]
            window = key[0]
            domain = EQUIPMENT_DOMAIN if window == EQUIPMENT_WINDOW else INVENTORY_DOMAIN
            rows.append(
                (
                    DELTA_DOMAIN_RANK[domain],
                    key,
                    "inventory_item_added",
                    (),
                    {"record": record},
                )
            )
        for source_key, destination_key in correlated.items():
            source = prev_items[source_key]
            destination = curr_items[destination_key]
            source_window = source_key[0]
            destination_window = destination_key[0]
            source_equipment = source_window == EQUIPMENT_WINDOW
            destination_equipment = destination_window == EQUIPMENT_WINDOW
            if not source_equipment and not destination_equipment:
                rows.append(
                    (
                        DELTA_DOMAIN_RANK[INVENTORY_DOMAIN],
                        destination_key,
                        "inventory_item_moved",
                        (),
                        {
                            "window": destination_window,
                            "cell": destination_key[1],
                            "generation": destination["handle"]["generation"],
                            "signature": destination["handle"]["signature"],
                            "vnum": destination["vnum"],
                            "count": destination["count"],
                            "from_window": source_window,
                            "from_cell": source_key[1],
                            "from_generation": source["handle"]["generation"],
                            "to_window": destination_window,
                            "to_cell": destination_key[1],
                            "to_generation": destination["handle"]["generation"],
                            "record": destination,
                        },
                    )
                )
                continue
            if not source_equipment and destination_equipment:
                rows.append(
                    (
                        DELTA_DOMAIN_RANK[EQUIPMENT_DOMAIN],
                        destination_key,
                        "item_equipped",
                        (),
                        {
                            "slot": destination_key[1],
                            "from_window": source_window,
                            "from_cell": source_key[1],
                            "from_generation": source["handle"]["generation"],
                            "record": destination,
                        },
                    )
                )
            elif source_equipment and not destination_equipment:
                rows.append(
                    (
                        DELTA_DOMAIN_RANK[EQUIPMENT_DOMAIN],
                        source_key,
                        "item_unequipped",
                        (),
                        {
                            "slot": source_key[1],
                            "to_window": destination_window,
                            "to_cell": destination_key[1],
                            "to_generation": destination["handle"]["generation"],
                            "record": destination,
                        },
                    )
                )
            else:
                rows.append(
                    (
                        DELTA_DOMAIN_RANK[EQUIPMENT_DOMAIN],
                        source_key,
                        "item_unequipped",
                        (),
                        {
                            "slot": source_key[1],
                            "to_window": destination_window,
                            "to_cell": destination_key[1],
                            "to_generation": destination["handle"]["generation"],
                            "record": destination,
                        },
                    )
                )
                rows.append(
                    (
                        DELTA_DOMAIN_RANK[EQUIPMENT_DOMAIN],
                        destination_key,
                        "item_equipped",
                        (),
                        {
                            "slot": destination_key[1],
                            "from_window": source_window,
                            "from_cell": source_key[1],
                            "from_generation": source["handle"]["generation"],
                            "record": destination,
                        },
                    )
                )

    def _finalize_events(
        self,
        rows: list[tuple[int, tuple, str, tuple, dict[str, Any]]],
        previous: dict[str, Any] | None,
        current: dict[str, Any],
        observed_at: str,
        monotonic_ms: int,
    ) -> list[dict[str, Any]]:
        rows.sort(key=lambda row: (row[0], row[1], row[2], row[3]))
        from_revision = previous["revision"] if previous is not None else current["revision"]
        events: list[dict[str, Any]] = []
        for rank, _key, event_type, _sub, data in rows:
            event = {
                "schema_version": SCHEMA_VERSION,
                "event_id": self._next_event_id,
                "type": event_type,
                "client_instance_id": self._client_instance_id,
                "session_generation": self._session_generation,
                "from_revision": from_revision,
                "to_revision": current["revision"],
                "map_generation": current["map_generation"],
                "observed_at_utc": observed_at,
                "domain": RANK_DELTA_DOMAIN[rank],
                "data": data,
            }
            self._append_event(event)
            events.append(event)
        return events

    def _append_event(self, event: dict[str, Any]) -> None:
        if self._events.maxlen is not None and len(self._events) >= self._events.maxlen:
            self._evicted = True
        self._events.append(event)
        self._next_event_id += 1
        self._total_events += 1

    # ------------------------------------------------------------------
    # Bounded cursor and change reads
    # ------------------------------------------------------------------

    def _make_cursor(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "client_instance_id": self._client_instance_id,
            "session_generation": self._session_generation,
            "map_generation": self._map_generation if self._map_generation is not None else 0,
            "last_event_id": self._next_event_id - 1,
        }

    def _normalize_domains(self, domains: Any) -> set[str] | None:
        if domains is None:
            return None
        if isinstance(domains, str) or not isinstance(domains, (list, tuple, set, frozenset)):
            raise ObservationError("invalid_domain", "domains must be a sequence of names")
        selected: set[str] = set()
        for name in domains:
            resolved = DOMAIN_ALIASES.get(name, name) if isinstance(name, str) else None
            if resolved not in SNAPSHOT_DOMAINS:
                raise ObservationError("invalid_domain", f"unknown domain {name!r}", domain=name)
            selected.add(resolved)
        return selected

    def changes(
        self,
        cursor: Any = None,
        domains: Any = None,
        limit: int = DEFAULT_CHANGE_LIMIT,
        require_map_generation: bool = False,
    ) -> dict[str, Any]:
        """Ordered events after ``cursor`` plus the next structured cursor."""
        with self._lock:
            if not _is_int(limit) or not 1 <= limit <= MAX_CHANGE_LIMIT:
                raise ObservationError(
                    "invalid_argument",
                    f"limit must be an integer in 1..{MAX_CHANGE_LIMIT}",
                )
            selected_domains = self._normalize_domains(domains)
            if cursor is None:
                last_event_id = 0
            else:
                last_event_id = self._validate_cursor(cursor)
            retained_first = self._events[0]["event_id"] if self._events else None
            if cursor is not None:
                # A None cursor serves retained history from its oldest event;
                # only an explicit cursor can reference evicted events.
                if retained_first is not None:
                    if last_event_id < retained_first - 1:
                        raise ObservationError(
                            "cursor_expired",
                            "requested events precede retained history",
                            oldest_retained_event_id=retained_first,
                            requested_after_event_id=last_event_id,
                        )
                elif self._total_events > 0 and last_event_id < self._next_event_id - 1:
                    raise ObservationError(
                        "cursor_expired",
                        "requested events precede retained history",
                        oldest_retained_event_id=None,
                        requested_after_event_id=last_event_id,
                    )
            if require_map_generation and cursor is not None:
                if cursor["map_generation"] != self._map_generation:
                    raise ObservationError(
                        "map_generation_changed",
                        "cursor map scope no longer matches the current map",
                        cursor_map_generation=cursor["map_generation"],
                        current_map_generation=self._map_generation,
                    )
            matching = [
                event
                for event in self._events
                if event["event_id"] > last_event_id
                and (selected_domains is None or event["domain"] in selected_domains)
            ]
            returned = matching[:limit]
            has_more = len(matching) > limit
            next_last = returned[-1]["event_id"] if returned else last_event_id
            next_cursor = self._make_cursor()
            next_cursor["last_event_id"] = next_last
            return {
                "schema_version": SCHEMA_VERSION,
                "client_instance_id": self._client_instance_id,
                "session_generation": self._session_generation,
                "map_generation": self._map_generation,
                "events": copy.deepcopy(returned),
                "next_cursor": next_cursor,
                "has_more": has_more,
            }

    def _validate_cursor(self, cursor: Any) -> int:
        required = {
            "schema_version",
            "client_instance_id",
            "session_generation",
            "map_generation",
            "last_event_id",
        }
        if not isinstance(cursor, Mapping) or set(cursor) != required:
            raise ObservationError("cursor_invalid", "cursor must be a structured value with exact fields")
        if cursor["schema_version"] != SCHEMA_VERSION:
            raise ObservationError("cursor_invalid", "unsupported cursor schema version")
        if cursor["client_instance_id"] != self._client_instance_id or cursor["session_generation"] != self._session_generation:
            raise ObservationError(
                "session_changed",
                "cursor belongs to another client instance or session generation",
                cursor_client_instance_id=cursor["client_instance_id"],
                cursor_session_generation=cursor["session_generation"],
            )
        for field in ("session_generation", "map_generation", "last_event_id"):
            if not _is_int(cursor[field]) or cursor[field] < 0:
                raise ObservationError("cursor_invalid", f"cursor field {field} must be a non-negative integer")
        if cursor["last_event_id"] >= self._next_event_id:
            raise ObservationError(
                "cursor_invalid",
                "cursor points past the newest known event",
                last_event_id=cursor["last_event_id"],
            )
        return cursor["last_event_id"]

    # ------------------------------------------------------------------
    # Structured conditions and bounded waits
    # ------------------------------------------------------------------

    def wait_for(
        self,
        condition: Mapping[str, Any],
        observe: Callable[[], Mapping[str, Any]],
        timeout_ms: int,
        poll_interval_ms: int = DEFAULT_POLL_INTERVAL_MS,
        cancel: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Poll ``observe`` until a whitelisted condition holds or a bound hits."""
        normalized = self._normalize_condition(condition)
        if not _is_int(timeout_ms) or not 1 <= timeout_ms <= MAX_WAIT_TIMEOUT_MS:
            raise ObservationError(
                "invalid_argument",
                f"timeout_ms must be an integer in 1..{MAX_WAIT_TIMEOUT_MS}",
            )
        if not _is_int(poll_interval_ms) or not MIN_POLL_INTERVAL_MS <= poll_interval_ms <= MAX_POLL_INTERVAL_MS:
            raise ObservationError(
                "invalid_argument",
                f"poll_interval_ms must be an integer in {MIN_POLL_INTERVAL_MS}..{MAX_POLL_INTERVAL_MS}",
            )
        if cancel is not None and not callable(cancel):
            raise ObservationError("invalid_argument", "cancel must be callable")
        quiet_ms = normalized.get("quiet_ms")
        if quiet_ms is not None and quiet_ms > timeout_ms:
            raise ObservationError(
                "invalid_condition",
                "quiet_ms can never elapse within timeout_ms",
                quiet_ms=quiet_ms,
                timeout_ms=timeout_ms,
            )
        started = time.monotonic()
        deadline = started + timeout_ms / 1000.0
        with self._lock:
            before_revision = self._last_revision
            baseline_map = self._map_generation
        context: dict[str, Any] = {"baseline_map": baseline_map, "quiet_since": None}
        collected: list[dict[str, Any]] = []
        while True:
            if cancel is not None and cancel():
                return self._wait_result(
                    reason="cancelled",
                    condition=normalized,
                    before_revision=before_revision,
                    after_revision=self._last_revision,
                    deltas=collected,
                    started=started,
                    state=None,
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self._wait_result(
                    reason="timeout",
                    condition=normalized,
                    before_revision=before_revision,
                    after_revision=self._last_revision,
                    deltas=collected,
                    started=started,
                    state=None,
                )
            try:
                snapshot = self.capture(observe())
            except ObservationError as error:
                if error.code != "session_changed":
                    raise
                return self._wait_result(
                    reason="session_changed",
                    condition=normalized,
                    before_revision=before_revision,
                    after_revision=self._last_revision,
                    deltas=collected,
                    started=started,
                    state=None,
                )
            with self._lock:
                fresh_events = list(self._last_capture_events)
            for event in fresh_events:
                collected.append(event)
            del collected[MAX_WAIT_DELTAS:]
            if context["quiet_since"] is None:
                context["quiet_since"] = time.monotonic()
            if context["baseline_map"] is None:
                context["baseline_map"] = snapshot["map_generation"]
            elif (
                normalized["kind"] in MAP_SCOPED_CONDITIONS
                and snapshot["map_generation"] != context["baseline_map"]
            ):
                return self._wait_result(
                    reason="map_generation_changed",
                    condition=normalized,
                    before_revision=before_revision,
                    after_revision=snapshot["view_revision"],
                    deltas=collected,
                    started=started,
                    state={"from_map_generation": context["baseline_map"],
                           "map_generation": snapshot["map_generation"]},
                )
            met, state = self._evaluate_condition(normalized, snapshot, fresh_events, context)
            if met:
                return self._wait_result(
                    reason="condition_met",
                    condition=normalized,
                    before_revision=before_revision,
                    after_revision=snapshot["view_revision"],
                    deltas=collected,
                    started=started,
                    state=state,
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                continue
            time.sleep(min(poll_interval_ms / 1000.0, remaining))

    def _wait_result(
        self,
        *,
        reason: str,
        condition: Mapping[str, Any],
        before_revision: int | None,
        after_revision: int | None,
        deltas: list[dict[str, Any]],
        started: float,
        state: Any,
    ) -> dict[str, Any]:
        with self._lock:
            return {
                "schema_version": SCHEMA_VERSION,
                "ok": reason == "condition_met",
                "reason": reason,
                "condition": dict(condition),
                "before_revision": before_revision,
                "after_revision": after_revision,
                "deltas": deltas,
                "next_cursor": self._make_cursor(),
                "elapsed_ms": int((time.monotonic() - started) * 1000),
                "state": state,
                "session_generation": self._session_generation,
                "map_generation": self._map_generation,
            }

    def _normalize_condition(self, condition: Any) -> dict[str, Any]:
        if not isinstance(condition, Mapping):
            raise ObservationError("invalid_condition", "condition must be a mapping")
        kind = condition.get("kind")
        if not isinstance(kind, str) or kind not in CONDITION_KINDS:
            raise ObservationError("invalid_condition", f"unknown condition kind {kind!r}", kind=kind)
        allowed = _CONDITION_FIELDS[kind]
        unknown = set(condition) - allowed - {"kind"}
        if unknown:
            raise ObservationError(
                "invalid_condition",
                f"condition kind {kind} rejects fields {sorted(unknown)}",
                fields=sorted(str(field) for field in unknown),
            )
        missing = _CONDITION_REQUIRED[kind] - set(condition)
        if missing:
            raise ObservationError(
                "invalid_condition",
                f"condition kind {kind} requires fields {sorted(missing)}",
                fields=sorted(missing),
            )
        normalized: dict[str, Any] = {"kind": kind}
        if kind == "item_exists":
            normalized.update(self._item_target_fields(condition))
            vnum = condition.get("vnum")
            if vnum is not None and (not _is_int(vnum) or vnum < 0):
                raise ObservationError("invalid_condition", "vnum must be a non-negative integer")
            count_min = condition.get("count_min")
            if count_min is not None and (not _is_int(count_min) or not 1 <= count_min <= STACK_MAX):
                raise ObservationError("invalid_condition", f"count_min must be an integer in 1..{STACK_MAX}")
            if vnum is not None:
                normalized["vnum"] = vnum
            if count_min is not None:
                normalized["count_min"] = count_min
        elif kind == "item_count_changed":
            window, cell = self._window_cell_fields(condition)
            from_count = condition.get("from_count")
            to_count = condition.get("to_count")
            for name, value in (("from_count", from_count), ("to_count", to_count)):
                if value is not None and (not _is_int(value) or not 0 <= value <= STACK_MAX):
                    raise ObservationError("invalid_condition", f"{name} must be an integer in 0..{STACK_MAX}")
            if from_count is None and to_count is None:
                raise ObservationError(
                    "invalid_condition",
                    "item_count_changed requires from_count or to_count",
                )
            normalized.update({"window": window, "cell": cell})
            if from_count is not None:
                normalized["from_count"] = from_count
            if to_count is not None:
                normalized["to_count"] = to_count
        elif kind == "item_moved":
            normalized.update(self._item_target_fields(condition))
            to_window = condition.get("to_window")
            to_cell = condition.get("to_cell")
            if to_window is not None:
                if not isinstance(to_window, str) or to_window not in ITEM_WINDOWS:
                    raise ObservationError("invalid_condition", f"unknown to_window {to_window!r}")
                normalized["to_window"] = to_window
            if to_cell is not None:
                bounds_window = to_window if to_window is not None else normalized["window"]
                low, high = WINDOW_CELL_BOUNDS[bounds_window]
                if not _is_int(to_cell) or not low <= to_cell <= high:
                    raise ObservationError("invalid_condition", f"to_cell outside {bounds_window} bounds")
                normalized["to_cell"] = to_cell
        elif kind == "equipment_slot_changed":
            slot = condition.get("slot")
            if slot is not None and (not _is_int(slot) or not 0 <= slot <= 31):
                raise ObservationError("invalid_condition", "slot must be an integer in 0..31")
            if slot is not None:
                normalized["slot"] = slot
        elif kind == "ground_item_disappeared":
            vid = condition.get("vid")
            vnum = condition.get("vnum")
            if vid is not None and (not _is_int(vid) or vid <= 0):
                raise ObservationError("invalid_condition", "vid must be a positive integer")
            if vnum is not None and (not _is_int(vnum) or vnum < 0):
                raise ObservationError("invalid_condition", "vnum must be a non-negative integer")
            if vid is None and vnum is None:
                raise ObservationError(
                    "invalid_condition",
                    "ground_item_disappeared requires vid or vnum",
                )
            if vid is not None:
                normalized["vid"] = vid
            if vnum is not None:
                normalized["vnum"] = vnum
        elif kind == "yang_changed":
            for name in ("from_gold", "to_gold"):
                value = condition.get(name)
                if value is not None and (not _is_int(value) or value < 0):
                    raise ObservationError("invalid_condition", f"{name} must be a non-negative integer")
                if value is not None:
                    normalized[name] = value
        elif kind == "actor_disappeared_or_dead":
            normalized["vid"] = condition["vid"]
        elif kind in ("affect_present", "affect_removed"):
            affect_type = condition.get("type")
            apply_on = condition.get("apply_on")
            if not _is_int(affect_type) or not 0 <= affect_type <= AFFECT_TYPE_MAX:
                raise ObservationError(
                    "invalid_condition",
                    f"affect type must be an integer in 0..{AFFECT_TYPE_MAX}",
                )
            if not _is_int(apply_on) or not 0 <= apply_on <= AFFECT_APPLY_ON_MAX:
                raise ObservationError(
                    "invalid_condition",
                    f"affect apply_on must be an integer in 0..{AFFECT_APPLY_ON_MAX}",
                )
            normalized.update({"type": affect_type, "apply_on": apply_on})
            if kind == "affect_present":
                generation = condition.get("generation")
                if generation is not None and (not _is_int(generation) or generation < 1):
                    raise ObservationError(
                        "invalid_condition",
                        "generation must be a positive integer",
                    )
                if generation is not None:
                    normalized["generation"] = generation
        elif kind == "player_point_threshold":
            point = condition.get("point")
            if not isinstance(point, str) or point not in THRESHOLD_POINTS:
                raise ObservationError("invalid_condition", f"point must be one of {THRESHOLD_POINTS}")
            metrics = [name for name in ("threshold_percent", "at_most", "at_least") if condition.get(name) is not None]
            if len(metrics) != 1:
                raise ObservationError(
                    "invalid_condition",
                    "player_point_threshold requires exactly one of threshold_percent, at_most, at_least",
                )
            metric = metrics[0]
            value = condition[metric]
            if metric == "threshold_percent":
                if point not in THRESHOLD_PERCENT_POINTS:
                    raise ObservationError(
                        "invalid_condition",
                        "threshold_percent requires a point with a client-visible maximum (hp or sp)",
                    )
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
                    raise ObservationError("invalid_condition", "threshold_percent must be a number in 0..100")
            else:
                if not _is_int(value) or value < 0:
                    raise ObservationError("invalid_condition", f"{metric} must be a non-negative integer")
            normalized["point"] = point
            normalized[metric] = value
        elif kind == "map_generation_changed":
            from_map = condition.get("from_map_generation")
            if from_map is not None and (not _is_int(from_map) or from_map < 0):
                raise ObservationError("invalid_condition", "from_map_generation must be a non-negative integer")
            if from_map is not None:
                normalized["from_map_generation"] = from_map
        else:  # no_relevant_state_changed
            quiet_ms = condition.get("quiet_ms")
            if not _is_int(quiet_ms) or not 1 <= quiet_ms <= MAX_QUIET_MS:
                raise ObservationError(
                    "invalid_condition",
                    f"quiet_ms must be an integer in 1..{MAX_QUIET_MS}",
                )
            normalized["quiet_ms"] = quiet_ms
            selected = self._normalize_domains(condition.get("domains"))
            if selected is not None:
                normalized["domains"] = sorted(selected)
        return normalized

    def _item_target_fields(self, condition: Mapping[str, Any]) -> dict[str, Any]:
        window, cell = self._window_cell_fields(condition)
        generation = condition.get("generation")
        if generation is not None and (not _is_int(generation) or generation < 1):
            raise ObservationError("invalid_condition", "generation must be a positive integer")
        signature = condition.get("signature")
        if signature is not None and (not isinstance(signature, str) or not 1 <= len(signature) <= SIGNATURE_LENGTH * 4):
            raise ObservationError("invalid_condition", "signature must be a short string")
        fields: dict[str, Any] = {"window": window, "cell": cell}
        if generation is not None:
            fields["generation"] = generation
        if signature is not None:
            fields["signature"] = signature
        return fields

    def _window_cell_fields(self, condition: Mapping[str, Any]) -> tuple[str, int]:
        window = condition.get("window")
        if not isinstance(window, str) or window not in ITEM_WINDOWS:
            raise ObservationError("invalid_condition", f"unknown window {window!r}")
        cell = condition.get("cell")
        low, high = WINDOW_CELL_BOUNDS[window]
        if not _is_int(cell) or not low <= cell <= high:
            raise ObservationError(
                "invalid_condition",
                f"cell outside {window} bounds {low}..{high}",
            )
        return window, cell

    def _evaluate_condition(
        self,
        condition: Mapping[str, Any],
        snapshot: Mapping[str, Any],
        fresh_events: list[Mapping[str, Any]],
        context: dict[str, Any],
    ) -> tuple[bool, Any]:
        kind = condition["kind"]
        if kind == "item_exists":
            record = self._find_record(snapshot, condition["window"], condition["cell"])
            if record is None:
                return False, None
            handle = record["handle"]
            if handle["generation"] != condition["generation"] or handle["signature"] != condition["signature"]:
                return False, None
            if "vnum" in condition and record["vnum"] != condition["vnum"]:
                return False, None
            if "count_min" in condition and record["count"] < condition["count_min"]:
                return False, None
            return True, record
        if kind == "item_count_changed":
            for event in fresh_events:
                if event["type"] != "inventory_count_changed":
                    continue
                data = event["data"]
                if data["window"] != condition["window"] or data["cell"] != condition["cell"]:
                    continue
                if "from_count" in condition and data["from_count"] != condition["from_count"]:
                    continue
                if "to_count" in condition and data["to_count"] != condition["to_count"]:
                    continue
                return True, data
            return False, None
        if kind == "item_moved":
            for event in fresh_events:
                if event["type"] != "inventory_item_moved":
                    continue
                data = event["data"]
                if data["from_window"] != condition["window"] or data["from_cell"] != condition["cell"]:
                    continue
                if "generation" in condition and data["from_generation"] != condition["generation"]:
                    continue
                if "signature" in condition and data["signature"] != condition["signature"]:
                    continue
                if "to_window" in condition and data["to_window"] != condition["to_window"]:
                    continue
                if "to_cell" in condition and data["to_cell"] != condition["to_cell"]:
                    continue
                return True, data
            return False, None
        if kind == "equipment_slot_changed":
            for event in fresh_events:
                if event["type"] not in ("item_equipped", "item_unequipped"):
                    continue
                if "slot" in condition and event["data"]["slot"] != condition["slot"]:
                    continue
                return True, event["data"]
            return False, None
        if kind == "ground_item_disappeared":
            for event in fresh_events:
                if event["type"] != "ground_item_disappeared":
                    continue
                data = event["data"]
                if "vid" in condition and data["vid"] != condition["vid"]:
                    continue
                if "vnum" in condition and data["vnum"] != condition["vnum"]:
                    continue
                return True, data
            return False, None
        if kind == "yang_changed":
            for event in fresh_events:
                data = event["data"]
                if event["type"] != "yang_changed":
                    continue
                if "from_gold" in condition and data["from_gold"] != condition["from_gold"]:
                    continue
                if "to_gold" in condition and data["to_gold"] != condition["to_gold"]:
                    continue
                return True, data
            return False, None
        if kind == "actor_disappeared_or_dead":
            vid = condition["vid"]
            for event in fresh_events:
                if event["type"] == "entity_disappeared" and event["data"]["vid"] == vid:
                    return True, {"vid": vid, "gone": True}
                if event["type"] == "entity_changed" and event["data"]["vid"] == vid:
                    death = event["data"]["changes"].get("dead")
                    if death and death["from"] is False and death["to"] is True:
                        return True, {"vid": vid, "dead": True}
            entity = next((item for item in snapshot["entities"] if item["vid"] == vid), None)
            if entity is None:
                return True, {"vid": vid, "gone": True}
            if entity["dead"]:
                return True, {"vid": vid, "dead": True}
            return False, None
        if kind in ("affect_present", "affect_removed"):
            key = (condition["type"], condition["apply_on"])
            record = next(
                (item for item in snapshot["affects"] if (item["type"], item["apply_on"]) == key),
                None,
            )
            if kind == "affect_present":
                if record is None:
                    return False, None
                if "generation" in condition and record["handle"]["generation"] != condition["generation"]:
                    return False, None
                return True, record
            for event in fresh_events:
                if event["type"] != "affect_removed":
                    continue
                data = event["data"]
                if (data["type"], data["apply_on"]) == key:
                    return True, {"type": data["type"], "apply_on": data["apply_on"]}
            return False, None
        if kind == "player_point_threshold":
            player = snapshot["player"]
            point = condition["point"]
            value = player.get(point)
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                return False, None
            if "at_most" in condition:
                met = value <= condition["at_most"]
            elif "at_least" in condition:
                met = value >= condition["at_least"]
            else:
                maximum = player.get(THRESHOLD_PERCENT_POINTS[point])
                if not _is_int(maximum) or maximum <= 0:
                    return False, None
                met = value * 100 <= maximum * condition["threshold_percent"]
            return (met, {"point": point, "value": value} if met else None)
        if kind == "map_generation_changed":
            baseline = condition.get("from_map_generation", context.get("baseline_map"))
            if baseline is None:
                return False, None
            met = snapshot["map_generation"] != baseline
            return (
                met,
                {"from_map_generation": baseline, "map_generation": snapshot["map_generation"]} if met else None,
            )
        # no_relevant_state_changed
        domains = condition.get("domains")
        relevant = [
            event for event in fresh_events if domains is None or event["domain"] in domains
        ]
        if relevant:
            context["quiet_since"] = time.monotonic()
        quiet_since = context.get("quiet_since")
        if quiet_since is None:
            return False, None
        met = (time.monotonic() - quiet_since) >= condition["quiet_ms"] / 1000.0
        return (met, {"quiet_ms": condition["quiet_ms"]} if met else None)

    @staticmethod
    def _find_record(
        snapshot: Mapping[str, Any], window: str, cell: int
    ) -> Mapping[str, Any] | None:
        pool = snapshot["equipment"] if window == EQUIPMENT_WINDOW else snapshot["inventory"]
        for record in pool:
            handle = record["handle"]
            if handle["window"] == window and handle["cell"] == cell:
                return record
        return None

    # ------------------------------------------------------------------
    # Reusable action-evidence construction
    # ------------------------------------------------------------------

    def action_evidence(
        self,
        *,
        intent: Mapping[str, Any],
        action_id: str | None = None,
        before_revision: int | None = None,
        after_revision: int | None = None,
        deltas: Any = (),
        condition: Mapping[str, Any] | None = None,
        terminal_reason: str,
        elapsed_ms: int,
        transitions: Any = (),
        packet_summaries: Any = (),
    ) -> dict[str, Any]:
        """Build bounded, redaction-enforcing action evidence."""
        if not isinstance(intent, Mapping):
            raise ObservationError("invalid_argument", "intent must be a mapping")
        _reject_forbidden(intent)
        if action_id is None:
            action_id = uuid.uuid4().hex
        if not isinstance(action_id, str) or not 1 <= len(action_id) <= MAX_ID_LENGTH:
            raise ObservationError("invalid_argument", "action_id must be a short non-empty string")
        if not isinstance(terminal_reason, str) or not 1 <= len(terminal_reason) <= MAX_ID_LENGTH:
            raise ObservationError("invalid_argument", "terminal_reason must be a short non-empty string")
        if not _is_int(elapsed_ms) or elapsed_ms < 0:
            raise ObservationError("invalid_argument", "elapsed_ms must be a non-negative integer")
        for name, value in (("before_revision", before_revision), ("after_revision", after_revision)):
            if value is not None and (not _is_int(value) or value < 0):
                raise ObservationError("invalid_argument", f"{name} must be a non-negative integer")
        bounded_deltas, deltas_truncated = self._bounded_sequence(deltas, MAX_EVIDENCE_DELTAS, "deltas")
        bounded_transitions, transitions_truncated = self._bounded_sequence(
            transitions, MAX_EVIDENCE_TRANSITIONS, "transitions"
        )
        bounded_summaries, summaries_truncated = self._bounded_sequence(
            packet_summaries, MAX_PACKET_SUMMARIES, "packet_summaries"
        )
        if condition is not None:
            if not isinstance(condition, Mapping):
                raise ObservationError("invalid_argument", "condition must be a mapping")
            _reject_forbidden(condition)
            condition = dict(condition)
        with self._lock:
            return {
                "schema_version": SCHEMA_VERSION,
                "action_id": action_id,
                "client_instance_id": self._client_instance_id,
                "session_generation": self._session_generation,
                "map_generation": self._map_generation,
                "intent": dict(intent),
                "before_revision": before_revision,
                "after_revision": after_revision,
                "condition": condition,
                "terminal_reason": terminal_reason,
                "ok": terminal_reason == ACTION_COMPLETED,
                "elapsed_ms": elapsed_ms,
                "deltas": bounded_deltas,
                "deltas_truncated": deltas_truncated,
                "transitions": bounded_transitions,
                "transitions_truncated": transitions_truncated,
                "packet_summaries": bounded_summaries,
                "packet_summaries_truncated": summaries_truncated,
            }

    @staticmethod
    def _bounded_sequence(values: Any, bound: int, name: str) -> tuple[list[Any], bool]:
        if isinstance(values, (str, bytes)) or not hasattr(values, "__iter__"):
            raise ObservationError("invalid_argument", f"{name} must be an iterable")
        items = list(values)
        for item in items:
            if not isinstance(item, Mapping):
                raise ObservationError("invalid_argument", f"{name} entries must be mappings")
            _reject_forbidden(item)
        truncated = len(items) > bound
        return copy.deepcopy(items[:bound]), truncated


__all__ = [
    "AFFECTS_DOMAIN",
    "AFFECT_FIELDS",
    "AFFECT_TYPE_MAX",
    "AMBIGUOUS_ITEM_IDENTITY",
    "CONDITION_KINDS",
    "DEFAULT_CHANGE_LIMIT",
    "DEFAULT_HISTORY_LIMIT",
    "DEFAULT_POLL_INTERVAL_MS",
    "DOMAIN_PROVENANCE",
    "EQUIPMENT_DOMAIN",
    "EQUIPMENT_WIRE_CELL_BASE",
    "EQUIPMENT_WINDOW",
    "EVENT_TYPES",
    "FORBIDDEN_KEYS",
    "GROUND_ITEMS_DOMAIN",
    "INVENTORY_DOMAIN",
    "ITEM_FAILURE_REASONS",
    "ITEM_WINDOWS",
    "MAP_DOMAIN",
    "MAX_AFFECT_RECORDS",
    "MAX_CHANGE_LIMIT",
    "MAX_HISTORY_LIMIT",
    "MAX_WAIT_DELTAS",
    "ObservationError",
    "Observatory",
    "PLAYER_DOMAIN",
    "STACK_MAX",
    "WINDOW_CELL_BOUNDS",
]
