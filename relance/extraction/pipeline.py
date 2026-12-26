"""Validate each provider's proposals for one conversation window."""

import asyncio
from collections.abc import Callable
from copy import deepcopy

from .output import (
    ExtractionOutput,
    InvalidProviderOutput,
    InvalidProviderProtocol,
    validate_output,
)
from .provider import ExtractionInput, LLMProvider


class ExtractionPipeline:
    def __init__(self, provider: LLMProvider, *, before: Callable[[], None] | None = None) -> None:
        """`before` runs ahead of every call, a retry too, and stops the call by raising."""
        self._provider = provider
        self._before = before

    async def extract(
        self, request: ExtractionInput, *, crm_enabled: bool = True, knowledge_enabled: bool = True
    ) -> ExtractionOutput:
        window = deepcopy(request)
        window["crm_enabled"] = crm_enabled
        window["conversation"]["knowledge"] &= knowledge_enabled
        if not window["new"] or (not crm_enabled and not window["conversation"]["knowledge"]):
            return ExtractionOutput(items=[], knowledge=[], resolutions=[])
        if not crm_enabled:
            window["open_items"] = []
        self._validate_window(window)

        try:
            return await self._attempt(window, crm_enabled)
        except InvalidProviderProtocol:
            raise
        except InvalidProviderOutput:
            return await self._attempt(window, crm_enabled)

    async def _attempt(self, window: ExtractionInput, crm_enabled: bool) -> ExtractionOutput:
        if self._before is not None:
            await asyncio.to_thread(self._before)
        output = await self._provider.extract(deepcopy(window))
        return validate_output(output, window, crm_enabled=crm_enabled)

    @staticmethod
    def _validate_window(window: ExtractionInput) -> None:
        messages = window["context"] + window["new"]
        ids = {row["mid"] for row in messages}
        refs = {item["ref"] for item in window["open_items"]}
        participants = set(window["participants"])
        if len(ids) != len(messages) or len(refs) != len(window["open_items"]):
            raise ValueError("Extraction window identifiers must be unique")
        if any(row["from"] not in participants for row in messages) or any(
            item["who"] not in participants for item in window["open_items"]
        ):
            raise ValueError("An extraction participant was not supplied")
