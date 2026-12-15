"""Fail on anything that looks like real personal data in git (invariant 7).

Scans every version of every file a set of commits introduces, so that data which
was committed and then deleted is still caught, plus the commit messages.
It is a backstop based on patterns, not a proof that a file is clean.

Standalone on purpose: guard.yml runs the copy from the base branch against the
commits of a pull request, which it reads as data and never executes.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator
from pathlib import PurePosixPath

PHONES = (
    # International, with the plus sign.
    re.compile(r"(?<!\+)\+[1-9](?:[ ().-]{0,2}\d){7,14}(?!\d)"),
    # North American, formatted or not.
    re.compile(r"(?<![\w.+-])\(?[2-9]\d{2}\)?[-. ]\d{3}[-. ]\d{4}(?![\w-])"),
    re.compile(r"(?<![\w.+-])[2-9]\d{2}[2-9]\d{6}(?![\w-])"),
    # Domestic numbers with a leading zero, as written in much of Europe.
    re.compile(r"(?<![\w.+-])0[1-9](?:[ .-]\d{2}){4}(?![\w-])"),
    re.compile(r"(?<![\w.+-])0[1-9]\d{8,9}(?![\w-])"),
)
# Ranges reserved for fiction: North America 555-01xx and Ofcom's 07700 900xxx.
FICTIONAL = re.compile(r"(?:1?\d{3}55501\d{2}|(?:44|0)7700900\d{3})")
ARCHIVES = {".7z", ".age", ".bz2", ".db", ".gz", ".sqlite", ".sqlite3", ".tar", ".xz", ".zip"}
ASSETS = {".ico", ".png", ".woff2"}
ASSET_DIR = "relance/web/static/"
SECRET_KEY = re.compile(r"PASSWORD|TOKEN|SECRET|KEY", re.IGNORECASE)


def bad_path(path: str) -> str | None:
    parts = PurePosixPath(path).parts
    name = parts[-1]
    if name == ".env" or (name.startswith(".env.") and path != ".env.example"):
        return "environment file"
    if parts[0] == "data":
        return "file under data/"
    if "msg-cache" in parts or name in {"accounts.json", "account.db"}:
        return "signal-cli data"
    if any(a == "signal-cli" and b == "data" for a, b in zip(parts, parts[1:], strict=False)):
        return "signal-cli data directory"
    if PurePosixPath(name).suffix.lower() in ARCHIVES:
        return "database or archive"
    return None


def phone_numbers(text: str) -> Iterator[tuple[int, str]]:
    for number, line in enumerate(text.splitlines(), start=1):
        for pattern in PHONES:
            for match in pattern.finditer(line):
                if not FICTIONAL.fullmatch(re.sub(r"\D", "", match.group())):
                    yield number, match.group()


def findings(path: str, content: bytes) -> list[str]:
    """Problems with one file. Neither the path nor the matched text is repeated."""
    out = []
    problem = bad_path(path)
    if problem:
        out.append(problem)
    if any(phone_numbers(path)):
        out.append("phone number in the file name")
    if content.startswith(b"SQLite format 3\0"):
        out.append("database")
    asset = path.startswith(ASSET_DIR) and PurePosixPath(path).suffix.lower() in ASSETS
    if b"\0" in content and not asset:
        out.append("binary or UTF-16 file")
    text = content.decode("utf-8", errors="ignore")
    out.extend(f"line {line}: phone number" for line, _ in phone_numbers(text))
    if path == ".env.example":
        for line in text.splitlines():
            key, _, value = line.partition("=")
            if SECRET_KEY.search(key) and value.strip() and not line.startswith("#"):
                out.append("a secret in .env.example has a value")
    return out


def git(repo: str, *args: str) -> bytes:
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True).stdout


def introduced(repo: str, revs: str) -> Iterable[tuple[str, str]]:
    """Every (path, blob) that any commit in `revs` adds or changes."""
    raw = git(repo, "log", "-m", "--no-renames", "--raw", "--no-abbrev", "-z", "--format=", revs)
    fields = [f for f in raw.split(b"\0") if f.strip()]
    seen = set()
    for meta, path in zip(fields[0::2], fields[1::2], strict=True):
        _, mode, _, sha, _ = meta.strip().split()
        if sha.strip(b"0") and mode != b"160000":
            seen.add((path.decode("utf-8", errors="replace"), sha.decode()))
    return sorted(seen)


def staged(repo: str) -> Iterable[tuple[str, str]]:
    for entry in git(repo, "ls-files", "-s", "-z").split(b"\0"):
        if entry:
            meta, path = entry.split(b"\t", 1)
            mode, sha, _ = meta.split()
            if mode != b"160000":
                yield path.decode("utf-8", errors="replace"), sha.decode()


def scan(repo: str, revs: str, index: bool = False, show_paths: bool = False) -> list[str]:
    files = set(introduced(repo, revs))
    if index:
        files.update(staged(repo))
    out = []
    for path, sha in sorted(files):
        for problem in findings(path, git(repo, "cat-file", "blob", sha)):
            # CI logs are public: identify the file by its blob, not its name.
            where = path if show_paths else f"blob {sha[:12]}"
            out.append(f"{where}: {problem}")
    messages = git(repo, "log", "--format=%B", revs).decode("utf-8", errors="ignore")
    out.extend("phone number in a commit message" for _ in phone_numbers(messages))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--revs", default="HEAD", help="commits to scan, as for git log")
    parser.add_argument("--staged", action="store_true", help="also scan the index")
    parser.add_argument("--show-paths", action="store_true", help="local use only")
    args = parser.parse_args(argv)
    problems = scan(args.repo, args.revs, args.staged, args.show_paths)
    for problem in problems:
        print(problem)
    print(f"no-real-data: {len(problems)} finding(s)")
    if problems:
        print("Locate a file locally with: python ci/no_real_data.py --show-paths")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
