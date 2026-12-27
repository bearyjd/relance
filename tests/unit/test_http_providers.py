import asyncio
import json
import secrets
import traceback
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest

from relance.extraction.http_providers import (
    HTTPProvider,
    Kind,
    configured_provider,
    loopback,
)
from relance.extraction.local import LOCAL_ENDPOINT
from relance.extraction.output import InvalidProviderOutput, InvalidProviderProtocol
from relance.extraction.pipeline import ExtractionPipeline
from relance.extraction.provider import ExtractionInput
from relance.extraction.subscription import (
    MAX_INPUT,
    MAX_OUTPUT,
    ProviderInterrupted,
    ProviderUnavailable,
)

FIXTURES = Path(__file__).parent.parent / "fixtures" / "llm"
KINDS: tuple[Kind, ...] = ("ollama", "openai_compatible")
IDENTIFIER = "fixture" + "@" + "example.test"
PRIVATE = "purple-heron-sentence"
PLACEHOLDER = "[[relance-" + "0" * 32 + "-0]]"
Handler = Callable[[httpx2.Request], httpx2.Response]


@pytest.fixture(autouse=True)
def fixed_nonce(monkeypatch: pytest.MonkeyPatch) -> None:
    """The recorded responses hold placeholders issued with this nonce."""
    monkeypatch.setattr(secrets, "token_hex", lambda size: "0" * (2 * size))


def extraction_request() -> ExtractionInput:
    return {
        "now": "2026-02-03T09:00:00Z",
        "timezone": "UTC",
        "conversation": {"type": "direct", "knowledge": True},
        "participants": ["me", "p1"],
        "open_items": [],
        "examples": [],
        "context": [],
        "new": [
            {
                "mid": "m1",
                "from": "p1",
                "ts": "2026-02-03T08:05:00Z",
                "text": f"{PRIVATE} send the draft to {IDENTIFIER}",
            }
        ],
    }


def recorded(kind: Kind) -> dict[str, Any]:
    value: dict[str, Any] = json.loads((FIXTURES / f"{kind}.json").read_text())
    return value


def provider(
    kind: Kind, handler: Handler, *, url: str = "https://llm.example.test/v1", **options: Any
) -> HTTPProvider:
    return HTTPProvider(
        kind, url, "fixture-model", transport=httpx2.MockTransport(handler), **options
    )


def reply(body: object, status: int = 200) -> Handler:
    return lambda _request: httpx2.Response(status, content=json.dumps(body).encode())


SHOWN = {"details": {"format": "gguf"}}
UPSTREAM = {"remote_model": "fixture:120b", "remote_host": "https://cloud.example.test:443"}


def local_reply(sent: list[httpx2.Request], kind: Kind, **show: object) -> Handler:
    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        body = {**SHOWN, **show} if request.url.path.endswith("/api/show") else recorded(kind)
        return httpx2.Response(200, content=json.dumps(body).encode())

    return handler


def run(subject: HTTPProvider, request: ExtractionInput | None = None) -> Any:
    return asyncio.run(subject.extract(request or extraction_request()))


@pytest.mark.parametrize(
    ("kind", "path"), [("ollama", "api/chat"), ("openai_compatible", "chat/completions")]
)
def test_recorded_response_is_redacted_outbound_and_restored(kind: Kind, path: str) -> None:
    sent: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(200, content=json.dumps(recorded(kind)).encode())

    result = run(provider(kind, handler))
    assert result["items"][0]["summary"] == f"Send the draft to {IDENTIFIER}"
    assert result["knowledge"][0]["text"] == f"Draft lives at {IDENTIFIER}"
    assert str(sent[0].url) == f"https://llm.example.test/v1/{path}"
    assert IDENTIFIER.encode() not in sent[0].content
    assert "authorization" not in sent[0].headers
    body = json.loads(sent[0].content)
    assert body["stream"] is False and "tools" not in body
    assert PLACEHOLDER in json.loads(body["messages"][1]["content"])["new"][0]["text"]
    assert ("format" in body) == (kind == "ollama")
    assert ("response_format" in body) == (kind == "openai_compatible")


