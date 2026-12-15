"""Refuse pull requests that weaken the gates.

guard.yml runs the base branch's copy of this file. The pull request is only read
through git objects; nothing from it is executed.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
from typing import Any

INVARIANTS = "tests/invariants/"
WORKFLOWS = ".github/workflows/"
FLOOR = "ci/coverage-floor.txt"
BASELINE = "eval/baseline.json"
DISABLERS = re.compile(
    r"skip|xfail|__test__|collect_ignore|pytest_collection_modifyitems|pytest_ignore_collect"
)
OVERRIDE_CONFIGS = {"pytest.ini", ".pytest.ini", "tox.ini", "setup.cfg", ".coveragerc"}
PYTEST_KEYS = (
    "addopts",
    "testpaths",
    "python_files",
    "python_classes",
    "python_functions",
    "norecursedirs",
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


def is_code(path: str) -> bool:
    return not (path.startswith((".github/", "docs/")) or path.endswith(".md"))


def check_invariants(repo: str, head: str, changed: list[tuple[str, str]]) -> list[str]:
    out = []
    for status, path in changed:
        if path.startswith(INVARIANTS) and status != "A":
            out.append(f"{path}: existing invariant files are immutable; add a new file instead")
            continue
        watched = path.startswith(INVARIANTS) or path.split("/")[-1] == "conftest.py"
        if watched and status != "D" and DISABLERS.search(show(repo, head, path) or ""):
            out.append(f"{path}: contains a way to skip, xfail or deselect tests")
    return out


def check_floor(repo: str, base: str, head: str) -> list[str]:
    old = show(repo, base, FLOOR)
    if old is None:
        return []
    new = show(repo, head, FLOOR)
    try:
        if new is not None and float(new) >= float(old):
            return []
    except ValueError:
        pass
    return [f"{FLOOR}: the coverage floor may not be removed or lowered"]


def numbers(value: Any, prefix: str = "") -> dict[str, float]:
    if isinstance(value, dict):
        out: dict[str, float] = {}
        for key, item in value.items():
            out.update(numbers(item, f"{prefix}.{key}" if prefix else str(key)))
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
    for key, value in numbers(json.loads(old)).items():
        got = current.get(key)
        lower = any(word in key.lower() for word in LOWER_IS_BETTER)
        if got is None or (got > value if lower else got < value):
            out.append(f"{BASELINE}: {key} got worse or disappeared")
    return out


def test_config(text: str | None) -> tuple[dict[str, Any], dict[str, Any]]:
    tool = tomllib.loads(text or "").get("tool", {})
    pytest = tool.get("pytest", {}).get("ini_options", {})
    return {k: pytest.get(k) for k in PYTEST_KEYS}, tool.get("coverage", {})


def check_config(repo: str, base: str, head: str, changed: list[tuple[str, str]]) -> list[str]:
    out = [
        f"{path}: a config file that can override the test settings"
        for status, path in changed
        if status != "D" and path.split("/")[-1] in OVERRIDE_CONFIGS
    ]
    old = show(repo, base, "pyproject.toml")
    if old is not None and test_config(old) != test_config(show(repo, head, "pyproject.toml")):
        out.append("pyproject.toml: test selection or coverage settings changed")
    return out


def check_workflows(changed: list[tuple[str, str]]) -> list[str]:
    paths = [path for _, path in changed]
    if any(p.startswith(WORKFLOWS) for p in paths) and any(is_code(p) for p in paths):
        return ["workflow changes must be in their own pull request"]
    return []


def check(repo: str, base: str, head: str) -> list[str]:
    changed = changes(repo, base, head)
    return [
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
    args = parser.parse_args(argv)
    problems = check(args.repo, args.base, args.head)
    for problem in problems:
        print(problem)
    print(f"guard: {len(problems)} finding(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
