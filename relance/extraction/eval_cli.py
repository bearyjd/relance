"""Score the synthetic corpus and enforce the committed offline baseline."""

import argparse
import asyncio
import json
import math
import sys
from pathlib import Path

from pydantic import TypeAdapter

from ci.guard import LOWER_IS_BETTER, numbers
from relance.extraction.evaluation import Segment, evaluate
from relance.extraction.fake import FakeLLM
from relance.extraction.pipeline import ExtractionPipeline
from relance.json_wire import decode_wire


def compare(metrics: dict[str, object], baseline: object) -> list[str]:
    current = numbers(metrics)
    thresholds = numbers(baseline)
    if current.keys() != thresholds.keys():
        raise ValueError("The baseline must cover exactly the current metric set")
    failures = []
    for path, floor in thresholds.items():
        label = ".".join(path)
        got = current[path]
        if not math.isfinite(floor) or not math.isfinite(got):
            raise ValueError("Evaluation metrics must be finite")
        lower = any(word in label.lower() for word in LOWER_IS_BETTER)
        if got > floor if lower else got < floor:
            failures.append(label)
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--corpus", type=Path, default=Path("eval/synthetic/corpus.jsonl"))
    parser.add_argument("--report", type=Path, default=Path("eval/report.json"))
    args = parser.parse_args()
    try:
        lines = args.corpus.read_bytes().splitlines()
        validator = TypeAdapter(Segment)
        segments = [validator.validate_python(decode_wire(line), strict=True) for line in lines]
        metrics = asyncio.run(evaluate(ExtractionPipeline(FakeLLM()), segments))
        baseline = decode_wire(args.baseline.read_bytes())
        failures = compare(metrics, baseline)
        report = {
            "provider": "fake",
            "segments": len(segments),
            "metrics": metrics,
            "regressions": failures,
        }
        text = json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n"
        args.report.write_text(text, encoding="utf-8")
    except (OSError, KeyError, TypeError, ValueError, RecursionError):
        print(
            "Evaluation could not validate the corpus, baseline, or provider output",
            file=sys.stderr,
        )
        return 2
    print(text, end="")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
