#!/usr/bin/env python3
"""Syntax-check tracked shell programs with their declared interpreter."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHELL_SHEBANG = re.compile(
    rb"^#![ \t]*(?:/usr/bin/env(?:[ \t]+-S)?[ \t]+)?(?:/[^ \t\r\n]+/)?(bash|sh)(?:[ \t]|$)"
)


def index_paths(root: Path = ROOT) -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "--cached", "-z"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return [
        item.decode("utf-8", errors="surrogateescape")
        for item in result.stdout.split(b"\0")
        if item
    ]


def index_blob(root: Path, relative: str) -> bytes:
    return subprocess.run(
        ["git", "show", f":{relative}"],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout


def shell_dialect(relative: str, data: bytes) -> str | None:
    first_line = data.splitlines()[0] if data else b""
    match = SHELL_SHEBANG.match(first_line)
    if match:
        return match.group(1).decode("ascii")
    if relative.endswith(".sh"):
        raise ValueError("tracked .sh file has no supported sh/bash shebang")
    return None


def check(root: Path = ROOT, *, source: str = "index") -> list[str]:
    if source not in {"index", "worktree"}:
        raise ValueError(f"unsupported source: {source}")
    failures: list[str] = []
    for relative in index_paths(root):
        try:
            data = index_blob(root, relative) if source == "index" else (root / relative).read_bytes()
            dialect = shell_dialect(relative, data)
        except (OSError, subprocess.CalledProcessError, ValueError) as error:
            failures.append(f"{relative}: {error}")
            continue
        if dialect is None:
            continue
        try:
            result = subprocess.run(
                [dialect, "-n"],
                input=data,
                capture_output=True,
                check=False,
            )
        except OSError as error:
            failures.append(f"{relative}: cannot run {dialect}: {error}")
            continue
        if result.returncode:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            failures.append(f"{relative} ({dialect} -n): {detail or 'syntax error'}")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worktree", action="store_true")
    args = parser.parse_args(argv)
    try:
        failures = check(source="worktree" if args.worktree else "index")
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        print(f"shell-syntax: {error}", file=sys.stderr)
        return 1
    if failures:
        for failure in failures:
            print(f"shell-syntax: {failure}", file=sys.stderr)
        return 1
    print("shell-syntax: clean")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
