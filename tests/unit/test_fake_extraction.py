"""The provider sees message input only, with expectations checked separately."""

import asyncio
import json
from pathlib import Path
from typing import Any

from relance.extraction.fake import FakeLLM
from relance.extraction.pipeline import ExtractionPipeline
from relance.extraction.provider import ExtractionInput, LLMProvider
from scripts.generate_corpus import SEED, generate

CORPUS = Path(__file__).resolve().parents[2] / "eval" / "synthetic" / "corpus.jsonl"


def test_corpus_matches_generator() -> None:
    segments = list(generate(SEED))
    encoded = "".join(
        json.dumps(segment, sort_keys=True, ensure_ascii=True) + "\n" for segment in segments
    )
    assert encoded.encode() == CORPUS.read_bytes()
    assert len({segment["conversation_id"] for segment in segments}) == 40
    assert len(segments) == 400 and all(len(segment["messages"]) == 8 for segment in segments)
    assert len({message["mid"] for segment in segments for message in segment["messages"]}) == 3200
    assert all(segment["open_items"] for segment in segments if "adversarial" in segment["tags"])
    assert {tag for segment in segments for tag in segment["tags"]} >= {
        "adversarial",
        "resolved",
        "unresolved",
        "knowledge",
        "group",
        "deadline",
    }
    assert segments != list(generate(SEED + 1))


def request_for(segment: dict[str, Any]) -> ExtractionInput:
    return {
        "now": segment["now"],
        "timezone": "UTC",
        "conversation": segment["conversation"],
        "participants": segment["participants"],
        "open_items": segment["open_items"],
        "examples": [],
        "context": [],
        "new": segment["messages"],
    }


async def check_fake_against_corpus(provider: LLMProvider) -> None:
    pipeline = ExtractionPipeline(provider)
    for segment in generate(SEED):
        request = request_for(segment)
        result = (await pipeline.extract(request)).model_dump()
        rows = [
            {
                "kind": row["kind"],
                "who": row["who"],
                "sources": row["sources"],
                **({"due": row["due_date"]} if row["due_date"] is not None else {}),
            }
            for row in result["items"]
            if row["directed_at_me"]
        ]
        assert rows == segment["expected"]["items"], segment["id"]
        assert [
            {"kind": row["kind"], "sources": row["sources"]} for row in result["knowledge"]
        ] == (segment["expected"]["knowledge"]), segment["id"]
        assert [
            {"ref": row["ref"], "outcome": row["outcome"], "sources": row["sources"]}
            for row in result["resolutions"]
        ] == segment["expected"]["resolutions"], segment["id"]


def test_fake_matches_planted_labels() -> None:
    asyncio.run(check_fake_against_corpus(FakeLLM()))


def test_quote_targets_owner_only() -> None:
    request = request_for(next(generate(SEED)))
    request["conversation"]["type"] = "group"
    request["context"] = [
        {"mid": "quoted", "from": "me", "ts": request["now"], "text": "Example context"},
    ]
    request["new"] = [
        {
            "mid": "reply",
            "from": "p1",
            "ts": request["now"],
            "text": "Could you check the example?",
            "quote": "quoted",
        }
    ]
    result = asyncio.run(FakeLLM().extract(request))
    assert isinstance(result, dict)
    assert result["items"][0]["directed_at_me"] is True
    request["context"][0]["from"] = "p2"
    result = asyncio.run(FakeLLM().extract(request))
    assert isinstance(result, dict)
    assert result["items"][0]["directed_at_me"] is False
