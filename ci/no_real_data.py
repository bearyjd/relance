"""Fail on anything that looks like real personal data in git (invariant 7).

Standalone on purpose: guard.yml runs the copy from the base branch against the
files of a pull request, which it reads as data and never executes.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import PurePosixPath

E164 = re.compile(r"(?<![\w+])\+[1-9](?:[ ().-]{0,2}\d){7,14}(?!\d)")
NANP = re.compile(r"(?<![\w.+-])\(?[2-9]\d{2}\)?[-. ]\d{3}[-. ]\d{4}(?![\w-])")
# Ranges reserved for fiction: North America 555-01xx and Ofcom's 07700 900xxx.
FICTIONAL = re.compile(r"(?:1?\d{3}55501\d{2}|447700900\d{3})")


def bad_path(path: str) -> str | None:
    parts = PurePosixPath(path).parts
    name = parts[-1]
    if name == ".env" or (name.startswith(".env.") and name != ".env.example"):
        return "environment file"
    if parts[0] == "data":
        return "file under data/"
    if "msg-cache" in parts or name == "accounts.json":
        return "signal-cli data"
    if any(a == "signal-cli" and b == "data" for a, b in zip(parts, parts[1:], strict=False)):
        return "signal-cli data directory"
    return None


def phone_numbers(text: str) -> Iterator[tuple[int, str]]:
    for number, line in enumerate(text.splitlines(), start=1):
        for pattern in (E164, NANP):
            for match in pattern.finditer(line):
                if not FICTIONAL.fullmatch(re.sub(r"\D", "", match.group())):
                    yield number, match.group()


def findings(path: str, content: bytes) -> list[str]:
    problem = bad_path(path)
    out = [f"{path}: {problem}"] if problem else []
    text = content.decode("utf-8", errors="ignore")
    for line, value in phone_numbers(text):
        # Only the last two digits are printed: CI logs are public.
        out.append(f"{path}:{line}: phone number ending {value[-2:]}")
    return out


def git(repo: str, *args: str) -> bytes:
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True).stdout


def scan(repo: str, ref: str) -> list[str]:
    out: list[str] = []
    for entry in git(repo, "ls-tree", "-r", "-z", ref).split(b"\0"):
        if not entry:
            continue
        meta, raw_path = entry.split(b"\t", 1)
        _mode, kind, sha = meta.split()
        if kind != b"blob":
            continue
        content = git(repo, "cat-file", "blob", sha.decode())
        out.extend(findings(raw_path.decode("utf-8", errors="replace"), content))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--ref", default="HEAD")
    args = parser.parse_args(argv)
    problems = scan(args.repo, args.ref)
    for problem in problems:
        print(problem)
    print(f"no-real-data: {len(problems)} finding(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
