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


def test_data_deleted_in_a_later_commit_is_still_found(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    commit(tmp_path, "keep.md", "ok\n")
    commit(tmp_path, "export.md", "call +33" + "612345678\n")
    (tmp_path / "export.md").unlink()
    commit(tmp_path, "keep.md", "still ok\n")
    (finding,) = no_real_data.scan(str(tmp_path), "HEAD")
    assert finding.startswith("blob ")


def test_commit_messages_and_the_index_are_scanned(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    commit(tmp_path, "a.md", "ok\n")
    (tmp_path / "staged.md").write_text("call +33" + "612345678\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "staged.md"], check=True)
    assert no_real_data.scan(str(tmp_path), "HEAD") == []
    assert no_real_data.scan(str(tmp_path), "HEAD", index=True, show_paths=True) == [
        "staged.md: line 1: phone number"
    ]
