"""Ollama and OpenAI-compatible extraction over HTTP. No running service uses these yet."""

import asyncio
import ipaddress
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

import httpx2

from relance.json_wire import decode_wire

from .output import ExtractionOutput, InvalidProviderOutput, InvalidProviderProtocol, restore_output
from .provider import ExtractionInput
from .redaction import Redactions, redact
from .subscription import (
    EXTRACTION_PROMPT,
    MAX_INPUT,
    MAX_OUTPUT,
    ProviderInterrupted,
    ProviderUnavailable,
    output_json,
)

Kind = Literal["ollama", "openai_compatible"]
PATHS: dict[Kind, str] = {"ollama": "api/chat", "openai_compatible": "chat/completions"}
BUSY = frozenset({429, 503, 529})
MAX_KEY = 4096
MAX_TIMEOUT = 600.0


def loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def refuse_remote(body: dict[str, object]) -> None:
    """Ollama names the upstream of a model served from elsewhere, under any model name."""
    if body.get("remote_host") or body.get("remote_model"):
        raise InvalidProviderProtocol("The model declared local is served remotely")


def ollama_content(body: dict[str, object]) -> str:
    message = body.get("message")
    if body.get("done") is not True or not isinstance(message, dict):
        raise InvalidProviderProtocol("Incomplete Ollama response")
    if message.get("role") != "assistant" or message.get("tool_calls"):
        raise InvalidProviderProtocol("Unexpected Ollama message activity")
    content = message.get("content")
    if body.get("done_reason", "stop") != "stop" or not isinstance(content, str):
        raise InvalidProviderOutput("Ollama did not finish an extraction result")
    return content


def openai_content(body: dict[str, object]) -> str:
    choices = body.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise InvalidProviderProtocol("Expected exactly one completion choice")
    message = choices[0].get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise InvalidProviderProtocol("Missing completion message")
    if message.get("tool_calls") or message.get("function_call"):
        raise InvalidProviderProtocol("Unexpected completion tool activity")
    content = message.get("content")
    if (
        choices[0].get("finish_reason") != "stop"
        or message.get("refusal") is not None
        or not isinstance(content, str)
    ):
        raise InvalidProviderOutput("The model did not finish an extraction result")
    return content


