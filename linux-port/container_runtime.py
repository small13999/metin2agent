"""Shared Podman/Docker selection for public harness tooling."""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable

SUPPORTED_RUNTIMES = ("podman", "docker")


class RuntimeUnavailable(RuntimeError):
    """No supported container runtime can be executed."""


def resolve_container_runtime(
    explicit: str | None = None,
    *,
    environ: dict[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> str:
    env = os.environ if environ is None else environ
    requested = explicit or env.get("M2_CONTAINER_RUNTIME") or env.get("M2_BENCH_CONTAINER_RUNTIME")
    if requested:
        if requested not in SUPPORTED_RUNTIMES:
            raise RuntimeUnavailable(f"unsupported container runtime: {requested}")
        if which(requested) is None:
            raise RuntimeUnavailable(f"configured container runtime is unavailable: {requested}")
        return requested
    for candidate in SUPPORTED_RUNTIMES:
        if which(candidate) is not None:
            return candidate
    raise RuntimeUnavailable("neither podman nor docker is available")
