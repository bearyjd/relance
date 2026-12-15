import subprocess
from pathlib import Path

import pytest

from ci import guard

PYPROJECT = '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
START = {
    "tests/invariants/test_a.py": "def test_a() -> None:\n    assert True\n",
    "ci/coverage-floor.txt": "80\n",
    "eval/baseline.json": '{"ask": {"recall": 0.9}, "false_close_rate": 0.02}',
    "pyproject.toml": PYPROJECT,
    "relance/x.py": "X = 1\n",
    ".github/workflows/ci.yml": "name: ci\n",
}


def run(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(repo: Path, files: dict[str, str | None]) -> str:
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    run(repo, "add", "-A")
    run(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "c")
    return run(repo, "rev-parse", "HEAD")


def verdict(tmp_path: Path, after: dict[str, str | None]) -> list[str]:
    run(tmp_path, "init", "-q")
    base = commit(tmp_path, dict(START))
    return guard.check(str(tmp_path), base, commit(tmp_path, after))


@pytest.mark.parametrize(
    "after",
    [
        {"tests/invariants/test_a.py": None},
        {"tests/invariants/test_a.py": "def test_a() -> None:\n    return\n    assert True\n"},
        {"tests/invariants/test_b.py": "import pytest\n\n@pytest.mark.xfail\ndef test_b(): ...\n"},
        {"conftest.py": "collect_ignore = ['tests/invariants']\n"},
        {"ci/coverage-floor.txt": "79\n"},
        {"ci/coverage-floor.txt": None},
        {"eval/baseline.json": '{"ask": {"recall": 0.8}, "false_close_rate": 0.02}'},
        {"eval/baseline.json": '{"ask": {"recall": 0.9}, "false_close_rate": 0.5}'},
        {"eval/baseline.json": None},
        {"pytest.ini": "[pytest]\n"},
        {"pyproject.toml": PYPROJECT + 'addopts = "--deselect tests/invariants"\n'},
        {".github/workflows/ci.yml": "name: changed\n", "relance/x.py": "X = 2\n"},
    ],
)
def test_weakening_is_refused(tmp_path: Path, after: dict[str, str | None]) -> None:
    assert verdict(tmp_path, after)


@pytest.mark.parametrize(
    "after",
    [
        {"tests/invariants/test_b.py": "def test_b() -> None:\n    assert True\n"},
        {"relance/x.py": "X = 2\n"},
        {"ci/coverage-floor.txt": "85\n"},
        {".github/workflows/ci.yml": "name: changed\n", "docs/n.md": "note\n"},
    ],
)
def test_ordinary_changes_pass(tmp_path: Path, after: dict[str, str | None]) -> None:
    assert verdict(tmp_path, after) == []


def test_main_exit_codes(tmp_path: Path) -> None:
    run(tmp_path, "init", "-q")
    base = commit(tmp_path, dict(START))
    good = commit(tmp_path, {"relance/x.py": "X = 2\n"})
    bad = commit(tmp_path, {"tests/invariants/test_a.py": None})
    args = ["--repo", str(tmp_path), "--base", base, "--head"]
    assert guard.main([*args, good]) == 0
    assert guard.main([*args, bad]) == 1