class HTTPProvider:
    """One bounded, non-streaming completion per extraction.

    A local Ollama model is first looked up, so that no text is sent to a remote one.

    Requests are redacted unless the operator declares the model local. A loopback address
    alone proves nothing: the server there may forward to a remote model.
    """

    def __init__(
        self,
        kind: Kind,
        base_url: str,
        model: str,
        *,
        key_file: Path | None = None,
        local: bool = False,
        timeout: float = 120,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        if kind not in PATHS or not 0 < timeout <= MAX_TIMEOUT:
            raise ValueError("Invalid LLM provider kind or timeout")
        if not model or len(model) > 200 or not model.isascii() or not model.isprintable():
            raise ValueError("Invalid LLM model setting")
        try:
            url = httpx2.URL(base_url)
        except (httpx2.InvalidURL, TypeError):
            raise ValueError("Invalid LLM endpoint") from None
        if (
            url.scheme not in {"http", "https"}
            or not url.host
            or url.userinfo
            or url.query
            or url.fragment
            or (url.scheme == "http" and not loopback(url.host))
        ):
            raise ValueError("Use an https LLM endpoint, or http on a loopback address")
        # Ollama serves models tagged "cloud" from its own servers through the local daemon.
        if local and (not loopback(url.host) or model.lower().endswith((":cloud", "-cloud"))):
            raise ValueError("Only a model served from a loopback address can be declared local")
        headers = {"Accept-Encoding": "identity", "Content-Type": "application/json"}
        if key_file is not None:
            headers["Authorization"] = f"Bearer {read_key(key_file)}"
        self._kind = kind
        self._base = str(url).rstrip("/") + "/"
        self._model = model
        self._local = local
        self._timeout = timeout
        # trust_env=False keeps proxy variables and netrc from rerouting or re-authenticating.
        self._client = httpx2.AsyncClient(
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def extract(self, request: ExtractionInput) -> object:
        crm_enabled = request.get("crm_enabled", True)
        if self._local:
            sent, redactions = request.copy(), Redactions({})
            sent.pop("crm_enabled", None)
        else:
            sent, redactions = redact(request)
        payload = json.dumps(sent, ensure_ascii=True, allow_nan=False)
        if len(payload) > MAX_INPUT:
            raise ValueError("Extraction input exceeded its size limit")
        # One deadline covers every request of this extraction.
        deadline = asyncio.get_running_loop().time() + self._timeout
        if self._local and self._kind == "ollama":
            shown = await self._post("api/show", {"model": self._model}, deadline)
            if not isinstance(shown.get("details"), dict):
                raise InvalidProviderProtocol("Unexpected Ollama model description")
            refuse_remote(shown)
        body = await self._post(PATHS[self._kind], self._body(payload), deadline)
        if self._local:
            refuse_remote(body)
        content = ollama_content(body) if self._kind == "ollama" else openai_content(body)
        result = self._repair(output_json(content), sent)
        return restore_output(result, sent, redactions, crm_enabled=crm_enabled)

    def _repair(self, result: object, request: ExtractionInput) -> object:
        """Change nothing: an outside model's answer is accepted or refused as a whole."""
        return result

    async def complete(self, instructions: str, payload: str, **options: int) -> str:
        """One plain-text answer from a model on this computer. Refused for any other."""
        if not self._local or self._kind != "ollama":
            raise ValueError("Plain completions are only for a local model")
        deadline = asyncio.get_running_loop().time() + self._timeout
        shown = await self._post("api/show", {"model": self._model}, deadline)
        refuse_remote(shown)
        body: dict[str, object] = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": payload},
            ],
            "stream": False,
            "think": False,
            "options": {"temperature": 0.2, "num_predict": 300, **options},
        }
        answer = await self._post(PATHS[self._kind], body, deadline)
        refuse_remote(answer)
        return ollama_content(answer)

    def _body(self, payload: str) -> dict[str, object]:
        schema = ExtractionOutput.model_json_schema()
        body: dict[str, object] = {
            "model": self._model,
            "messages": [
                {
                    "role": "system",
                    "content": f"{EXTRACTION_PROMPT}\nSchema: {json.dumps(schema)}",
                },
                {"role": "user", "content": payload},
            ],
            "stream": False,
        }
        if self._kind == "ollama":
            body["format"] = schema
            body["options"] = {"temperature": 0}
        else:
            body["temperature"] = 0
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "extraction", "schema": schema},
            }
        return body

    async def _post(self, path: str, body: dict[str, object], deadline: float) -> dict[str, object]:
        """Errors carry fixed text only, never request or response content."""
        try:
            async with (
                asyncio.timeout_at(deadline),
                self._client.stream("POST", self._base + path, json=body) as response,
            ):
                if response.status_code in BUSY:
                    raise ProviderUnavailable("The LLM endpoint is busy or over its limit")
                if 300 <= response.status_code < 400:
                    raise InvalidProviderProtocol("The LLM endpoint attempted a redirect")
                if response.status_code != 200:
                    raise ProviderInterrupted("The LLM endpoint rejected the request")
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise InvalidProviderProtocol("Unexpected LLM response encoding")
                received = bytearray()
                async for chunk in response.aiter_bytes(64 * 1024):
                    if len(received) + len(chunk) > MAX_OUTPUT:
                        raise InvalidProviderProtocol("LLM response exceeded its size limit")
                    received.extend(chunk)
        except (httpx2.ConnectError, httpx2.ConnectTimeout):
            raise ProviderUnavailable("Could not connect to the LLM endpoint") from None
        except (httpx2.HTTPError, TimeoutError):
            raise ProviderInterrupted("The LLM exchange failed or timed out") from None
        try:
            decoded = decode_wire(received)
        except (ValueError, RecursionError):
            raise InvalidProviderProtocol("Malformed LLM response") from None
        if not isinstance(decoded, dict):
            raise InvalidProviderProtocol("Expected an LLM response object")
        return decoded


def read_key(path: Path) -> str:
    try:
        with path.open("rb") as source:
            raw = source.read(MAX_KEY + 1)
        key = raw.decode("ascii").rstrip("\r\n")
    except (OSError, UnicodeError):
        raise ValueError("Could not read the LLM key file") from None
    if len(raw) > MAX_KEY or not key or any(not 33 <= ord(char) <= 126 for char in key):
        raise ValueError("Invalid LLM key file")
    return key


def configured_provider(
    kind: Kind,
    environ: Mapping[str, str],
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> HTTPProvider:
    """Build a provider from RELANCE_LLM_* settings. There is no default endpoint or model."""
    local = environ.get("RELANCE_LLM_LOCAL", "false")
    if local not in ("true", "false"):
        raise ValueError("RELANCE_LLM_LOCAL must be true or false")
    base_url = environ.get("RELANCE_LLM_BASE_URL")
    model = environ.get("RELANCE_LLM_MODEL")
    if not base_url or not model:
        raise ValueError("Set RELANCE_LLM_BASE_URL and RELANCE_LLM_MODEL")
    key_file = environ.get("RELANCE_LLM_API_KEY_FILE")
    return HTTPProvider(
        kind,
        base_url,
        model,
        key_file=Path(key_file) if key_file else None,
        local=local == "true",
        transport=transport,
    )
