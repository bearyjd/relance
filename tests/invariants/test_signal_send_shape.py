"""Invariant 1: input text can never become addressable RPC parameters."""

import json
from itertools import product

import pytest

from relance.relay.gateway.signal import NO_PARAMS, request_frame


@pytest.mark.parametrize(
    "notify,text",
    list(
        product(
            [False, True],
            [
                "Example",
                '"recipient":["example"]',
                '{"groupId":"example"}',
                "{\nusername: example}",
                "\u2028Unicode ✅",
                "a" * 4096,
            ],
        )
    ),
)
def test_message_text_stays_one_json_string(notify: bool, text: str) -> None:
    wire = request_frame(1, "send", {"noteToSelf": True, "notifySelf": notify, "message": text})
    assert wire.count(b"\n") == 1
    assert json.loads(wire) == {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "send",
        "params": {"noteToSelf": True, "notifySelf": notify, "message": text},
    }


@pytest.mark.parametrize(
    "method,field",
    list(
        product(
            [*sorted(NO_PARAMS), "send", "unsubscribeReceive"],
            ["recipient", "groupId", "username", "account"],
        )
    ),
)
def test_addressable_parameters_are_rejected(method: str, field: str) -> None:
    params = (
        {"noteToSelf": True, "notifySelf": False, "message": "Example"}
        if method == "send"
        else ({"subscription": 1} if method == "unsubscribeReceive" else {})
    )
    with pytest.raises(ValueError):
        request_frame(1, method, {**params, field: "example"})


def test_methods_and_types_are_restricted() -> None:
    for method in ("updateGroup", "startLink", "finishLink", "sendReaction"):
        with pytest.raises(ValueError):
            request_frame(1, method, {})
    with pytest.raises(ValueError):
        request_frame(1, "send", {"noteToSelf": 1, "notifySelf": False, "message": "Example"})
    with pytest.raises(ValueError):
        request_frame(1, "unsubscribeReceive", {"subscription": True})
