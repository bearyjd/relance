"""P2-01: over the corpus, the simulated model proposes exactly the planted loops."""

import asyncio
import json
from pathlib import Path

from relance.extraction.evaluation import Segment, categories, request_for
from relance.extraction.fake import FakeLLM
from relance.extraction.pipeline import ExtractionPipeline

CORPUS = Path(__file__).parents[2] / "eval" / "synthetic" / "corpus.jsonl"


def test_every_planted_loop_is_proposed_and_no_other() -> None:
    segments: list[Segment] = [json.loads(line) for line in CORPUS.read_text().splitlines()]
    pipeline = ExtractionPipeline(FakeLLM())

    async def run() -> None:
        for segment in segments:
            result = await pipeline.extract(request_for(segment))
            items, knowledge, resolutions = categories(result)
            expected = segment["expected"]
            for found, labels in ((items, expected["items"]), (knowledge, expected["knowledge"])):
                assert sorted((row.category, sorted(row.sources)) for row in found) == sorted(
                    (label["kind"], sorted(label["sources"])) for label in labels
                )
            assert sorted((row.category, sorted(row.sources)) for row in resolutions) == sorted(
                (f"{label['ref']}:{label['outcome']}", sorted(label["sources"]))
                for label in expected["resolutions"]
            )

    asyncio.run(run())
    for tag in ("resolved", "unresolved", "adversarial", "ask", "commitment", "question"):
        assert sum(tag in segment["tags"] for segment in segments) >= 40
