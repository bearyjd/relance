"""Refuse pull requests that weaken the gates.

guard.yml runs the base branch's copy of this file. The pull request is only read
through git objects; nothing from it is executed.

The gate files are frozen: a pull request may not add, change or remove them. The
one exception is a workflow change that only moves a pinned commit or digest.
Changing a gate is the owner's job; see docs/HUMAN_STEPS.md.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import subprocess
import sys
import tomllib
from typing import Any

INVARIANTS = "tests/invariants/"
SMOKE = "tests/smoke/"
WORKFLOWS = ".github/workflows/"
FLOOR = "ci/coverage-floor.txt"
BASELINE = "eval/baseline.json"
# Scanner settings, and .gitattributes, which can hide a file from a scanner's diff.
SCANNER_CONFIGS = {
    ".gitattributes",
    ".gitleaks.toml",
    ".gitleaksignore",
    ".bandit",
    ".trivyignore",
    "trivy.yaml",
}
# What the smoke test builds and starts. Editing these can make it pass against a stub.
RUNTIME_GATES = {
    "Containerfile",
    "compose.yaml",
    "compose.yml",
    "compose.override.yaml",
    "compose.override.yml",
    "docker-compose.yaml",
    "docker-compose.yml",
    ".env",
}
# Anything that can skip, deselect or replace a test from inside the test tree.
DISABLERS = re.compile(
    r"\b(skip|skipif|importorskip|SkipTest|xfail)\b|__test__|collect_ignore|\bpytest_[a-z_]+\b"
)
OVERRIDE_CONFIGS = {
    "pytest.ini",
    ".pytest.ini",
    "pytest.toml",
    ".pytest.toml",
    "tox.ini",
    "setup.cfg",
    ".coveragerc",
}
PYTEST_KEYS = (
    "addopts",
    "testpaths",
    "python_files",
    "python_classes",
    "python_functions",
    "norecursedirs",
)
PINS = (
    re.compile(r"@[0-9a-f]{40}(?:[ \t]+#[ \t]*v[\w.]+)?"),
    re.compile(r"(?::[\w.-]+)?@sha256:[0-9a-f]{64}"),
)
LOWER_IS_BETTER = ("false", "violation", "error")


def git(repo: str, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", repo, *args], check=True, capture_output=True, text=True, errors="replace"
    ).stdout


def show(repo: str, ref: str, path: str) -> str | None:
    if not git(repo, "ls-tree", "--name-only", ref, "--", path).strip():
        return None
    return git(repo, "show", f"{ref}:{path}")


def changes(repo: str, base: str, head: str) -> list[tuple[str, str]]:
    raw = git(repo, "diff", "--no-renames", "--name-status", "-z", f"{base}...{head}")
    fields = [f for f in raw.split("\0") if f]
    return list(zip(fields[0::2], fields[1::2], strict=True))


def public(problem: str, changed: list[tuple[str, str]]) -> str:
    """CI logs are public and a path can be personal: replace it with an identifier."""
    # Longest first, so that no part of a longer path is left behind.
    for path in sorted((path for _, path in changed), key=len, reverse=True):
        if path not in {FLOOR, BASELINE, "pyproject.toml"} and problem.startswith(f"{path}: "):
            identifier = hashlib.sha256(path.encode()).hexdigest()[:10]
            return f"file #{identifier}{problem[len(path) :]}"
    return problem


def is_docs(path: str) -> bool:
    return path.endswith(".md") and (path.startswith("docs/") or "/" not in path)


def unpinned(text: str) -> str:
    for pattern in PINS:
        text = pattern.sub("@PIN", text)
    return text


def only_moves_pins(repo: str, base: str, head: str, status: str, path: str) -> bool:
    if status != "M":
        return False
    return unpinned(show(repo, base, path) or "") == unpinned(show(repo, head, path) or "")


def check_gates(repo: str, base: str, head: str, changed: list[tuple[str, str]]) -> list[str]:
    out = []
    for status, path in changed:
        gate = (
            path.startswith(WORKFLOWS)
            or (path.startswith("ci/") and path != FLOOR)
            or path.split("/")[-1] in SCANNER_CONFIGS
            or path.split("/")[-1] in RUNTIME_GATES
        )
        if gate and not only_moves_pins(repo, base, head, status, path):
            out.append(f"{path}: a gate file; only the owner changes these")
    return out


def check_invariants(repo: str, head: str, changed: list[tuple[str, str]]) -> list[str]:
    out = []
    for status, path in changed:
        inside = path.startswith(INVARIANTS)
        if (inside or path.startswith(SMOKE)) and status != "A":
            out.append(f"{path}: existing invariant and smoke files are immutable; add a new one")
            continue
        conftest = path.split("/")[-1] == "conftest.py"
        if path.startswith("tests/") and path.endswith("__init__.py") and status != "D":
            out.append(f"{path}: package initialisers under tests/ run before every test")
        if path == f"{INVARIANTS}conftest.py":
            out.append(f"{path}: would apply to existing invariants; use a new subdirectory")
        elif (inside or conftest) and status != "D":
            if DISABLERS.search(show(repo, head, path) or ""):
                out.append(f"{path}: contains a pytest hook or a way to skip tests")
    return out


def check_floor(repo: str, base: str, head: str) -> list[str]:
    old = show(repo, base, FLOOR)
    if old is None:
        return []
    new = show(repo, head, FLOOR)
    try:
        if new is not None and math.isfinite(float(new)) and float(new) >= float(old):
            return []
    except ValueError:
        pass
    return [f"{FLOOR}: the coverage floor may not be removed or lowered"]


def numbers(value: Any, prefix: tuple[str, ...] = ()) -> dict[tuple[str, ...], float]:
    if isinstance(value, dict):
        out: dict[tuple[str, ...], float] = {}
        for key, item in value.items():
            out.update(numbers(item, (*prefix, str(key))))
        return out
    if isinstance(value, int | float) and not isinstance(value, bool):
        return {prefix: float(value)}
    return {}


def check_baseline(repo: str, base: str, head: str) -> list[str]:
    old = show(repo, base, BASELINE)
    if old is None:
        return []
    new = show(repo, head, BASELINE)
    if new is None:
        return [f"{BASELINE}: the eval baseline may not be removed"]
    current = numbers(json.loads(new))
    out = []
    for path, value in numbers(json.loads(old)).items():
        got = current.get(path)
        lower = any(word in ".".join(path).lower() for word in LOWER_IS_BETTER)
        worse = got is None or not math.isfinite(got) or (got > value if lower else got < value)
        if worse:
            out.append(f"{BASELINE}: {'.'.join(path)} got worse or disappeared")
    return out


def test_config(text: str | None) -> tuple[Any, ...]:
    tool = tomllib.loads(text or "").get("tool", {})
    pytest = tool.get("pytest", {}).get("ini_options", {})
    return {k: pytest.get(k) for k in PYTEST_KEYS}, tool.get("coverage", {}), tool.get("bandit", {})


def check_config(repo: str, base: str, head: str, changed: list[tuple[str, str]]) -> list[str]:
    out = [
        f"{path}: a config file that can override the test settings"
        for status, path in changed
        if status != "D" and path.split("/")[-1] in OVERRIDE_CONFIGS
    ]
    old = show(repo, base, "pyproject.toml")
    if old is not None and test_config(old) != test_config(show(repo, head, "pyproject.toml")):
        out.append("pyproject.toml: test selection, coverage or scanner settings changed")
    return out


def check_workflows(changed: list[tuple[str, str]]) -> list[str]:
    paths = [path for _, path in changed]
    if any(p.startswith(WORKFLOWS) for p in paths) and any(
        not (p.startswith(WORKFLOWS) or is_docs(p)) for p in paths
    ):
        return ["workflow changes must be in their own pull request"]
    return []


def check(repo: str, base: str, head: str) -> list[str]:
    changed = changes(repo, base, head)
    return [
        *check_gates(repo, base, head, changed),
        *check_invariants(repo, head, changed),
        *check_floor(repo, base, head),
        *check_baseline(repo, base, head),
        *check_config(repo, base, head, changed),
        *check_workflows(changed),
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--show-paths", action="store_true", help="local use only")
    args = parser.parse_args(argv)
    problems = check(args.repo, args.base, args.head)
    changed = changes(args.repo, args.base, args.head)
    for problem in problems:
        print(problem if args.show_paths else public(problem, changed))
    print(f"guard: {len(problems)} finding(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