@pytest.mark.parametrize(
    ("kind", "paths"),
    [("ollama", ["/api/show", "/api/chat"]), ("openai_compatible", ["/chat/completions"])],
)
def test_declared_local_model_receives_the_text(kind: Kind, paths: list[str]) -> None:
    sent: list[httpx2.Request] = []
    subject = provider(kind, local_reply(sent, kind), url="http://127.0.0.1:11434", local=True)
    request = extraction_request()
    request["crm_enabled"] = False
    result = run(subject, request)
    assert result["items"] == []
    assert [one.url.path for one in sent] == paths
    assert IDENTIFIER.encode() in sent[-1].content and b"crm_enabled" not in sent[-1].content
    asyncio.run(subject.aclose())


@pytest.mark.parametrize("field", UPSTREAM)
def test_local_ollama_alias_of_a_remote_model_is_sent_no_text(field: str) -> None:
    sent: list[httpx2.Request] = []
    handler = local_reply(sent, "ollama", **{field: UPSTREAM[field]})
    subject = provider("ollama", handler, url="http://127.0.0.1:11434", local=True)
    with pytest.raises(InvalidProviderProtocol, match="served remotely") as caught:
        run(subject)
    assert [json.loads(one.content) for one in sent] == [{"model": "fixture-model"}]
    assert_private(caught.value)


def test_an_unrecognised_model_description_is_sent_no_text() -> None:
    sent: list[httpx2.Request] = []
    handler = local_reply(sent, "ollama", details=None)
    subject = provider("ollama", handler, url="http://127.0.0.1:11434", local=True)
    with pytest.raises(InvalidProviderProtocol, match="model description"):
        run(subject)
    assert len(sent) == 1


