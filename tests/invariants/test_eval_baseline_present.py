from pathlib import Path


def test_extraction_baseline_and_corpus_stay_present() -> None:
    root = Path(__file__).resolve().parents[2]
    for filename in ("eval/baseline.json", "eval/synthetic/corpus.jsonl", "scripts/eval.py"):
        file = root / filename
        assert file.is_file() and file.stat().st_size > 0
