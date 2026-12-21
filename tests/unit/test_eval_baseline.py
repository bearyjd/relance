import json
import subprocess
import sys
from pathlib import Path

import pytest

from relance.extraction.eval_cli import compare
from relance.extraction.evaluation import Candidate, match

ROOT = Path(__file__).resolve().parents[2]


def test_match_prefers_larger_overlap_and_never_reuses_labels() -> None:
    proposals = [Candidate("ask", frozenset({"m1"})), Candidate("ask", frozenset({"m1", "m2"}))]
    labels = [Candidate("ask", frozenset({"m1", "m2"})), Candidate("question", frozenset({"m1"}))]
    assert match(proposals, labels) == [(1, 0)]


def test_matching_uses_an_alternative_to_keep_both_valid_pairs() -> None:
    proposals = [
        Candidate("ask", frozenset({"m1", "m2", "m3"})),
        Candidate("ask", frozenset({"m1"})),
    ]
    labels = [Candidate("ask", frozenset({"m1", "m2"})), Candidate("ask", frozenset({"m3"}))]
    assert match(proposals, labels) == [(0, 1), (1, 0)]


def test_comparison_covers_metrics_and_safety_counts() -> None:
    baseline = {"items": {"ask": {"precision": 0.8, "recall": 0.8}}, "false_close_rate": 0.02}
    measured = {"items": {"ask": {"precision": 0.8, "recall": 0.7}}, "false_close_rate": 0.03}
    assert compare(baseline, baseline) == []
    improved = {"items": {"ask": {"precision": 0.9, "recall": 0.9}}, "false_close_rate": 0.01}
    assert compare(improved, baseline) == []
    precision_regression = {
        "items": {"ask": {"precision": 0.7, "recall": 0.8}},
        "false_close_rate": 0.02,
    }
    assert compare(precision_regression, baseline) == ["items.ask.precision"]
    assert set(compare(measured, baseline)) == {"items.ask.recall", "false_close_rate"}
    with pytest.raises(ValueError, match="exactly the current metric set"):
        compare(measured, {})


def test_workflow_command_writes_report_and_fails_a_regression(tmp_path: Path) -> None:
    original = ROOT / "eval/synthetic/corpus.jsonl"
    corpus = tmp_path / "corpus.jsonl"
    report = tmp_path / "report.json"
    lines = original.read_text().splitlines()
    altered = json.loads(lines[0])
    altered["expected"]["items"].append(
        {"kind": "commitment", "who": "p1", "sources": [altered["messages"][0]["mid"]]}
    )
    corpus.write_text("\n".join([json.dumps(altered), *lines[1:]]) + "\n")
    cmd = [
        sys.executable,
        "scripts/eval.py",
        "--baseline",
        "eval/baseline.json",
        "--report",
        str(report),
    ]
    passing = subprocess.run(cmd, cwd=ROOT, capture_output=True, timeout=15, check=False)
    assert passing.returncode == 0
    assert json.loads(report.read_text())["segments"] == 400
    failing = subprocess.run(
        [*cmd, "--corpus", str(corpus)], cwd=ROOT, capture_output=True, timeout=15, check=False
    )
    assert failing.returncode == 1
    result = json.loads(report.read_text())
    assert "items.commitment.recall" in result["regressions"]
    assert set(result) == {"provider", "segments", "metrics", "regressions"}
    assert result["provider"] == "fake"
    assert result["segments"] == 400
    nominal = json.loads((ROOT / "eval/baseline.json").read_text())
    commitment_count = nominal["corpus"]["item_labels"]["commitment"]
    combined = commitment_count + nominal["corpus"]["item_labels"]["ask"]
    nominal["corpus"]["item_labels"]["commitment"] += 1
    nominal["items"]["commitment"]["recall"] = commitment_count / (commitment_count + 1)
    nominal["ask_commitment"]["recall"] = combined / (combined + 1)
    assert result["metrics"] == nominal
    assert set(result["regressions"]) == {"items.commitment.recall", "ask_commitment.recall"}


def test_eval_report_contains_only_expected_aggregate_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from relance.extraction.eval_cli import main

    report = tmp_path / "fixture-report.json"
    baseline = tmp_path / "fixture-baseline.json"
    thresholds = json.loads((ROOT / "eval/baseline.json").read_text())
    thresholds["items"]["ask"]["precision"] -= 0.01
    baseline.write_text(json.dumps(thresholds))
    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(
        sys,
        "argv",
        ["relance-eval", "--baseline", str(baseline), "--report", str(report)],
    )
    assert main() == 0
    result = json.loads(report.read_text())
    assert set(result) == {"provider", "segments", "metrics", "regressions"}
    assert result["regressions"] == []
    assert result["metrics"] == json.loads((ROOT / "eval/baseline.json").read_text())


def test_bad_corpus_fails_without_printing_fixture_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from relance.extraction.eval_cli import main

    corpus = tmp_path / "invalid.jsonl"
    report = tmp_path / "fixture-report.json"
    corpus.write_text('{"unrecognized": "synthetic private input marker"}\n')
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "relance-eval",
            "--baseline",
            str(ROOT / "eval/baseline.json"),
            "--corpus",
            str(corpus),
            "--report",
            str(report),
        ],
    )
    assert main() == 2
    assert not report.exists()
    output = capsys.readouterr()
    assert "could not validate" in output.err
    assert "synthetic private input marker" not in output.err + output.out
