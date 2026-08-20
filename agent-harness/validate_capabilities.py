#!/usr/bin/env python3
"""Validate capability evidence and strict-eligibility invariants."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DIMENSIONS = (
    "implementation", "unit_tests", "live_server_dispatch",
    "graphical_observer", "exact_reference_client_comparison",
)
STATUSES = {
    "not_implemented", "implemented", "passed", "failed", "not_run",
    "unavailable", "not_applicable", "historical_observation",
}
STRICT_PASS = {
    "implementation": "implemented",
    "unit_tests": "passed",
    "live_server_dispatch": "passed",
    "graphical_observer": "passed",
    "exact_reference_client_comparison": "passed",
}
EVIDENCE_TYPES = {
    "implementation", "unit_test", "live_server_trace", "graphical_observation",
    "exact_reference_comparison", "design_constraint",
}
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")


def validate(ledger: Any, root: Path = ROOT) -> list[str]:
    errors: list[str] = []
    if not isinstance(ledger, dict) or ledger.get("schema_version") != 1:
        return ["ledger schema_version must be 1"]
    if not COMMIT_RE.fullmatch(str(ledger.get("source_commit", ""))):
        errors.append("source_commit must be a full lowercase Git SHA")
    try:
        dt.datetime.fromisoformat(str(ledger.get("generated_at", "")).replace("Z", "+00:00"))
    except ValueError:
        errors.append("generated_at must be RFC3339")
    domains = ledger.get("domains")
    if not isinstance(domains, dict) or not domains:
        return errors + ["domains must be a non-empty object"]
    for name, domain in domains.items():
        prefix = f"domains.{name}"
        if not isinstance(domain, dict):
            errors.append(f"{prefix} must be an object")
            continue
        for dimension in DIMENSIONS:
            value = domain.get(dimension)
            if not isinstance(value, dict) or value.get("status") not in STATUSES:
                errors.append(f"{prefix}.{dimension}.status is invalid")
        strict = domain.get("strict_benchmark")
        if not isinstance(strict, dict) or not isinstance(strict.get("eligible"), bool) or not isinstance(strict.get("blockers"), list):
            errors.append(f"{prefix}.strict_benchmark is invalid")
        elif strict["eligible"]:
            incomplete = [
                dimension
                for dimension, required in STRICT_PASS.items()
                if domain.get(dimension, {}).get("status") != required
            ]
            if incomplete or strict["blockers"]:
                errors.append(f"{prefix} cannot be strict-eligible with incomplete gates or blockers")
        elif not strict["blockers"]:
            errors.append(f"{prefix} must name strict-benchmark blockers")
        evidence = domain.get("evidence")
        if not isinstance(evidence, list):
            errors.append(f"{prefix}.evidence must be an array")
            continue
        exact_evidence = False
        graphical_evidence = False
        for index, item in enumerate(evidence):
            where = f"{prefix}.evidence[{index}]"
            if not isinstance(item, dict):
                errors.append(f"{where} must be an object")
                continue
            path_text = item.get("path")
            path = Path(path_text) if isinstance(path_text, str) else Path("/")
            if path.is_absolute() or ".." in path.parts or not (root / path).is_file():
                errors.append(f"{where}.path must name an existing public-tree file")
            if item.get("tracked") is not True:
                errors.append(f"{where}.tracked must be true")
            if not COMMIT_RE.fullmatch(str(item.get("source_commit", ""))):
                errors.append(f"{where}.source_commit must be a full Git SHA")
            try:
                dt.date.fromisoformat(str(item.get("date", "")))
            except ValueError:
                errors.append(f"{where}.date must be ISO-8601")
            evidence_type = item.get("type")
            dimensions = item.get("dimensions")
            if evidence_type not in EVIDENCE_TYPES:
                errors.append(f"{where}.type is invalid")
            if (
                not isinstance(dimensions, list)
                or not dimensions
                or any(not isinstance(dimension, str) or dimension not in DIMENSIONS for dimension in dimensions)
                or len(set(dimensions)) != len(dimensions)
            ):
                errors.append(f"{where}.dimensions is invalid")
                dimensions = []
            exact_evidence |= evidence_type == "exact_reference_comparison" and "exact_reference_client_comparison" in dimensions
            graphical_evidence |= evidence_type == "graphical_observation" and "graphical_observer" in dimensions
        if domain.get("exact_reference_client_comparison", {}).get("status") == "passed" and not exact_evidence:
            errors.append(f"{prefix} claims exact comparison without exact-reference evidence")
        if domain.get("graphical_observer", {}).get("status") in {"passed", "historical_observation"} and not graphical_evidence:
            errors.append(f"{prefix} claims graphical observation without graphical evidence")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", nargs="?", type=Path, default=Path(__file__).with_name("capabilities.json"))
    args = parser.parse_args(argv)
    try:
        ledger = json.loads(args.ledger.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        print(f"capabilities: {error}")
        return 1
    errors = validate(ledger)
    if errors:
        for error in errors:
            print(f"capabilities: {error}")
        return 1
    strict_count = sum(
        bool(domain["strict_benchmark"]["eligible"])
        for domain in ledger["domains"].values()
    )
    print(f"capabilities: valid ({len(ledger['domains'])} domains, {strict_count} strict claims)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
