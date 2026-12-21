"""Strict decoding helpers for JSON received over service connections."""

import json
import math


def unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    values: dict[str, object] = {}
    for key, value in pairs:
        if key in values:
            raise ValueError("Duplicate gateway object key")
        values[key] = value
    return values


def finite_number(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


def decode_wire(value: bytes | bytearray) -> object:
    return json.loads(
        value.decode("utf-8"),
        object_pairs_hook=unique_keys,
        parse_constant=finite_number,
        parse_float=finite_number,
    )
