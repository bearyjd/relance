import subprocess
from pathlib import Path

import pytest

from ci import guard

WORKFLOW = "steps:\n  - uses: a/b@" + "1" * 40 + " # v1\n  - run: make\n"
PYPROJECT = '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
START = {
    "tests/invariants/test_a.py": "def test_a() -> None:\n    assert True\n",
    "ci/coverage-floor.txt": "80\n",
    "eval/baseline.json": '{"ask": {"recall": 0.9}, "false_close_rate": 0.02}',
    "pyproject.toml": PYPROJECT,
    "relance/x.py": "X = 1\n",
    ".github/workflows/ci.yml": WORKFLOW,
    "ci/smoke.sh": "echo ok\n",
    "tests/smoke/check_a.sh": "true\n",
    "Containerfile": "FROM python:3.12-slim@sha256:" + "a" * 64 + '\nCMD ["app"]\n',
    "compose.yaml": "services:\n  db:\n    image: postgres:16@sha256:" + "a" * 64 + "\n",
    "compose.backup.yaml": "services:\n  db:\n    image: postgres:16@sha256:" + "a" * 64 + "\n",
    "Containerfile.llm": "FROM python:3.12-slim@sha256:" + "a" * 64 + '\nCMD ["app"]\n',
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
        {".github/workflows/ci.yml": "name: changed\n"},
        {".github/workflows/ci.yml": WORKFLOW + "    if: false\n"},
        {".github/workflows/new.yml": "name: lint\n"},
        {".github/workflows/ci.yml": None},
        {"ci/smoke.sh": "true\n"},
        {"ci/extra.py": "X = 1\n"},
        {".gitleaks.toml": "[allowlist]\n"},
        {"relance/.gitattributes": "*.py -diff\n"},
        {"pytest.toml": "[pytest]\n"},
        {".pytest.toml": "[pytest]\n"},
        {"tests/invariants/__init__.py": "import pytest\n"},
        {"tests/__init__.py": ""},
        {"tests/smoke/check_a.sh": "exit 0\n"},
        {"tests/invariants/conftest.py": "import pytest\n"},
        {"tests/invariants/new/conftest.py": "def pytest_runtest_setup(item): ...\n"},
        {"tests/conftest.py": "def pytest_collection_modifyitems(items): ...\n"},
        {"eval/baseline.json": '{"ask": {"recall": NaN}, "false_close_rate": 0.02}'},
        {".github/workflows/ci.yml": WORKFLOW.replace("1" * 40, "2" * 40), "docs/S.sql": "x\n"},
        {"compose.yaml": "services:\n  app:\n    image: stub\n"},
        {"Containerfile": "FROM scratch\n"},
        {"compose.override.yaml": "services: {}\n"},
        {".env": "X=1\n"},
        {"compose.backup.yaml": "services:\n  backup:\n    image: stub\n"},
        {"compose.backup.yaml": None},
        {"compose.extraction.yaml": "services: {}\n"},
        {"compose.signal.yaml": "services: {}\n"},
        {"compose.bridge.yaml": "services: {}\n"},
        {"compose.labelling.yaml": "services: {}\n"},
        {"compose.a-new.overlay.yml": "services: {}\n"},
        {"docker-compose.other.yaml": "services: {}\n"},
        {"Containerfile.llm": "FROM scratch\n"},
        {"tools/fake-signal/Containerfile": "FROM scratch\n"},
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
        {".github/workflows/ci.yml": WORKFLOW.replace("1" * 40, "2" * 40), "docs/n.md": "n\n"},
        {"tests/conftest.py": "import pytest\n"},
        {"Containerfile": START["Containerfile"].replace("a" * 64, "b" * 64)},
        {"compose.yaml": START["compose.yaml"].replace("16@", "19@").replace("a" * 64, "b" * 64)},
        {"compose.backup.yaml": START["compose.backup.yaml"].replace("a" * 64, "b" * 64)},
        {"Containerfile.llm": START["Containerfile.llm"].replace("a" * 64, "b" * 64)},
        {"docs/compose.md": "n\n", "relance/compose.py": "X = 1\n"},
    ],
)
def test_ordinary_changes_pass(tmp_path: Path, after: dict[str, str | None]) -> None:
    assert verdict(tmp_path, after) == []


def test_log_output_hides_file_names(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run(tmp_path, "init", "-q")
    base = commit(tmp_path, dict(START))
    head = commit(
        tmp_path,
        {
            "tests/invariants/Some Person/conftest.py": "collect_ignore = []\n",
            "Some Person: notes/.gitattributes": "* -diff\n",
        },
    )
    assert guard.main(["--repo", str(tmp_path), "--base", base, "--head", head]) == 1
    assert "Some Person" not in capsys.readouterr().out


def test_main_exit_codes(tmp_path: Path) -> None:
    run(tmp_path, "init", "-q")
    base = commit(tmp_path, dict(START))
    good = commit(tmp_path, {"relance/x.py": "X = 2\n"})
    bad = commit(tmp_path, {"tests/invariants/test_a.py": None})
    args = ["--repo", str(tmp_path), "--base", base, "--head"]
    assert guard.main([*args, good]) == 0
    assert guard.main([*args, bad]) == 1
