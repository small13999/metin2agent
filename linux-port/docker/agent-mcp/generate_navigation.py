#!/usr/bin/env python3
"""Generate a private navigation artifact from exact Metin2 client map packs.

The output contains only client-static attribute bytes and provenance digests. It
must stay private: this script is the public, reproducible transformation.
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import json
import os
import struct
import tempfile
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from navigation import (
    GRID_ENCODING,
    NAVIGATION_ARTIFACT_TYPE,
    NAVIGATION_SCHEMA_VERSION,
    navigation_generation,
    navigation_source_fingerprint,
)

_INDEX_KEY = (45_129_401, 92_367_215, 681_285_731, 1_710_201)
_SECURITY_KEY = (78_952_482, 527_348_324, 1_632_942, 486_274_726)
_MCOZ = int.from_bytes(b"MCOZ", "little")
_EPKD = int.from_bytes(b"EPKD", "little")
_INDEX_RECORD = struct.Struct("<i161s3xIIIIIb3x")
_ATTR_HEADER = struct.Struct("<HHH")
_TILE_CELLS = 256
_CELL_SIZE = 100
_BLOCK_MASK = 1


class GenerationError(RuntimeError):
    pass


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while block := source.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _tea_decode_block(y: int, z: int, key: tuple[int, int, int, int]) -> tuple[int, int]:
    mask = 0xFFFFFFFF
    delta = 0x9E3779B9
    total = delta * 32 & mask
    for _ in range(32):
        z = (z - ((((y << 4) & mask) ^ (y >> 5)) + y & mask ^ (total + key[(total >> 11) & 3]) & mask)) & mask
        total = total - delta & mask
        y = (y - ((((z << 4) & mask) ^ (z >> 5)) + z & mask ^ (total + key[total & 3]) & mask)) & mask
    return y, z


class _Lzo:
    def __init__(self) -> None:
        try:
            self._library = ctypes.CDLL("liblzo2.so.2")
        except OSError as error:
            raise GenerationError("liblzo2.so.2 is required to decode client packs") from error
        self._decompress = self._library.lzo1x_decompress
        self._decompress.argtypes = [
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
        ]
        self._decompress.restype = ctypes.c_int

    def object(self, blob: bytes, key: tuple[int, int, int, int] | None = None) -> bytes:
        if len(blob) < 20:
            raise GenerationError("compressed client object is truncated")
        magic, encrypted_size, compressed_size, real_size = struct.unpack_from("<4I", blob)
        if magic != _MCOZ or real_size <= 0:
            raise GenerationError("compressed client object header is invalid")
        if encrypted_size:
            if key is None or encrypted_size % 8 or len(blob) < 16 + encrypted_size:
                raise GenerationError("encrypted client object is invalid")
            encrypted = blob[16 : 16 + encrypted_size]
            decrypted = bytearray(encrypted_size)
            for offset in range(0, encrypted_size, 8):
                y, z = struct.unpack_from("<2I", encrypted, offset)
                struct.pack_into("<2I", decrypted, offset, *_tea_decode_block(y, z, key))
            if decrypted[:4] != b"MCOZ":
                raise GenerationError("client object key does not match")
            compressed = decrypted[4 : 4 + compressed_size]
        else:
            if len(blob) < 20 + compressed_size or blob[16:20] != b"MCOZ":
                raise GenerationError("compressed client object marker is invalid")
            compressed = blob[20 : 20 + compressed_size]
        if len(compressed) != compressed_size:
            raise GenerationError("compressed client object payload is truncated")
        output = ctypes.create_string_buffer(real_size)
        output_size = ctypes.c_size_t(real_size)
        source = (ctypes.c_ubyte * len(compressed)).from_buffer_copy(compressed)
        result = self._decompress(source, len(compressed), output, ctypes.byref(output_size), None)
        if result or output_size.value != real_size:
            raise GenerationError(f"LZO decompression failed with result {result}")
        return output.raw[: output_size.value]


class _Pack:
    def __init__(self, index_path: Path, data_path: Path) -> None:
        self._lzo = _Lzo()
        self._data = data_path.read_bytes()
        index = self._lzo.object(index_path.read_bytes(), _INDEX_KEY)
        if len(index) < 12:
            raise GenerationError("client pack index is truncated")
        magic, version, count = struct.unpack_from("<3I", index)
        if magic != _EPKD or version != 2 or count <= 0:
            raise GenerationError("client pack index header is invalid")
        expected_size = 12 + count * _INDEX_RECORD.size
        if len(index) != expected_size:
            raise GenerationError("client pack index size does not match its record count")
        self._records: dict[str, tuple[int, int, int]] = {}
        for offset in range(12, len(index), _INDEX_RECORD.size):
            _, raw_name, _, _, data_size, _, position, compression = _INDEX_RECORD.unpack_from(index, offset)
            name = raw_name.split(b"\0", 1)[0].decode("ascii", "strict").replace("\\", "/").lower()
            if not name:
                continue
            if name in self._records:
                raise GenerationError(f"duplicate client pack member: {name}")
            if position + data_size > len(self._data):
                raise GenerationError(f"client pack member is outside data file: {name}")
            self._records[name] = (position, data_size, compression)

    @property
    def names(self) -> Iterable[str]:
        return self._records

    def read(self, name: str) -> bytes:
        normalized = name.replace("\\", "/").lower()
        try:
            position, size, compression = self._records[normalized]
        except KeyError:
            raise GenerationError(f"client pack member is missing: {normalized}") from None
        blob = self._data[position : position + size]
        if compression == 0:
            result = blob
        elif compression == 1:
            result = self._lzo.object(blob)
        elif compression == 2:
            result = self._lzo.object(blob, _SECURITY_KEY)
        else:
            raise GenerationError(f"unsupported compression type {compression}: {normalized}")
        return result


def _setting(text: str) -> dict[str, tuple[int, ...]]:
    values: dict[str, tuple[int, ...]] = {}
    for raw_line in text.splitlines():
        fields = raw_line.split()
        if not fields or fields[0] not in {"MapSize", "BasePosition"}:
            continue
        if fields[0] in values or len(fields) != 3:
            raise GenerationError(f"invalid duplicate map setting: {fields[0]}")
        try:
            values[fields[0]] = (int(fields[1]), int(fields[2]))
        except ValueError:
            raise GenerationError(f"invalid map setting: {fields[0]}") from None
    if set(values) != {"MapSize", "BasePosition"}:
        raise GenerationError("MapSize or BasePosition is missing from setting.txt")
    if min(*values["MapSize"]) <= 0:
        raise GenerationError("map dimensions must be positive")
    return values


def _atlas(path: Path, map_name: str) -> tuple[int, int, int, int]:
    matches: list[tuple[int, int, int, int]] = []
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        fields = raw_line.split()
        if len(fields) != 5 or fields[0].lower() != map_name.lower():
            continue
        try:
            matches.append(tuple(int(value) for value in fields[1:]))
        except ValueError:
            raise GenerationError(f"invalid atlas entry for {map_name}") from None
    if len(matches) != 1:
        raise GenerationError(f"atlas entry for {map_name} is missing or ambiguous")
    return matches[0]


def _assemble(pack: _Pack, map_name: str, tiles_x: int, tiles_y: int) -> bytes:
    prefix = map_name.lower().rstrip("/") + "/"
    expected = {
        f"{prefix}{tile_x:03d}{tile_y:03d}/attr.atr"
        for tile_y in range(tiles_y)
        for tile_x in range(tiles_x)
    }
    actual = {name for name in pack.names if name.startswith(prefix) and name.endswith("/attr.atr")}
    if actual != expected:
        missing = sorted(expected - actual)
        unexpected = sorted(actual - expected)
        raise GenerationError(f"attribute tile set mismatch; missing={missing}, unexpected={unexpected}")
    width = tiles_x * _TILE_CELLS
    rows = bytearray(width * tiles_y * _TILE_CELLS)
    for tile_y in range(tiles_y):
        for tile_x in range(tiles_x):
            name = f"{prefix}{tile_x:03d}{tile_y:03d}/attr.atr"
            blob = pack.read(name)
            if len(blob) != _ATTR_HEADER.size + _TILE_CELLS * _TILE_CELLS:
                raise GenerationError(f"attribute tile size is invalid: {name}")
            magic, tile_width, tile_height = _ATTR_HEADER.unpack_from(blob)
            if (magic, tile_width, tile_height) != (2634, _TILE_CELLS, _TILE_CELLS):
                raise GenerationError(f"attribute tile header is invalid: {name}")
            tile = memoryview(blob)[_ATTR_HEADER.size :]
            for row in range(_TILE_CELLS):
                source_start = row * _TILE_CELLS
                destination_start = (tile_y * _TILE_CELLS + row) * width + tile_x * _TILE_CELLS
                rows[destination_start : destination_start + _TILE_CELLS] = tile[source_start : source_start + _TILE_CELLS]
    return bytes(rows)


def generate(arguments: argparse.Namespace) -> dict[str, Any]:
    index_path = Path(arguments.eix)
    data_path = Path(arguments.epk)
    atlas_path = Path(arguments.atlas)
    pack = _Pack(index_path, data_path)
    map_name = arguments.map_name.strip().replace("\\", "/")
    settings = _setting(pack.read(f"{map_name}/setting.txt").decode("ascii", "strict"))
    tiles_x, tiles_y = settings["MapSize"]
    origin_x, origin_y = settings["BasePosition"]
    if _atlas(atlas_path, map_name) != (origin_x, origin_y, tiles_x, tiles_y):
        raise GenerationError("atlas entry does not match the packed map setting")
    cells = _assemble(pack, map_name, tiles_x, tiles_y)
    source = {
        "client_source_sha256": arguments.client_source_sha256,
        "client_archive_sha256": arguments.client_archive_sha256,
        "map_pack_sha256": hashlib.sha256(index_path.read_bytes() + data_path.read_bytes()).hexdigest(),
    }
    for name, digest in source.items():
        if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
            raise GenerationError(f"{name} must be a lowercase SHA-256 digest")
    source_fingerprint = navigation_source_fingerprint(source)
    grid_sha = hashlib.sha256(cells).hexdigest()
    metadata = {
        "map_index": arguments.map_index,
        "origin_x": origin_x,
        "origin_y": origin_y,
        "cell_size": _CELL_SIZE,
        "width": tiles_x * _TILE_CELLS,
        "height": tiles_y * _TILE_CELLS,
        "block_mask": _BLOCK_MASK,
    }
    map_value = {
        "map_index": arguments.map_index,
        "name": map_name,
        "origin": {"x": origin_x, "y": origin_y},
        "cell_size": _CELL_SIZE,
        "width": metadata["width"],
        "height": metadata["height"],
        "block_mask": _BLOCK_MASK,
        "grid_encoding": GRID_ENCODING,
        "grid_sha256": grid_sha,
        "grid_data": base64.b64encode(zlib.compress(cells, level=9)).decode("ascii"),
        "generation": navigation_generation(source_fingerprint, metadata, grid_sha),
    }
    return {
        "schema_version": NAVIGATION_SCHEMA_VERSION,
        "artifact_type": NAVIGATION_ARTIFACT_TYPE,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": source,
        "maps": [map_value],
    }


def _write_private(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(value, output, sort_keys=True, separators=(",", ":"))
            output.write("\n")
        os.replace(temporary_name, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        try:
            os.unlink(temporary_name)
        except OSError:
            pass
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--eix", required=True)
    parser.add_argument("--epk", required=True)
    parser.add_argument("--atlas", required=True)
    parser.add_argument("--map-name", required=True)
    parser.add_argument("--map-index", required=True, type=int)
    parser.add_argument("--client-source-sha256", required=True)
    parser.add_argument("--client-archive-sha256", required=True)
    parser.add_argument("--output", required=True)
    arguments = parser.parse_args()
    try:
        value = generate(arguments)
        _write_private(Path(arguments.output), value)
    except (GenerationError, OSError, UnicodeError, struct.error) as error:
        parser.error(str(error))
    summary = value["maps"][0]
    print(json.dumps({
        "output": str(Path(arguments.output)),
        "map": summary["name"],
        "map_index": summary["map_index"],
        "origin": summary["origin"],
        "cell_size": summary["cell_size"],
        "width": summary["width"],
        "height": summary["height"],
        "generation": summary["generation"],
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
