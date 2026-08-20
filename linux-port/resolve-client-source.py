#!/usr/bin/env python3
"""Resolve and verify an optional exact client-source reference archive.

The client source is never part of a normal server build.  This helper gives a
research checkout a safe, explicit import path when an operator already owns an
archive or an extracted source tree.  It records the archive digest and a
content-addressed source-tree digest; no source URL is fetched here.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import sys
import tarfile
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Iterable, Iterator

SCHEMA_VERSION = 2
MAX_FILES = 100_000
MAX_FILE_BYTES = 512 * 1024 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
REQUIRED_SUFFIXES = {
    "packet_header": "source/UserInterface/Packet.h",
    "network_stream_header": "source/UserInterface/PythonNetworkStream.h",
    "network_stream": "source/UserInterface/PythonNetworkStream.cpp",
    "network_stream_handshake": "source/UserInterface/PythonNetworkStreamPhaseHandShake.cpp",
    "network_stream_game": "source/UserInterface/PythonNetworkStreamPhaseGame.cpp",
    "player": "source/UserInterface/PythonPlayer.cpp",
    "player_events": "source/UserInterface/PythonPlayerEventHandler.cpp",
    "player_input": "source/UserInterface/PythonPlayerInput.cpp",
    "player_input_keyboard": "source/UserInterface/PythonPlayerInputKeyboard.cpp",
}
REQUIRED_DIRECTORY_SUFFIXES = {
    "gamelib": "source/GameLib",
    "eterbase": "source/EterBase",
}
REQUIRED_PROJECT_SUFFIXES = ("client.sln",)
REQUIRED_CLIENT_PROJECT_SUFFIX = "vs_files/UserInterface/UserInterface.vcxproj"

SOURCE_STATUS_ABSENT = "absent"
SOURCE_STATUS_CANDIDATE = "candidate"
SOURCE_STATUS_VERIFIED = "verified"
SOURCE_STATUS_INCOMPATIBLE = "incompatible"
PROVENANCE_STATES = (
    "unknown",
    "public_mirror",
    "user_attested_official_authenticated_download",
    "publisher_verified",
)


def status_dimensions(
    *,
    artifact: str,
    integrity: str,
    provenance: str,
    source: str,
    compatibility: str = "untested",
) -> dict[str, str]:
    """Keep acquisition, source validation, and compatibility states separate."""
    return {
        "artifact": artifact,
        "integrity": integrity,
        "provenance": provenance,
        "source": source,
        "compatibility": compatibility,
    }


def reference_dimensions(
    *,
    integrity: str,
    provenance: str,
    source_validation: str,
    protocol_compatibility: str = "untested",
) -> dict[str, str]:
    """Expose the independent evidence dimensions used by conformance reports."""
    return {
        "integrity": integrity,
        "provenance": provenance,
        "source_validation": source_validation,
        "protocol_compatibility": protocol_compatibility,
    }




class ResolverError(RuntimeError):
    pass


def default_cache() -> Path:
    configured = os.environ.get("M2_CLIENT_SOURCE_CACHE")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".cache" / "metin2" / "client-source"

def resolve_cache(value: str | Path) -> Path:
    cache = Path(value).expanduser()
    if cache.is_symlink():
        raise ResolverError(f"client-source cache must not be a symlink: {cache}")
    return cache.resolve()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_relative_name(name: str) -> PurePosixPath | None:
    if not name or "\x00" in name or "\\" in name:
        raise ResolverError(f"archive contains an unsafe member name: {name!r}")
    path = PurePosixPath(name)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise ResolverError(f"archive contains an unsafe member name: {name!r}")
    return path


def ensure_under(root: Path, candidate: Path) -> None:
    try:
        candidate.relative_to(root)
    except ValueError as error:
        raise ResolverError(f"path escapes extraction root: {candidate}") from error


def iter_regular_files(root: Path) -> Iterator[tuple[Path, str, int]]:
    if not root.is_dir() or root.is_symlink():
        raise ResolverError(f"source directory is not a real directory: {root}")
    count = 0
    total = 0
    for current, directories, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        for directory in directories:
            path = current_path / directory
            if path.is_symlink():
                raise ResolverError(f"source tree contains a symlink: {path}")
        for filename in files:
            path = current_path / filename
            if path.is_symlink() or not path.is_file():
                raise ResolverError(f"source tree contains a non-regular file: {path}")
            size = path.stat().st_size
            if size > MAX_FILE_BYTES:
                raise ResolverError(f"source file is too large: {path}")
            count += 1
            total += size
            if count > MAX_FILES or total > MAX_TOTAL_BYTES:
                raise ResolverError("source tree exceeds the resolver size limits")
            relative = path.relative_to(root).as_posix()
            yield path, relative, size


def _matches_suffix(relative: str, suffix: str) -> bool:
    normalized = suffix.casefold().rstrip("/")
    candidate = relative.casefold().rstrip("/")
    return candidate == normalized or candidate.endswith("/" + normalized)


def find_required(root: Path) -> dict[str, str]:
    files = [relative for _, relative, _ in iter_regular_files(root)]
    found: dict[str, str] = {}
    for label, suffix in REQUIRED_SUFFIXES.items():
        candidates = [relative for relative in files if _matches_suffix(relative, suffix)]
        if len(candidates) != 1:
            if not candidates:
                raise ResolverError(f"required client-source marker is missing: {suffix}")
            raise ResolverError(
                f"required client-source marker is ambiguous: {suffix} ({len(candidates)} matches)"
            )
        found[label] = candidates[0]

    directories: set[str] = set()
    for relative in files:
        path = PurePosixPath(relative).parent
        while path != PurePosixPath("."):
            directories.add(path.as_posix())
            path = path.parent
    for label, suffix in REQUIRED_DIRECTORY_SUFFIXES.items():
        candidates = [relative for relative in directories if _matches_suffix(relative, suffix)]
        if len(candidates) != 1:
            if not candidates:
                raise ResolverError(f"required client-source directory is missing: {suffix}")
            raise ResolverError(
                f"required client-source directory is ambiguous: {suffix} ({len(candidates)} matches)"
            )
        found[label] = candidates[0]

    solution_candidates = [
        relative
        for relative in files
        if _matches_suffix(relative, REQUIRED_PROJECT_SUFFIXES[0])
    ]
    if len(solution_candidates) != 1:
        if not solution_candidates:
            raise ResolverError(
                f"required Visual Studio solution is missing: {REQUIRED_PROJECT_SUFFIXES[0]}"
            )
        raise ResolverError(
            "required Visual Studio solution is ambiguous: "
            f"{REQUIRED_PROJECT_SUFFIXES[0]} ({len(solution_candidates)} matches)"
        )
    found["visual_studio_solution"] = solution_candidates[0]

    project_candidates = [
        relative
        for relative in files
        if _matches_suffix(relative, REQUIRED_CLIENT_PROJECT_SUFFIX)
    ]
    if len(project_candidates) != 1:
        if not project_candidates:
            raise ResolverError(
                "required Visual Studio UserInterface project is missing: "
                f"{REQUIRED_CLIENT_PROJECT_SUFFIX}"
            )
        raise ResolverError(
            "required Visual Studio UserInterface project is ambiguous: "
            f"{REQUIRED_CLIENT_PROJECT_SUFFIX} ({len(project_candidates)} matches)"
        )
    found["visual_studio_project"] = project_candidates[0]

    solution_path = root / found["visual_studio_solution"]
    project_path = root / found["visual_studio_project"]
    try:
        solution_text = solution_path.read_text(encoding="utf-8-sig")
        project_text = project_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as error:
        raise ResolverError(f"cannot read Visual Studio metadata: {error}") from error
    if not solution_text.lstrip().startswith("Microsoft Visual Studio Solution File"):
        raise ResolverError("Visual Studio solution has an unexpected format")
    normalized_solution = solution_text.replace("\\", "/").casefold()
    if REQUIRED_CLIENT_PROJECT_SUFFIX.casefold() not in normalized_solution:
        raise ResolverError(
            "Visual Studio solution does not reference "
            f"{REQUIRED_CLIENT_PROJECT_SUFFIX}"
        )
    if "<project" not in project_text.casefold():
        raise ResolverError("Visual Studio UserInterface project has an unexpected format")
    return found


def tree_manifest(root: Path) -> tuple[str, int, int, dict[str, str]]:
    entries = sorted(iter_regular_files(root), key=lambda item: item[1])
    digest = hashlib.sha256()
    file_hashes: dict[str, str] = {}
    total = 0
    for path, relative, size in entries:
        file_digest = sha256_file(path)
        file_hashes[relative] = file_digest
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(size).encode("ascii"))
        digest.update(b"\0")
        digest.update(file_digest.encode("ascii"))
        digest.update(b"\n")
        total += size
    return digest.hexdigest(), len(entries), total, file_hashes


def validate_archive_member(name: str, size: int, seen: set[str]) -> PurePosixPath | None:
    relative = safe_relative_name(name)
    if relative is None:
        return None
    normalized = relative.as_posix()
    if normalized in seen:
        raise ResolverError(f"archive contains a duplicate member: {name!r}")
    seen.add(normalized)
    if size > MAX_FILE_BYTES:
        raise ResolverError(f"archive member is too large: {name!r}")
    return relative


def extract_zip(archive: Path, destination: Path) -> None:
    seen: set[str] = set()
    total = 0
    count = 0
    with zipfile.ZipFile(archive) as source:
        for member in source.infolist():
            relative = validate_archive_member(member.filename, member.file_size, seen)
            if relative is None:
                continue
            mode = (member.external_attr >> 16) & 0o170000
            if mode in (stat.S_IFLNK, stat.S_IFCHR, stat.S_IFBLK, stat.S_IFIFO):
                raise ResolverError(f"archive contains a link or device: {member.filename!r}")
            if member.is_dir():
                (destination / relative).mkdir(parents=True, exist_ok=True)
                continue
            count += 1
            total += member.file_size
            if count > MAX_FILES or total > MAX_TOTAL_BYTES:
                raise ResolverError("archive exceeds the resolver size limits")
            target = destination / relative
            ensure_under(destination, target)
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.open(member, "r") as input_handle, target.open("xb") as output_handle:
                shutil.copyfileobj(input_handle, output_handle, 1024 * 1024)


def extract_tar(archive: Path, destination: Path) -> None:
    seen: set[str] = set()
    total = 0
    count = 0
    with tarfile.open(archive, mode="r:*") as source:
        for member in source.getmembers():
            relative = validate_archive_member(member.name, member.size, seen)
            if relative is None:
                continue
            if member.issym() or member.islnk() or not (member.isdir() or member.isfile()):
                raise ResolverError(f"archive contains a link or non-regular member: {member.name!r}")
            if member.isdir():
                (destination / relative).mkdir(parents=True, exist_ok=True)
                continue
            count += 1
            total += member.size
            if count > MAX_FILES or total > MAX_TOTAL_BYTES:
                raise ResolverError("archive exceeds the resolver size limits")
            target = destination / relative
            ensure_under(destination, target)
            target.parent.mkdir(parents=True, exist_ok=True)
            input_handle = source.extractfile(member)
            if input_handle is None:
                raise ResolverError(f"could not read archive member: {member.name!r}")
            with input_handle, target.open("xb") as output_handle:
                shutil.copyfileobj(input_handle, output_handle, 1024 * 1024)


def extract_archive(archive: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    try:
        if zipfile.is_zipfile(archive):
            extract_zip(archive, destination)
            return
        if tarfile.is_tarfile(archive):
            extract_tar(archive, destination)
            return
    except (OSError, tarfile.TarError, zipfile.BadZipFile) as error:
        raise ResolverError(f"archive extraction failed: {error}") from error
    raise ResolverError(f"unsupported client-source archive format: {archive}")


def write_json(path: Path, value: dict[str, object]) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)

def load_lock(cache: Path) -> dict[str, object] | None:
    path = cache / "provenance.json"
    if not path.is_file():
        return None
    try:
        with path.open(encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, json.JSONDecodeError) as error:
        raise ResolverError(f"cannot read provenance lock {path}: {error}") from error
    if not isinstance(value, dict) or value.get("schema_version") != SCHEMA_VERSION:
        raise ResolverError(f"unsupported provenance lock: {path}")
    return value


def discover_local_input(args: argparse.Namespace) -> tuple[str, Path] | None:
    explicit_archive = args.archive or os.environ.get("M2_CLIENT_SOURCE_ARCHIVE")
    explicit_source = args.source_dir or os.environ.get("M2_CLIENT_SOURCE_DIR")
    if explicit_source:
        return "source_dir", Path(explicit_source).expanduser()
    if explicit_archive:
        return "archive", Path(explicit_archive).expanduser()
    reference_root_value = os.environ.get("M2_SRC_REFERENCE_DIR")
    if not reference_root_value:
        return None
    reference_root = Path(reference_root_value).expanduser()
    for relative in (
        "Client/ClientVS22.zip",
        "ClientVS22.zip",
        "Client/Reference_ClientSource.zip",
        "Reference_ClientSource.zip",
    ):
        candidate = reference_root / relative
        if candidate.exists():
            return "archive", candidate
    return None


def import_source(args: argparse.Namespace) -> dict[str, object]:
    discovered = discover_local_input(args)
    if discovered is None:
        raise ResolverError(
            "no client-source input found; set M2_CLIENT_SOURCE_ARCHIVE, "
            "M2_CLIENT_SOURCE_DIR, or M2_SRC_REFERENCE_DIR"
        )
    input_kind, input_path = discovered
    archive_value = str(input_path) if input_kind == "archive" else None
    source_value = str(input_path) if input_kind == "source_dir" else None
    expected = args.sha256 or os.environ.get("M2_CLIENT_SOURCE_SHA256", "")
    source_provenance = args.provenance or os.environ.get(
        "M2_CLIENT_SOURCE_PROVENANCE", "unknown"
    )
    cache = resolve_cache(args.cache)
    archive: Path | None = None
    archive_sha: str | None = None
    if archive_value:
        archive_input = Path(archive_value).expanduser()
        if archive_input.is_symlink():
            raise ResolverError(f"client-source archive must not be a symlink: {archive_input}")
        archive = archive_input.resolve()
        if not archive.is_file():
            raise ResolverError(f"client-source archive is not a regular file: {archive}")
        archive_sha = sha256_file(archive)
        if expected and archive_sha != expected.casefold():
            raise ResolverError(
                f"client-source archive sha256 mismatch: expected {expected}, got {archive_sha}"
            )

    cache.mkdir(parents=True, exist_ok=True)
    source_root: Path
    temporary: Path | None = None
    if source_value:
        source_input = Path(source_value).expanduser()
        if source_input.is_symlink():
            raise ResolverError(f"client-source directory must not be a symlink: {source_input}")
        source_root = source_input.resolve()
    else:
        assert archive is not None
        temporary = Path(tempfile.mkdtemp(prefix="import-", dir=cache))
        source_root = temporary
        try:
            extract_archive(archive, source_root)
        except BaseException:
            shutil.rmtree(temporary, ignore_errors=True)
            raise

    try:
        required = find_required(source_root)
        tree_sha, file_count, total_bytes, file_hashes = tree_manifest(source_root)
        destination = cache / "source"
        if temporary is not None:
            if destination.is_symlink() or destination.is_file():
                destination.unlink()
            elif destination.exists():
                shutil.rmtree(destination)
            os.replace(temporary, destination)
            temporary = None
            source_root = destination
        status = SOURCE_STATUS_VERIFIED if expected else SOURCE_STATUS_CANDIDATE
        provenance = "pinned" if expected else "unpinned"
        lock = {
            "schema_version": SCHEMA_VERSION,
            "status": status,
            "integrity": "verified",
            "provenance_pinned": bool(expected),
            "reference_dimensions": reference_dimensions(
                integrity="locally_locked" if expected else "unlocked",
                provenance=source_provenance,
                source_validation="structurally_valid",
            ),
            "status_dimensions": status_dimensions(
                artifact="present",
                integrity="verified",
                provenance=provenance,
                source="valid",
            ),
            "blockers": [] if expected else ["provenance_unpinned"],
            "input_kind": input_kind,
            "archive": str(archive) if archive else None,
            "archive_sha256": archive_sha,
            "source_dir": str(source_root),
            "source_tree_sha256": tree_sha,
            "file_count": file_count,
            "total_bytes": total_bytes,
            "required_markers": required,
            "file_sha256": file_hashes,
            "imported_at": datetime.now(timezone.utc).isoformat(),
        }
        write_json(cache / "provenance.json", lock)
        return lock
    except ResolverError as error:
        return {
            "schema_version": SCHEMA_VERSION,
            "status": SOURCE_STATUS_INCOMPATIBLE,
            "reference_dimensions": reference_dimensions(
                integrity="locally_locked" if archive and expected else "unlocked",
                provenance=source_provenance,
                source_validation="invalid",
            ),
            "status_dimensions": status_dimensions(
                artifact="present",
                integrity="verified" if archive else "unknown",
                provenance="pinned" if expected else "unpinned",
                source="invalid",
            ),
            "blockers": ["source_invalid"],
            "input_kind": input_kind,
            "archive": str(archive) if archive else None,
            "archive_sha256": archive_sha,
            "reason": str(error),
        }
    finally:
        if temporary is not None:
            shutil.rmtree(temporary, ignore_errors=True)

def status_source(cache: Path) -> dict[str, object]:
    lock = load_lock(cache)
    if lock is None:
        return {
            "schema_version": SCHEMA_VERSION,
            "status": SOURCE_STATUS_ABSENT,
            "reference_dimensions": reference_dimensions(
                integrity="unlocked",
                provenance="unknown",
                source_validation="invalid",
            ),
            "status_dimensions": status_dimensions(
                artifact="absent",
                integrity="unknown",
                provenance="unknown",
                source="unknown",
            ),
            "blockers": ["source_absent"],
            "cache": str(cache),
        }

    result = dict(lock)
    result["cache"] = str(cache)
    stored_reference = lock.get("reference_dimensions")
    result["reference_dimensions"] = (
        dict(stored_reference)
        if isinstance(stored_reference, dict)
        else reference_dimensions(
            integrity="locally_locked" if lock.get("provenance_pinned") else "unlocked",
            provenance="unknown",
            source_validation="structurally_valid",
        )
    )
    stored_dimensions = lock.get("status_dimensions")
    result["status_dimensions"] = (
        dict(stored_dimensions)
        if isinstance(stored_dimensions, dict)
        else status_dimensions(
            artifact="present",
            integrity="verified",
            provenance="pinned" if lock.get("provenance_pinned") else "unpinned",
            source="valid",
        )
    )
    stored_blockers = lock.get("blockers")
    blockers = list(stored_blockers) if isinstance(stored_blockers, list) else []
    if not lock.get("provenance_pinned") and "provenance_unpinned" not in blockers:
        blockers.append("provenance_unpinned")
    result["blockers"] = blockers

    def set_dimension(name: str, value: str) -> None:
        dimensions = result["status_dimensions"]
        assert isinstance(dimensions, dict)
        dimensions[name] = value

    def set_reference_dimension(name: str, value: str) -> None:
        dimensions = result["reference_dimensions"]
        assert isinstance(dimensions, dict)
        dimensions[name] = value

    def add_blocker(value: str) -> None:
        if value not in blockers:
            blockers.append(value)

    archive_value = lock.get("archive")
    source_dir_value = lock.get("source_dir")
    if archive_value:
        archive = Path(str(archive_value))
        if archive.is_symlink() or not archive.is_file():
            result["status"] = "archive-missing"
            set_dimension("artifact", "missing")
            set_dimension("integrity", "unknown")
            set_dimension("source", "unknown")
            set_reference_dimension("integrity", "unlocked")
            set_reference_dimension("source_validation", "invalid")
            add_blocker("archive_missing")
            return result
        if sha256_file(archive) != lock.get("archive_sha256"):
            result["status"] = "archive-changed"
            set_dimension("integrity", "changed")
            set_reference_dimension("integrity", "unlocked")
            add_blocker("archive_changed")
            return result
    if not source_dir_value:
        result["status"] = SOURCE_STATUS_INCOMPATIBLE
        result["reason"] = "provenance lock has no source directory"
        set_dimension("source", "missing")
        set_reference_dimension("source_validation", "invalid")
        add_blocker("source_missing")
        return result
    source_dir = Path(str(source_dir_value))
    if source_dir.is_symlink() or not source_dir.is_dir():
        result["status"] = "source-missing"
        set_dimension("source", "missing")
        set_reference_dimension("source_validation", "invalid")
        add_blocker("source_missing")
        return result
    try:
        required = find_required(source_dir)
        tree_sha, file_count, total_bytes, _ = tree_manifest(source_dir)
    except ResolverError as error:
        result["status"] = SOURCE_STATUS_INCOMPATIBLE
        result["reason"] = str(error)
        set_dimension("source", "invalid")
        set_reference_dimension("source_validation", "invalid")
        add_blocker("source_invalid")
        return result
    if (
        required != lock.get("required_markers")
        or tree_sha != lock.get("source_tree_sha256")
        or file_count != lock.get("file_count")
        or total_bytes != lock.get("total_bytes")
    ):
        result["status"] = "source-changed"
        set_dimension("source", "changed")
        set_reference_dimension("source_validation", "invalid")
        add_blocker("source_changed")
        return result
    result["status"] = str(lock.get("status", SOURCE_STATUS_CANDIDATE))
    return result


def clean_cache(cache: Path) -> dict[str, object]:
    cache = cache.expanduser()
    if cache.is_symlink():
        raise ResolverError(f"refusing to clean symlink cache path: {cache}")
    cache = cache.resolve()
    if cache == Path("/") or len(cache.parts) < 3:
        raise ResolverError(f"refusing to clean unsafe cache path: {cache}")
    if cache.exists():
        if not cache.is_dir():
            raise ResolverError(f"refusing to clean non-directory cache path: {cache}")
        shutil.rmtree(cache)
    return {"schema_version": SCHEMA_VERSION, "status": "clean", "cache": str(cache)}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    status = subparsers.add_parser("status", help="report the current provenance state")
    status.add_argument("--cache", default=str(default_cache()))
    importer = subparsers.add_parser("import", help="import and verify an owned source archive")
    importer.add_argument("--archive")
    importer.add_argument("--source-dir")
    importer.add_argument("--cache", default=str(default_cache()))
    importer.add_argument("--sha256")
    importer.add_argument(
        "--provenance",
        choices=PROVENANCE_STATES,
        default=None,
        help="operator-attested acquisition provenance; defaults to unknown",
    )
    verify = subparsers.add_parser("verify", help="require a verified provenance lock")
    verify.add_argument("--cache", default=str(default_cache()))
    cleaner = subparsers.add_parser("clean", help="remove only the resolver cache")
    cleaner.add_argument("--cache", default=str(default_cache()))
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cache = resolve_cache(args.cache)
        if args.command == "import":
            result = import_source(args)
        elif args.command == "status":
            result = status_source(cache)
        elif args.command == "verify":
            result = status_source(cache)
            if result.get("status") != "verified":
                raise ResolverError(f"client-source provenance is not verified: {result.get('status')}")
        elif args.command == "clean":
            result = clean_cache(cache)
        else:
            raise ResolverError(f"unknown command: {args.command}")
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except ResolverError as error:
        print(json.dumps({"status": "error", "error": str(error)}, indent=2), file=sys.stderr)
        return 2
    except OSError as error:
        print(json.dumps({"status": "error", "error": str(error)}, indent=2), file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