@pytest.mark.parametrize("field", UPSTREAM)
@pytest.mark.parametrize("kind", KINDS)
def test_local_reply_from_a_remote_model_is_rejected(kind: Kind, field: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        show = request.url.path.endswith("/api/show")
        body = SHOWN if show else {**recorded(kind), field: UPSTREAM[field]}
        return httpx2.Response(200, content=json.dumps(body).encode())

    subject = provider(kind, handler, url="http://127.0.0.1:11434", local=True)
    with pytest.raises(InvalidProviderProtocol, match="served remotely") as caught:
        run(subject)
    assert_private(caught.value)


@pytest.mark.parametrize("url", ["http://127.0.0.1:11434", "http://localhost:8000", "http://[::1]"])
def test_loopback_alone_does_not_skip_redaction(url: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert IDENTIFIER.encode() not in request.content
        return httpx2.Response(200, content=json.dumps(recorded("ollama")).encode())

    run(provider("ollama", handler, url=url))


@pytest.mark.parametrize(
    ("url", "model"),
    [
        ("https://llm.example.test", "fixture-model"),
        ("https://192.168.1.10", "fixture-model"),
        ("https://localhost.example.test", "fixture-model"),
        ("http://127.0.0.1:11434", "fixture:120b-cloud"),
        ("http://127.0.0.1:11434", "fixture:Cloud"),
    ],
)
def test_remote_models_cannot_be_declared_local(url: str, model: str) -> None:
    with pytest.raises(ValueError, match="declared local"):
        HTTPProvider("ollama", url, model, local=True)


@pytest.mark.parametrize(
    "url",
    [
        "http://llm.example.test",
        "http://ollama:11434",
        "file:///etc/hosts",
        "https://",
        "https://user:pw" + "@" + "llm.example.test",
        "https://llm.example.test?key=fixture",
        "https://llm.example.test#fragment",
        "https://llm.example.test:notaport",
    ],
)
def test_unsafe_endpoints_are_refused(url: str) -> None:
    with pytest.raises(ValueError, match="endpoint"):
        HTTPProvider("ollama", url, "fixture-model")


def test_invalid_settings_are_refused() -> None:
    for model, timeout in (("", 1.0), ("m\n", 1.0), ("m", 0.0), ("m", 601.0)):
        with pytest.raises(ValueError, match="Invalid LLM"):
            HTTPProvider("ollama", "https://llm.example.test", model, timeout=timeout)


def test_configuration_reads_the_key_from_a_file(tmp_path: Path) -> None:
    key_file = tmp_path / "key"
    key_file.write_text("fixture-key\n")
    environ = {
        "RELANCE_LLM_BASE_URL": "https://llm.example.test/v1/",
        "RELANCE_LLM_MODEL": "fixture-model",
        "RELANCE_LLM_API_KEY_FILE": str(key_file),
        "HTTPS_PROXY": "http://proxy.example.test",
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["authorization"] == "Bearer fixture-key"
        assert str(request.url) == "https://llm.example.test/v1/chat/completions"
        return httpx2.Response(200, content=json.dumps(recorded("openai_compatible")).encode())

    run(configured_provider("openai_compatible", environ, transport=httpx2.MockTransport(handler)))


@pytest.mark.parametrize("content", [b"", b"two words", b"x" * 4097, b"\xff"])
def test_bad_key_files_are_refused_without_echoing_them(tmp_path: Path, content: bytes) -> None:
    key_file = tmp_path / "key"
    key_file.write_bytes(content)
    with pytest.raises(ValueError, match="key file") as caught:
        HTTPProvider("ollama", "https://llm.example.test", "m", key_file=key_file)
    assert "two words" not in str(caught.value)
    with pytest.raises(ValueError, match="key file"):
        HTTPProvider("ollama", "https://llm.example.test", "m", key_file=tmp_path / "missing")


@pytest.mark.parametrize(
    "environ",
    [
        {},
        {"RELANCE_LLM_BASE_URL": "https://llm.example.test"},
        {"RELANCE_LLM_MODEL": "fixture-model"},
        {"RELANCE_LLM_LOCAL": "yes"},
    ],
)
def test_configuration_has_no_defaults(environ: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="RELANCE_LLM"):
        configured_provider("ollama", environ)


def assert_private(error: BaseException) -> None:
    shown = "".join(traceback.format_exception(error)) + repr(error)
    for secret in (PRIVATE, IDENTIFIER, "echoed-reply"):
        assert secret not in shown


def failing(error: type[httpx2.HTTPError]) -> Handler:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise error(f"echoed-reply {request.content!r}")

    return handler


def raw(content: bytes, status: int = 200, headers: dict[str, str] | None = None) -> Handler:
    return lambda _request: httpx2.Response(
        status, stream=httpx2.ByteStream(content), headers=headers
    )


ECHO = f"echoed-reply {PRIVATE} {IDENTIFIER}".encode()


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    ("handler", "expected"),
    [
        (raw(ECHO, 429), ProviderUnavailable),
        (raw(ECHO, 503), ProviderUnavailable),
        (failing(httpx2.ConnectError), ProviderUnavailable),
        (failing(httpx2.ConnectTimeout), ProviderUnavailable),
        (failing(httpx2.ReadTimeout), ProviderInterrupted),
        (failing(httpx2.RemoteProtocolError), ProviderInterrupted),
        (raw(ECHO, 400), ProviderInterrupted),
        (raw(ECHO, 500), ProviderInterrupted),
        (
            raw(ECHO, 302, headers={"location": "https://other.example.test"}),
            InvalidProviderProtocol,
        ),
        (raw(ECHO, headers={"content-encoding": "gzip"}), InvalidProviderProtocol),
        (raw(ECHO), InvalidProviderProtocol),
        (raw(b"[]"), InvalidProviderProtocol),
        (raw(b"{}"), InvalidProviderProtocol),
    ],
)
def test_transport_failures_carry_no_content(
    kind: Kind, handler: Handler, expected: type[Exception]
) -> None:
    with pytest.raises(expected) as caught:
        run(provider(kind, handler))
    assert type(caught.value) is expected
    assert_private(caught.value)


@pytest.mark.parametrize("kind", KINDS)
def test_response_size_is_bounded(kind: Kind) -> None:
    """Trailing space keeps the body a valid reply, so only the size limit can refuse it."""
    body = json.dumps(recorded(kind)).encode()
    assert run(provider(kind, raw(body.ljust(MAX_OUTPUT))))["items"]
    with pytest.raises(InvalidProviderProtocol, match="size limit"):
        run(provider(kind, raw(body.ljust(MAX_OUTPUT + 1))))


def test_the_model_lookup_and_completion_share_one_deadline() -> None:
    async def handler(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(0.3)
        show = request.url.path.endswith("/api/show")
        return httpx2.Response(200, content=json.dumps(SHOWN if show else {}).encode())

    subject = HTTPProvider(
        "ollama",
        "http://127.0.0.1:11434",
        "fixture-model",
        local=True,
        timeout=0.5,
        transport=httpx2.MockTransport(handler),
    )
    with pytest.raises(ProviderInterrupted):
        run(subject)


def test_redirects_are_not_followed() -> None:
    urls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        urls.append(str(request.url))
        return httpx2.Response(307, headers={"location": "https://other.example.test"})

    with pytest.raises(InvalidProviderProtocol):
        run(provider("ollama", handler))
    assert len(urls) == 1


def test_the_whole_exchange_is_bounded_in_time() -> None:
    async def trickle() -> AsyncIterator[bytes]:
        while True:
            yield b" "
            await asyncio.sleep(0.005)

    subject = provider(
        "ollama", lambda _request: httpx2.Response(200, content=trickle()), timeout=0.05
    )
    with pytest.raises(ProviderInterrupted):
        run(subject)


def test_oversized_input_is_not_sent() -> None:
    request = extraction_request()
    request["new"][0]["text"] = "x" * MAX_INPUT

    def handler(_request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("must not dispatch")

    with pytest.raises(ValueError, match="size limit"):
        run(provider("ollama", handler), request)


def altered(kind: Kind, where: str, key: str, value: object) -> dict[str, Any]:
    body = recorded(kind)
    target = body
    if where != "body":
        target = body["message"] if kind == "ollama" else body["choices"][0]
        if where == "message" and kind == "openai_compatible":
            target = target["message"]
    target[key] = value
    return body


@pytest.mark.parametrize(
    ("kind", "where", "key", "value", "expected"),
    [
        ("ollama", "body", "done", False, InvalidProviderProtocol),
        ("ollama", "message", "role", "tool", InvalidProviderProtocol),
        ("ollama", "message", "tool_calls", [{}], InvalidProviderProtocol),
        ("ollama", "body", "done_reason", "length", InvalidProviderOutput),
        ("ollama", "message", "content", ECHO.decode(), InvalidProviderOutput),
        ("ollama", "message", "content", json.dumps({"send": PRIVATE}), InvalidProviderOutput),
        ("openai_compatible", "body", "choices", [], InvalidProviderProtocol),
        ("openai_compatible", "choice", "message", None, InvalidProviderProtocol),
        ("openai_compatible", "message", "tool_calls", [{}], InvalidProviderProtocol),
        ("openai_compatible", "message", "function_call", {"a": 1}, InvalidProviderProtocol),
        ("openai_compatible", "choice", "finish_reason", "length", InvalidProviderOutput),
        ("openai_compatible", "message", "refusal", PRIVATE, InvalidProviderOutput),
        ("openai_compatible", "message", "content", None, InvalidProviderOutput),
    ],
)
def test_unfinished_or_active_replies_are_rejected(
    kind: Kind, where: str, key: str, value: object, expected: type[Exception]
) -> None:
    with pytest.raises(expected) as caught:
        run(provider(kind, reply(altered(kind, where, key, value))))
    assert type(caught.value) is expected
    assert_private(caught.value)


@pytest.mark.parametrize("kind", KINDS)
def test_recorded_response_passes_the_pipeline(kind: Kind) -> None:
    subject = provider(kind, reply(recorded(kind)))
    result = asyncio.run(ExtractionPipeline(subject).extract(extraction_request()))
    assert result.items[0].summary.endswith(IDENTIFIER)


def test_only_the_local_model_uses_the_network_providers() -> None:
    """Outside dispatch is an open owner decision. local.py fixes its address to this computer."""
    package = Path(__file__).parents[2] / "relance"
    users = [
        path.name
        for path in package.rglob("*.py")
        if path.name != "http_providers.py" and "http_providers" in path.read_text()
    ]
    assert users == ["local.py"]
    assert loopback(httpx2.URL(LOCAL_ENDPOINT).host)
    # No setting names another server.
    assert "environ" not in (package / "extraction" / "local.py").read_text()
