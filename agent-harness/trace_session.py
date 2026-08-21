#!/usr/bin/env python3
"""Run-scoped trace session management for Development Lab scenarios.

Implements the frozen trace-session contract in
``agent-harness/DEVELOPMENT-TOOLKIT.md`` (section "Trace sessions and
evidence"): a scenario acquires an exclusive host-side lane lease before
player actions, allocates a bounded server lane through safe
stop-rotate-reset-start writer callbacks, allocates a separate fresh
client lane that rejects pre-existing content, verifies readiness before
gameplay with automatic first-readiness repair, and records
run/client/action/revision correlation plus start/end offsets, event
counts, and SHA-256 digests in a metadata-only manifest. Raw trace JSONL
stays private: summaries never copy event payloads.

Every failure is a stable :class:`TraceSessionError` with a
machine-readable ``code`` drawn from ``ERROR_CODES``. The UTC clock and
all file operations are injectable, so tests run deterministically
against an in-memory filesystem.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import secrets
import threading
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

SCHEMA_VERSION = 1
MANIFEST_ARTIFACT = "trace_manifest"
HEADER_KIND = "trace_lane_header"
HEADER_READ_LIMIT = 64 * 1024

RUN_ID_PREFIX = "tr"
LANE_ID_PREFIX = "lane"
RUN_ID_RE = re.compile(r"^tr-\d{8}T\d{6}Z-[0-9a-f]{12}$")
LANE_ID_RE = re.compile(r"^lane-[0-9a-f]{16}$")

KIND_SERVER = "server"
KIND_CLIENT = "client"
LANE_KINDS = (KIND_SERVER, KIND_CLIENT)

PHASE_ADMINISTRATIVE_SETUP = "administrative_setup"
PHASE_PLAYER_ACTIONS = "player_actions"

DEFAULT_MAX_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_EVENTS = 500_000
DEFAULT_ACTION_HISTORY = 256

ERROR_CODES = (
    "lane_leased",
    "lane_not_fresh",
    "stale_prefix",
    "lane_truncated",
    "lane_reset",
    "budget_exhausted",
    "repair_sealed",
    "writer_failed",
    "lane_unknown",
    "lane_closed",
    "invalid_configuration",
)


class TraceSessionError(RuntimeError):
    """Stable trace-session failure with a machine-readable ``code``."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"unknown trace session error code: {code}")
        super().__init__(message)
        self.code = code
        self.details = dict(details or {})


