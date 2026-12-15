import subprocess
from pathlib import Path

from ci import no_real_data


def commit(repo: Path, name: str, text: str) -> None:
    (repo / name).write_text(text)
    for args in (["add", "-A"], ["commit", "-qm", "c"]):
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.invalid",
                *args,
            ],
            check=True,
        )


def test_exit_code_follows_the_committed_tree(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    commit(tmp_path, "a.md", "nothing here\n")
    assert no_real_data.main(["--repo", str(tmp_path)]) == 0
    commit(tmp_path, "b.md", "call +33" + "612345678\n")
    assert no_real_data.main(["--repo", str(tmp_path)]) == 1
