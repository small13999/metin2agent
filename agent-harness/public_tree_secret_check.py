#!/usr/bin/env python3
"""Fail CI when tracked public files contain credentials or generated artifacts."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DANGEROUS_PATHS = (
    re.compile(r"(^|/)(\.env|\.fixture-credentials\.json|secrets?\.json|credentials?\.json)$"),
    re.compile(r"(^|/)(runs?|traces?|\.agent-private)(/|$)"),
    re.compile(r"\.(pem|p12|pfx|key|jks|jsonl|trace|pcap|dump|zip|7z|rar|tar(?:\.gz)?)$", re.I),
)
PRIVATE_KEY = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")
HIGH_CONFIDENCE_TOKENS = (
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"https?://[^\s/:]+:[^\s/@]+@", re.I),
)
ASSIGNMENT = re.compile(
    r"(?m)^[ \t]*(?:export[ \t]+)?((?:M2|DB|DATABASE|AWS|GITHUB|API)_[A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API_KEY)[A-Z0-9_]*)[ \t]*[:=][ \t]*([^\s#]*)"
)
STRUCTURED_SECRET = re.compile(
    r"(?im)^[ \t]*[\"']?(password|passwd|secret|token|api_key)[\"']?[ \t]*:[ \t]*([\"'])([^\"']+)\2"
)
FIXTURE_LITERAL = re.compile(r"(?im)\b(?:bot|observer)_password[ \t]*=[ \t]*(['\"])([^'\"]+)\1")
DEMO_ALLOWLIST = {
    "TUTORIAL.md", "files/packs/tmp4-r40250.pack", "linux-port/PLAYTEST.md",
    "linux-port/RUNTIME.md", "linux-port/docker/README.md",
    "linux-port/docker/mariadb/initdb.d/10-import-dumps.sh",
}
PUBLISHED_DEMO_PASSWORD = "123" + "456789"
DEMO_PASSWORD = re.compile(
    rf"(?i)(?:password.{{0,40}}{PUBLISHED_DEMO_PASSWORD}|{PUBLISHED_DEMO_PASSWORD}.{{0,40}}password|PACK_OLD_DB_PASS=[\"']{PUBLISHED_DEMO_PASSWORD})"
)
PLACEHOLDERS = re.compile(
    r"^(?:[\"']?\$[{(]|<[^>]+>|\[[^]]+]|REPLACE_ME|CHANGE_ME|generated|unit-|public-ci-placeholder$|placeholder$|\(generated)",
    re.I,
)


def path_violations(path: str) -> list[str]:
    normalized = path.replace("\\", "/")
    violations = [f"dangerous tracked path: {path}" for pattern in DANGEROUS_PATHS if pattern.search(normalized)]
    if normalized.endswith("/.env.example") or normalized == ".env.example":
        return []
    return violations


def text_violations(path: str, text: str) -> list[str]:
    violations: list[str] = []
    for marker in PRIVATE_KEY.finditer(text):
        violations.append(f"{path}: private key material at offset {marker.start()}")
    for pattern in HIGH_CONFIDENCE_TOKENS:
        for marker in pattern.finditer(text):
            violations.append(f"{path}: high-confidence credential at offset {marker.start()}")
    for marker in FIXTURE_LITERAL.finditer(text):
        value = marker.group(2)
        if not PLACEHOLDERS.match(value):
            violations.append(f"{path}: literal fixture password at offset {marker.start()}")
    for marker in ASSIGNMENT.finditer(text):
        value = marker.group(2).strip("\"'")
        if not value or PLACEHOLDERS.match(value) or value.startswith(("$", "${", "$(")):
            continue
        violations.append(f"{path}: secret-bearing assignment has a literal value at offset {marker.start()}")
    for marker in STRUCTURED_SECRET.finditer(text):
        value = marker.group(3)
        if not PLACEHOLDERS.match(value):
            violations.append(f"{path}: structured secret field has a literal value at offset {marker.start()}")
    if DEMO_PASSWORD.search(text) and path not in DEMO_ALLOWLIST:
        violations.append(f"{path}: published demo password outside its path-scoped documented allowance")
    return violations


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
    result = subprocess.run(
        ["git", "show", f":{relative}"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return result.stdout


def scan(root: Path = ROOT, *, source: str = "index") -> list[str]:
    if source not in {"index", "worktree"}:
        raise ValueError(f"unsupported scan source: {source}")
    violations: list[str] = []
    for relative in index_paths(root):
        violations.extend(path_violations(relative))
        try:
            data = (
                index_blob(root, relative)
                if source == "index"
                else (root / relative).read_bytes()
            )
        except (OSError, subprocess.CalledProcessError) as error:
            violations.append(f"{relative}: cannot read {source} file: {type(error).__name__}")
            continue
        if b"\0" in data[:8192]:
            continue
        violations.extend(text_violations(relative, data.decode("utf-8", errors="replace")))
    required_ignored = (
        "agent-harness/runs/probe/secrets.json",
        "linux-port/reference-harness/runs/probe/trace.jsonl",
        "linux-port/docker/.agent-private/fixture.json",
        "linux-port/docker/agent-mcp/.fixture-credentials.json",
        "linux-port/docker/agent-mcp/live.trace.jsonl",
    )
    process = subprocess.run(
        ["git", "check-ignore", "--stdin"], cwd=root, input="\n".join(required_ignored) + "\n",
        text=True, capture_output=True, check=False,
    )
    ignored = set(process.stdout.splitlines())
    for path in required_ignored:
        if path not in ignored:
            violations.append(f"generated artifact is not ignored: {path}")
    return sorted(set(violations))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worktree", action="store_true", help="scan tracked working-tree files instead of index blobs")
    args = parser.parse_args(argv)
    try:
        violations = scan(source="worktree" if args.worktree else "index")
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"public-tree-secret-check: {error}", file=sys.stderr)
        return 1
    if violations:
        for violation in violations:
            print(f"public-tree-secret-check: {violation}", file=sys.stderr)
        return 1
    print("public-tree-secret-check: clean")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
