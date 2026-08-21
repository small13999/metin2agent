#!/usr/bin/env python3
"""Render the delimited README agent-status block from the validated capability ledger.

The renderer is a pure projection of `capabilities.json`: it copies stored statuses
verbatim, never derives evidence, and never upgrades a claim. It fails closed on an
invalid ledger, missing or duplicate markers, and (--check) stale bytes.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import validate_capabilities

ROOT = Path(__file__).resolve().parents[1]
START_MARKER = "<!-- agent-status:start -->"
END_MARKER = "<!-- agent-status:end -->"

# Raw ledger statuses in display order. Kept beside validate_capabilities.STATUSES;
# rendering refuses to run if the two vocabularies ever disagree.
STATUS_ORDER = (
    "implemented", "not_implemented", "passed", "failed", "blocked",
    "not_exercised", "not_run", "historical_observation",
)
STATUS_CODES = {
    "implemented": "impl",
    "not_implemented": "not-impl",
    "passed": "pass",
    "failed": "FAIL",
    "blocked": "blocked",
    "not_exercised": "not-ex",
    "not_run": "not-run",
    "historical_observation": "hist",
}


class RenderError(Exception):
    """Raised whenever rendering must fail closed."""


def read_text(path: Path) -> str:
    try:
        with open(path, "r", encoding="utf-8", newline="") as handle:
            return handle.read()
    except OSError as error:
        raise RenderError(f"cannot read {path}: {error}") from error


def load_ledger(path: Path) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            ledger = json.load(handle)
    except (OSError, json.JSONDecodeError) as error:
        raise RenderError(f"cannot load ledger {path}: {error}") from error
    if not isinstance(ledger, dict):
        raise RenderError(f"ledger {path} must be a JSON object")
    return ledger


def _validated(ledger: dict[str, Any]) -> None:
    errors = validate_capabilities.validate(ledger)
    if errors:
        raise RenderError("capability ledger is invalid: " + "; ".join(errors))
    if set(STATUS_ORDER) != set(validate_capabilities.STATUSES):
        raise RenderError(
            "renderer status vocabulary does not match validate_capabilities.STATUSES; "
            "refusing to silently drop statuses"
        )
    unsafe = sorted(
        name
        for name in ledger["domains"]
        if "|" in name or "*" in name or "\n" in name
    )
    if unsafe:
        raise RenderError("scenario names cannot be rendered as table rows: " + ", ".join(unsafe))


def status_counts(ledger: dict[str, Any]) -> dict[str, dict[str, int]]:
    """Raw per-dimension status counts copied straight from the ledger."""
    counts = {
        dimension: {status: 0 for status in STATUS_ORDER}
        for dimension in validate_capabilities.DIMENSIONS
    }
    for domain in ledger["domains"].values():
        for dimension in validate_capabilities.DIMENSIONS:
            counts[dimension][domain[dimension]["status"]] += 1
    return counts


def render_block(ledger: dict[str, Any]) -> str:
    """Build the body that belongs between the markers."""
    _validated(ledger)
    domains = ledger["domains"]
    dimensions = validate_capabilities.DIMENSIONS
    strict_count = sum(
        1 for domain in domains.values() if domain["strict_benchmark"]["eligible"]
    )
    counts = status_counts(ledger)

    lines = [
        "### Agent capability status",
        "",
        "Machine-generated from [`agent-harness/capabilities.json`](agent-harness/capabilities.json)",
        f"(ledger schema {ledger['schema_version']}, source commit `{ledger['source_commit']}`,",
        f"generated {ledger['generated_at']}) by `python3 agent-harness/render_agent_status.py`.",
        "Hand edits between the markers are overwritten and CI rejects stale bytes. Evidence and",
        "strict-benchmark blockers stay in the ledger; this block copies stored statuses verbatim",
        "and never derives or upgrades a claim.",
        "",
        f"Stored verdicts: {len(domains)} scenarios, {strict_count} strict-benchmark eligible.",
        "",
        "Dimension status counts (raw ledger statuses):",
        "",
        "| status | " + " | ".join(dimensions) + " |",
        "| --- " + " | ---:" * len(dimensions) + " |",
    ]
    for status in STATUS_ORDER:
        cells = [status] + [str(counts[dimension][status]) for dimension in dimensions]
        lines.append("| " + " | ".join(cells) + " |")
    lines += [
        "",
        "Per-scenario raw statuses. Codes: `impl` implemented, `not-impl` not_implemented,",
        "`pass` passed, `FAIL` failed, `blocked` blocked, `not-ex` not_exercised,",
        "`not-run` not_run, `hist` historical_observation; a trailing `*` marks stored",
        "strict-benchmark eligibility.",
        "",
        "| scenario | " + " | ".join(dimensions) + " |",
        "| --- " + " | ---" * len(dimensions) + " |",
    ]
    for name in sorted(domains):
        domain = domains[name]
        cells = [name] + [
            STATUS_CODES[domain[dimension]["status"]] for dimension in dimensions
        ]
        if domain["strict_benchmark"]["eligible"]:
            cells[0] += " *"
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def split_marked(text: str) -> tuple[str, str, str]:
    """Split README text into (head, marked body, tail); fail closed unless well formed."""
    starts = text.count(START_MARKER)
    ends = text.count(END_MARKER)
    if starts != 1 or ends != 1:
        raise RenderError(
            f"expected exactly one {START_MARKER} and one {END_MARKER}; "
            f"found {starts} start and {ends} end"
        )
    start = text.index(START_MARKER)
    end = text.index(END_MARKER)
    if end < start:
        raise RenderError("agent-status end marker appears before the start marker")
    return (
        text[:start],
        text[start + len(START_MARKER):end],
        text[end + len(END_MARKER):],
    )


def marked_body(ledger: dict[str, Any]) -> str:
    """The exact text that belongs between the markers: one newline around the block."""
    return "\n" + render_block(ledger) + "\n"


def render_readme(text: str, ledger: dict[str, Any]) -> str:
    """Return README text with the marked block regenerated; hand text is preserved byte-for-byte."""
    head, _, tail = split_marked(text)
    return head + START_MARKER + marked_body(ledger) + END_MARKER + tail


def is_fresh(text: str, ledger: dict[str, Any]) -> bool:
    """True when the committed block is byte-identical to what the ledger renders to."""
    return split_marked(text)[1] == marked_body(ledger)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="fail when the committed block is stale or markers are broken; write nothing",
    )
    parser.add_argument(
        "--ledger",
        type=Path,
        default=Path(__file__).with_name("capabilities.json"),
    )
    parser.add_argument("--readme", type=Path, default=ROOT / "README.md")
    args = parser.parse_args(argv)
    try:
        ledger = load_ledger(args.ledger)
        current = read_text(args.readme)
        if args.check:
            if is_fresh(current, ledger):
                print(f"{args.readme}: agent status block is up to date")
                return 0
            print(
                f"{args.readme}: agent status block is stale; "
                "run python3 agent-harness/render_agent_status.py"
            )
            return 1
        updated = render_readme(current, ledger)
        if updated == current:
            print(f"{args.readme}: agent status block already up to date")
            return 0
        with open(args.readme, "w", encoding="utf-8", newline="") as handle:
            handle.write(updated)
        print(f"{args.readme}: agent status block regenerated")
        return 0
    except RenderError as error:
        print(f"render_agent_status: {error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
