"""Counts and states in the Prometheus text format, with labels from closed sets only."""

from collections.abc import Iterable
from dataclasses import dataclass, field

from fastapi.responses import PlainTextResponse

from relance.logs import JOBS

LABELS = {
    "job": JOBS,
    "state": frozenset({"queued", "failed", "pending", "retrying", "up", "down", "unknown"}),
    "task": frozenset({"gateway_follower", "self_stream", "scheduler", "drafts"}),
}


@dataclass(frozen=True)
class Sample:
    name: str
    value: float
    labels: dict[str, str] = field(default_factory=dict)


def exposition(samples: Iterable[Sample]) -> PlainTextResponse:
    lines = []
    for sample in samples:
        for name, value in sample.labels.items():
            if value not in LABELS.get(name, frozenset()):
                raise ValueError("A metric label is not in its closed set")
        labels = ",".join(f'{name}="{value}"' for name, value in sample.labels.items())
        number = int(sample.value) if sample.value == int(sample.value) else round(sample.value, 3)
        lines.append(f"relance_{sample.name}{f'{{{labels}}}' if labels else ''} {number}\n")
    return PlainTextResponse("".join(lines), media_type="text/plain; version=0.0.4")