@dataclass(frozen=True)
class TraceBudget:
    """Finite per-lane budget enforced on every append and readiness check."""

    max_bytes: int = DEFAULT_MAX_BYTES
    max_events: int = DEFAULT_MAX_EVENTS

    def __post_init__(self) -> None:
        for name in ("max_bytes", "max_events"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise TraceSessionError(
                    "invalid_configuration",
                    f"{name} must be a positive integer, got {value!r}",
                    details={"field": name, "value": value},
                )

    def as_dict(self) -> dict[str, int]:
        return {"max_bytes": self.max_bytes, "max_events": self.max_events}


def generate_run_id(utc_now: Callable[[], dt.datetime] | None = None) -> str:
    """Return a run id combining UTC time with cryptographic randomness."""
    now = utc_now if utc_now is not None else dt.datetime.now(dt.timezone.utc)
    stamp = now().strftime("%Y%m%dT%H%M%SZ")
    return f"{RUN_ID_PREFIX}-{stamp}-{secrets.token_hex(6)}"


def generate_lane_id() -> str:
    """Return a cryptographically unique lane id."""
    return f"{LANE_ID_PREFIX}-{secrets.token_hex(8)}"


def hash_correlation(value: str) -> str:
    """Hash a character/login correlation value; raw values never enter manifests."""
    if not isinstance(value, str) or not value:
        raise TraceSessionError(
            "invalid_configuration",
            "correlation value must be a non-empty string",
        )
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


class TraceFilesystem:
    """File operations a trace lane needs; subclass for deterministic tests."""

    def exists(self, path: str | Path) -> bool:
        raise NotImplementedError

    def size(self, path: str | Path) -> int:
        """Current file size in bytes; only called when ``exists`` is true."""
        raise NotImplementedError

    def read(self, path: str | Path, limit: int | None = None) -> bytes:
        raise NotImplementedError

    def write(self, path: str | Path, data: bytes, *, append: bool = False) -> None:
        raise NotImplementedError

    def delete(self, path: str | Path) -> None:
        raise NotImplementedError


class LocalTraceFilesystem(TraceFilesystem):
    """Real-disk implementation used by live Lab scenarios."""

    def exists(self, path: str | Path) -> bool:
        return Path(path).exists()

    def size(self, path: str | Path) -> int:
        return Path(path).stat().st_size

    def read(self, path: str | Path, limit: int | None = None) -> bytes:
        data = Path(path).read_bytes()
        return data if limit is None else data[:limit]

    def write(self, path: str | Path, data: bytes, *, append: bool = False) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("ab" if append else "wb") as handle:
            handle.write(data)

    def delete(self, path: str | Path) -> None:
        Path(path).unlink(missing_ok=True)


class MemoryTraceFilesystem(TraceFilesystem):
    """In-memory filesystem for deterministic tests; no disk access."""

    def __init__(self) -> None:
        self.files: dict[str, bytearray] = {}

    def exists(self, path: str | Path) -> bool:
        return os.fspath(path) in self.files

    def size(self, path: str | Path) -> int:
        return len(self.files[os.fspath(path)])

    def read(self, path: str | Path, limit: int | None = None) -> bytes:
        data = bytes(self.files[os.fspath(path)])
        return data if limit is None else data[:limit]

    def write(self, path: str | Path, data: bytes, *, append: bool = False) -> None:
        key = os.fspath(path)
        if append:
            self.files.setdefault(key, bytearray()).extend(data)
        else:
            self.files[key] = bytearray(data)

    def delete(self, path: str | Path) -> None:
        self.files.pop(os.fspath(path), None)


class TraceRuntime:
    """Injectable clock and filesystem; defaults to real time and disk."""

    def __init__(
        self,
        *,
        utc_now: Callable[[], dt.datetime] | None = None,
        filesystem: TraceFilesystem | None = None,
    ) -> None:
        self.utc_now = utc_now or (lambda: dt.datetime.now(dt.timezone.utc))
        self.filesystem: TraceFilesystem = filesystem or LocalTraceFilesystem()

    def now_iso(self) -> str:
        return self.utc_now().isoformat(timespec="milliseconds").replace("+00:00", "Z")


class LaneLeaseRegistry:
    """Exclusive host-side leases keyed by lane path.

    One lease holder per trace file at a time; a second acquirer receives
    the stable ``lane_leased`` failure instead of sharing the lane.
    """

    def __init__(self) -> None:
        self._held: dict[str, str] = {}
        self._lock = threading.Lock()

    def acquire(self, path: str | Path, owner: str) -> None:
        key = os.fspath(path)
        with self._lock:
            holder = self._held.get(key)
            if holder is not None and holder != owner:
                raise TraceSessionError(
                    "lane_leased",
                    f"lane path is exclusively leased by another owner: {key}",
                    details={"path": key, "holder": holder},
                )
            self._held[key] = owner

    def release(self, path: str | Path, owner: str) -> None:
        key = os.fspath(path)
        with self._lock:
            if self._held.get(key) == owner:
                del self._held[key]

    def holder(self, path: str | Path) -> str | None:
        with self._lock:
            return self._held.get(os.fspath(path))


LANE_LEASES = LaneLeaseRegistry()


@dataclass
class TraceLane:
    """One bounded trace file owned by a run under an exclusive lease."""

    kind: str
    lane_id: str
    path: Path
    budget: TraceBudget
    header: dict[str, Any]
    start_offset: int
    stop_writer: Callable[[], None] | None = None
    start_writer: Callable[[], None] | None = None
    resets: int = 0
    truncations: int = 0
    exhausted: bool = False
    closed: bool = False
    failures: list[dict[str, Any]] = field(default_factory=list)


class TraceSession:
    """Run-scoped manager for bounded client and server trace lanes.

    Lifecycle: allocate lanes during ``administrative_setup``, call
    :meth:`begin_player_actions` (which runs the readiness gate and seals
    repair), record events/actions during play, then :meth:`finalize` for
    the metadata-only manifest and :meth:`release` for the leases.
    """

    def __init__(
        self,
        *,
        client_instance_id: str,
        character: str,
        runs_dir: str | Path | None = None,
        runtime: TraceRuntime | None = None,
        leases: LaneLeaseRegistry | None = None,
        action_history: int = DEFAULT_ACTION_HISTORY,
    ) -> None:
        if not isinstance(client_instance_id, str) or not client_instance_id:
            raise TraceSessionError(
                "invalid_configuration",
                "client_instance_id must be a non-empty string",
            )
        if isinstance(action_history, bool) or not isinstance(action_history, int) or action_history <= 0:
            raise TraceSessionError(
                "invalid_configuration",
                "action_history must be a positive integer",
            )
        self._runtime = runtime or TraceRuntime()
        self._fs = self._runtime.filesystem
        self.run_id = generate_run_id(self._runtime.utc_now)
        self.client_instance_id = client_instance_id
        self.character_correlation = hash_correlation(character)
        self.created_at_utc = self._runtime.now_iso()
        if runs_dir is None:
            runs_dir = Path(__file__).resolve().parent / "runs"
        self.runs_dir = Path(runs_dir)
        self.lane_dir = self.runs_dir / self.run_id / "traces"
        self._leases = leases or LANE_LEASES
        self._lanes: dict[str, TraceLane] = {}
        self._actions: deque[dict[str, Any]] = deque(maxlen=action_history)
        self._phase = PHASE_ADMINISTRATIVE_SETUP
        self._ready = False

    # -- introspection ----------------------------------------------------

    @property
    def phase(self) -> str:
        return self._phase

    @property
    def ready(self) -> bool:
        return self._ready

    # -- allocation -------------------------------------------------------

    def allocate_server_lane(
        self,
        *,
        stop_writer: Callable[[], None] | None = None,
        start_writer: Callable[[], None] | None = None,
        path: str | Path | None = None,
        budget: TraceBudget | None = None,
    ) -> dict[str, Any]:
        """Rotate the disposable server lane while its writer is stopped.

        Safe order: stop the writer, delete any stale file, write a fresh
        identity header, verify emptiness and fresh budget, then start the
        writer. A failing callback or verification releases the lease and
        re-raises a stable error without registering the lane.
        """
        lane = self._allocate(
            KIND_SERVER,
            path=path,
            budget=budget,
            stop_writer=stop_writer,
            start_writer=start_writer,
        )
        try:
            self._rotate_server_lane(lane)
        except Exception:
            self._forget_lane(lane)
            raise
        return self._allocation_record(lane)

    def allocate_client_lane(
        self,
        *,
        path: str | Path | None = None,
        budget: TraceBudget | None = None,
    ) -> dict[str, Any]:
        """Create a fresh client lane; reject pre-existing (stale) content."""
        lane = self._allocate(KIND_CLIENT, path=path, budget=budget)
        try:
            if self._fs.exists(lane.path) and self._fs.size(lane.path) > 0:
                raise TraceSessionError(
                    "lane_not_fresh",
                    f"client lane path already holds content: {lane.path}",
                    details={"lane": lane.lane_id, "path": str(lane.path)},
                )
            self._write_header(lane)
        except Exception:
            self._forget_lane(lane)
            raise
        return self._allocation_record(lane)

    # -- readiness --------------------------------------------------------

    def readiness(self) -> dict[str, Any]:
        """Inspect every lane without repairing or raising; metadata only."""
        failures: list[dict[str, Any]] = []
        lanes_report = []
        for lane in self._ordered_lanes():
            report = self._inspect_lane(lane)
            lanes_report.append(report)
            if not report["ok"]:
                failure = {
                    "lane": lane.lane_id,
                    "code": report["code"],
                    "detail": report["detail"],
                }
                if report.get("resource") is not None:
                    failure["resource"] = report["resource"]
                failures.append(failure)
        return {
            "schema_version": SCHEMA_VERSION,
            "run_id": self.run_id,
            "phase": self._phase,
            "ok": not failures,
            "checked_at_utc": self._runtime.now_iso(),
            "lanes": lanes_report,
            "failures": failures,
        }

    def ensure_ready(self) -> dict[str, Any]:
        """Gate readiness before gameplay.

        Before the player phase begins, any failed lane is repaired once
        automatically (server lanes are re-rotated through the writer
        callbacks, client lanes are recreated fresh) and the result is
        re-verified. Once the player phase has begun, repair is sealed:
        a broken lane raises ``repair_sealed`` instead.
        """
        report = self.readiness()
        if report["ok"]:
            self._ready = True
            return report
        if self._phase != PHASE_ADMINISTRATIVE_SETUP:
            raise TraceSessionError(
                "repair_sealed",
                "trace lane broke after the player phase began; repair is sealed",
                details={"failures": report["failures"]},
            )
        for failure in report["failures"]:
            self._repair_lane(self._lanes[failure["lane"]])
        repaired = self.readiness()
        if not repaired["ok"]:
            raise TraceSessionError(
                repaired["failures"][0]["code"],
                "trace lane still not ready after automatic repair",
                details={"failures": repaired["failures"]},
            )
        self._ready = True
        return repaired

    def begin_player_actions(self) -> dict[str, Any]:
        """Run the readiness gate, then seal setup for the player phase."""
        if self._phase == PHASE_PLAYER_ACTIONS:
            raise TraceSessionError(
                "invalid_configuration",
                "the player phase has already begun",
                details={"run_id": self.run_id},
            )
        if not self._lanes:
            raise TraceSessionError(
                "invalid_configuration",
                "no trace lanes were allocated before gameplay",
                details={"run_id": self.run_id},
            )
        ready = self.ensure_ready()
        self._phase = PHASE_PLAYER_ACTIONS
        return ready

    # -- recording --------------------------------------------------------

    def record_event(self, lane_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Append one JSONL event to a lane, enforcing the finite budget."""
        lane = self._require_lane(lane_id)
        if lane.closed:
            raise TraceSessionError(
                "lane_closed",
                f"lane {lane_id} is closed to new events",
                details={"lane": lane_id},
            )
        if not isinstance(payload, dict):
            raise TraceSessionError(
                "invalid_configuration",
                "event payload must be a JSON object",
                details={"lane": lane_id},
            )
        try:
            line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise TraceSessionError(
                "invalid_configuration",
                f"event payload is not JSON serializable: {exc}",
                details={"lane": lane_id},
            ) from exc
        if not self._fs.exists(lane.path):
            raise TraceSessionError(
                "lane_reset",
                f"lane file disappeared before append: {lane.path}",
                details={"lane": lane_id},
            )
        size = self._fs.size(lane.path)
        if size + len(line) > lane.budget.max_bytes:
            lane.exhausted = True
            raise TraceSessionError(
                "budget_exhausted",
                f"byte budget exhausted for lane {lane_id}",
                details={"lane": lane_id, "resource": "bytes"},
            )
        events = self._count_events(lane, size)
        if events + 1 > lane.budget.max_events:
            lane.exhausted = True
            raise TraceSessionError(
                "budget_exhausted",
                f"event budget exhausted for lane {lane_id}",
                details={"lane": lane_id, "resource": "events"},
            )
        self._fs.write(lane.path, line, append=True)
        return {"lane": lane_id, "events": events + 1, "end_offset": size + len(line)}

    def record_action(
        self,
        action_id: str,
        *,
        kind: str = "semantic_action",
        revision_before: int | None = None,
        revision_after: int | None = None,
    ) -> dict[str, Any]:
        """Record bounded run/action/revision correlation metadata."""
        if not isinstance(action_id, str) or not action_id:
            raise TraceSessionError(
                "invalid_configuration",
                "action_id must be a non-empty string",
            )
        entry = {
            "action_id": action_id,
            "kind": kind,
            "revision_before": revision_before,
            "revision_after": revision_after,
            "recorded_at_utc": self._runtime.now_iso(),
        }
        self._actions.append(entry)
        return dict(entry)

    # -- summaries --------------------------------------------------------

    def finalize(self) -> dict[str, Any]:
        """Return the metadata-only trace manifest.

        Per lane: start/end offsets, event counts, SHA-256 digest of the
        lane bytes, configured limits, reset/truncation counters, and any
        detected failures. Never copies raw trace payloads.
        """
        lanes_summary: dict[str, Any] = {}
        healthy = True
        for lane in self._ordered_lanes():
            entry: dict[str, Any] = {
                "kind": lane.kind,
                "path": str(lane.path),
                "start_offset": lane.start_offset,
                "end_offset": None,
                "events": None,
                "sha256": None,
                "budget": lane.budget.as_dict(),
                "resets": lane.resets,
                "truncations": lane.truncations,
                "exhausted": lane.exhausted,
                "closed": lane.closed,
                "failures": [],
            }
            if not self._fs.exists(lane.path):
                entry["failures"].append({"code": "lane_reset", "detail": "lane file is missing"})
            else:
                size = self._fs.size(lane.path)
                entry["end_offset"] = size
                entry["sha256"] = hashlib.sha256(self._fs.read(lane.path)).hexdigest()
                entry["events"] = self._count_events(lane, size)
                failure = self._content_failure(lane, size)
                if failure is not None:
                    entry["failures"].append(failure)
            if entry["failures"]:
                healthy = False
                lane.failures = list(entry["failures"])
            lanes_summary[lane.lane_id] = entry
        return {
            "schema_version": SCHEMA_VERSION,
            "artifact": MANIFEST_ARTIFACT,
            "run_id": self.run_id,
            "client_instance_id": self.client_instance_id,
            "character_correlation": self.character_correlation,
            "created_at_utc": self.created_at_utc,
            "phase": self._phase,
            "ready": self._ready,
            "healthy": healthy,
            "limits": {lane_id: entry["budget"] for lane_id, entry in lanes_summary.items()},
            "lanes": lanes_summary,
            "actions": [dict(entry) for entry in self._actions],
        }

    def release(self) -> None:
        """Close all lanes and release their exclusive leases (idempotent)."""
        for lane in self._lanes.values():
            lane.closed = True
            self._release_lease(lane)

    def __enter__(self) -> TraceSession:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()

    # -- internals --------------------------------------------------------

    def _allocate(
        self,
        kind: str,
        *,
        path: str | Path | None,
        budget: TraceBudget | None,
        stop_writer: Callable[[], None] | None = None,
        start_writer: Callable[[], None] | None = None,
    ) -> TraceLane:
        if kind not in LANE_KINDS:
            raise TraceSessionError(
                "invalid_configuration",
                f"unknown lane kind: {kind}",
                details={"kind": kind},
            )
        if kind == KIND_SERVER and (not callable(stop_writer) or not callable(start_writer)):
            raise TraceSessionError(
                "invalid_configuration",
                "server lanes require stop_writer and start_writer callbacks",
            )
        if budget is None:
            budget = TraceBudget()
        elif not isinstance(budget, TraceBudget):
            raise TraceSessionError(
                "invalid_configuration",
                "budget must be a TraceBudget",
            )
        resolved = Path(path) if path is not None else self.lane_dir / f"{kind}-{generate_lane_id()}.jsonl"
        lane = TraceLane(
            kind=kind,
            lane_id=generate_lane_id(),
            path=resolved,
            budget=budget,
            header={},
            start_offset=0,
            stop_writer=stop_writer,
            start_writer=start_writer,
        )
        lane.header = {
            "schema_version": SCHEMA_VERSION,
            "kind": HEADER_KIND,
            "run_id": self.run_id,
            "lane_id": lane.lane_id,
            "client_instance_id": self.client_instance_id,
            "character_correlation": self.character_correlation,
            "created_at_utc": self._runtime.now_iso(),
        }
        self._acquire_lease(lane)
        self._lanes[lane.lane_id] = lane
        return lane

    def _rotate_server_lane(self, lane: TraceLane) -> None:
        self._call_writer(lane, "stop_writer", lane.stop_writer)
        self._fs.delete(lane.path)
        self._write_header(lane)
        lane.resets += 1
        failure = self._verify_fresh(lane)
        if failure is not None:
            raise TraceSessionError(
                failure["code"],
                f"server lane did not verify fresh after reset: {failure['detail']}",
                details={"lane": lane.lane_id},
            )
        lane.exhausted = False
        lane.failures = []
        self._call_writer(lane, "start_writer", lane.start_writer)

    def _repair_lane(self, lane: TraceLane) -> None:
        if lane.kind == KIND_SERVER:
            self._rotate_server_lane(lane)
        else:
            self._fs.delete(lane.path)
            self._write_header(lane)
            lane.resets += 1
            lane.exhausted = False
            lane.failures = []

    def _write_header(self, lane: TraceLane) -> None:
        blob = (json.dumps(lane.header, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
        if len(blob) > lane.budget.max_bytes:
            raise TraceSessionError(
                "invalid_configuration",
                f"lane header of {len(blob)} bytes exceeds the configured byte budget",
                details={"lane": lane.lane_id, "header_bytes": len(blob)},
            )
        self._fs.write(lane.path, blob, append=False)
        lane.start_offset = len(blob)

    def _call_writer(self, lane: TraceLane, stage: str, callback: Callable[[], None] | None) -> None:
        try:
            callback()
        except Exception as exc:
            raise TraceSessionError(
                "writer_failed",
                f"{stage} callback failed for lane {lane.lane_id}: {exc}",
                details={"lane": lane.lane_id, "stage": stage},
            ) from exc

    def _inspect_lane(self, lane: TraceLane) -> dict[str, Any]:
        report: dict[str, Any] = {
            "lane": lane.lane_id,
            "kind": lane.kind,
            "ok": False,
            "code": None,
            "detail": None,
            "size": None,
            "events": None,
        }
        if not self._fs.exists(lane.path):
            report["code"] = "lane_reset"
            report["detail"] = "lane file is missing"
            return report
        size = self._fs.size(lane.path)
        report["size"] = size
        if size < lane.start_offset:
            header = self._parse_header(lane)
            if header is not None and (
                header.get("run_id") != self.run_id or header.get("lane_id") != lane.lane_id
            ):
                report["code"] = "stale_prefix"
                report["detail"] = "lane identity prefix belongs to another run"
            else:
                report["code"] = "lane_truncated"
                report["detail"] = f"lane shrank below its start offset {lane.start_offset}"
            return report
        header = self._parse_header(lane)
        if header is None or header.get("run_id") != self.run_id or header.get("lane_id") != lane.lane_id:
            report["code"] = "stale_prefix"
            report["detail"] = "lane identity prefix is missing or belongs to another run"
            return report
        if lane.exhausted:
            report["code"] = "budget_exhausted"
            report["detail"] = "lane was marked exhausted by a rejected append"
            return report
        if size > lane.budget.max_bytes:
            report["code"] = "budget_exhausted"
            report["detail"] = "configured byte budget exceeded"
            report["resource"] = "bytes"
            return report
        events = self._count_events(lane, size)
        report["events"] = events
        if events >= lane.budget.max_events:
            report["code"] = "budget_exhausted"
            report["detail"] = "event budget has no remaining headroom"
            report["resource"] = "events"
            return report
        report["ok"] = True
        return report

    def _content_failure(self, lane: TraceLane, size: int) -> dict[str, str] | None:
        """Detection shared by finalize; pure read, no lane mutation."""
        if size < lane.start_offset:
            header = self._parse_header(lane)
            if header is not None and (
                header.get("run_id") != self.run_id or header.get("lane_id") != lane.lane_id
            ):
                return {"code": "stale_prefix", "detail": "lane identity prefix is foreign"}
            return {"code": "lane_truncated", "detail": "lane ended before its start offset"}
        header = self._parse_header(lane)
        if header is None or header.get("run_id") != self.run_id or header.get("lane_id") != lane.lane_id:
            return {"code": "stale_prefix", "detail": "lane identity prefix is missing or foreign"}
        if lane.exhausted:
            return {"code": "budget_exhausted", "detail": "lane was marked exhausted by a rejected append"}
        if size > lane.budget.max_bytes:
            return {"code": "budget_exhausted", "detail": "configured byte budget exceeded"}
        if self._count_events(lane, size) >= lane.budget.max_events:
            return {"code": "budget_exhausted", "detail": "event budget has no remaining headroom"}
        return None

    def _verify_fresh(self, lane: TraceLane) -> dict[str, str] | None:
        if not self._fs.exists(lane.path):
            return {"code": "lane_reset", "detail": "lane file missing after reset"}
        if self._fs.size(lane.path) != lane.start_offset:
            return {"code": "lane_truncated", "detail": "lane size does not match the fresh header"}
        header = self._parse_header(lane)
        if header is None or header.get("run_id") != self.run_id or header.get("lane_id") != lane.lane_id:
            return {"code": "stale_prefix", "detail": "fresh lane header did not verify"}
        return None

    def _parse_header(self, lane: TraceLane) -> dict[str, Any] | None:
        blob = self._fs.read(lane.path, limit=HEADER_READ_LIMIT)
        first, separator, _rest = blob.partition(b"\n")
        if not separator:
            return None
        try:
            header = json.loads(first.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        return header if isinstance(header, dict) else None

    def _count_events(self, lane: TraceLane, size: int | None = None) -> int:
        """Count complete JSONL events after the header line."""
        if size is None:
            if not self._fs.exists(lane.path):
                return 0
            size = self._fs.size(lane.path)
        if size <= lane.start_offset:
            return 0
        if size > lane.budget.max_bytes:
            return lane.budget.max_events + 1
        data = self._fs.read(lane.path)
        return max(0, data.count(b"\n") - 1)

    def _ordered_lanes(self) -> list[TraceLane]:
        return sorted(self._lanes.values(), key=lambda lane: (lane.kind, lane.lane_id))

    def _require_lane(self, lane_id: str) -> TraceLane:
        lane = self._lanes.get(lane_id)
        if lane is None:
            raise TraceSessionError(
                "lane_unknown",
                f"unknown trace lane: {lane_id}",
                details={"lane": lane_id},
            )
        return lane

    def _allocation_record(self, lane: TraceLane) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "run_id": self.run_id,
            "kind": lane.kind,
            "lane_id": lane.lane_id,
            "path": str(lane.path),
            "start_offset": lane.start_offset,
            "budget": lane.budget.as_dict(),
            "resets": lane.resets,
        }

    def _forget_lane(self, lane: TraceLane) -> None:
        self._lanes.pop(lane.lane_id, None)
        self._release_lease(lane)

    def _acquire_lease(self, lane: TraceLane) -> None:
        self._leases.acquire(lane.path, self._lease_owner(lane))

    def _release_lease(self, lane: TraceLane) -> None:
        self._leases.release(lane.path, self._lease_owner(lane))

    def _lease_owner(self, lane: TraceLane) -> str:
        return f"{self.run_id}:{lane.lane_id}"
