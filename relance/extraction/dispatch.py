"""Extract leased segments in process. Nothing here may hand text to an outside provider.

A prepared window does not authorize a dispatch: this loop holds no lock while the model runs,
which is safe only because the simulated model never leaves the process.
"""

import asyncio
import logging
from datetime import datetime
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

from relance.crm.corrections import CorrectionStore
from relance.db.fields import FieldProtector
from relance.db.limits import LIMITS
from relance.logs import log_event

from .fake import FakeLLM
from .leases import Lease, Leases
from .materialize import ProposalWriter
from .output import ExtractionOutput
from .pipeline import ExtractionPipeline
from .provider import LLMProvider
from .reader import IngestReader
from .window import MAX_OPEN_ITEMS, OpenReference, UnavailableWindow, Window, build_window

logger = logging.getLogger(__name__)
TIMEZONE = "UTC"  # The owner's choice, recorded in docs/DECISIONS.md.


class Extractor:
    def __init__(
        self,
        url: str,
        ingest: IngestReader,
        protector: FieldProtector,
        provider: LLMProvider,
        *,
        crm: bool,
        knowledge: bool,
    ) -> None:
        self._url = url
        self._ingest = ingest
        self._corrections = CorrectionStore(url, protector)
        self._leases = Leases(url)
        self._writer = ProposalWriter(url)
        self._pipeline = ExtractionPipeline(provider)
        self._crm = crm
        self._knowledge = knowledge

    async def run(self, _: datetime) -> int:
        """Try one segment of each waiting conversation and return how many were stored."""
        stored = 0
        for conversation in await asyncio.to_thread(self._leases.ready):
            lease = await asyncio.to_thread(
                self._leases.claim, conversation, crm=self._crm, knowledge=self._knowledge
            )
            if lease is not None:
                stored += await self._segment(lease)
        return stored

    async def _segment(self, lease: Lease) -> bool:
        try:
            while (read := await self._read(lease)) is None:
                half = len(lease.jobs) // 2
                lease = await asyncio.to_thread(self._leases.narrow, lease, half)
            window, output = read
            await asyncio.to_thread(
                self._writer.commit,
                lease,
                window,
                output.model_dump(),
                crm_enabled=self._crm,
                knowledge_enabled=self._knowledge,
            )
        except Exception as error:
            # Every failure keeps the work. If this fails too, the lease runs out instead.
            log_event(logger, logging.WARNING, "extraction_segment_failed", error=type(error))
            await asyncio.to_thread(self._leases.defer, lease)
            return False
        return True

    async def _read(self, lease: Lease) -> tuple[Window, ExtractionOutput] | None:
        """Extract the leased messages, or return None if fewer must be tried."""
        divisible = len(lease.jobs) > 1
        try:
            window = await self._window(lease)
        except UnavailableWindow:
            if divisible:
                # One unreadable message, or too much text, must not hold up the others.
                return None
            raise
        output = await self._pipeline.extract(
            window.prompt, crm_enabled=self._crm, knowledge_enabled=self._knowledge
        )
        if output.at_limit:
            if divisible:
                # The commit acknowledges every message, also one whose request was left out.
                return None
            log_event(logger, logging.WARNING, "extraction_output_at_limit")
        return window, output

    async def _window(self, lease: Lease) -> Window:
        fresh = {job.message_id for job in lease.jobs}
        # Open items and corrections belong to the CRM, so knowledge alone does not see them.
        items = await asyncio.to_thread(self._open_items, lease.conversation) if self._crm else []
        examples = (
            await asyncio.to_thread(self._corrections.load, lease.conversation) if self._crm else []
        )
        snapshot = await self._ingest.snapshot(lease.conversation, fresh)
        return build_window(snapshot, fresh, items, timezone=TIMEZONE, examples=examples)

    def _open_items(self, conversation: UUID) -> list[OpenReference]:
        with psycopg.connect(self._url, row_factory=dict_row, **LIMITS) as connection:
            rows = connection.execute(
                """
                SELECT item.ref, item.kind, item.identity_id, item.summary FROM crm.items item
                 WHERE item.conversation_id = %s AND item.status IN ('open', 'snoozed')
                   -- A voice note's item holds the name its sender chose. Prompts name nobody,
                   -- and must not take instructions from a name.
                   AND NOT EXISTS (
                       SELECT 1 FROM crm.item_events raised
                        WHERE raised.item_id = item.id AND raised.event = 'voice_note'
                   )
                   AND NOT item.source_redacted AND NOT EXISTS (
                       SELECT 1 FROM crm.item_source_privacy link
                       LEFT JOIN ingest.messages source ON source.id = link.message_id
                        AND source.conversation_id = item.conversation_id
                       WHERE link.item_id = item.id
                         AND (source.id IS NULL OR source.erased_reason = 'remote')
                   )
                 ORDER BY item.ref DESC LIMIT %s
                """,
                (conversation, MAX_OPEN_ITEMS),
            ).fetchall()
        return [
            OpenReference(conversation, row["ref"], row["kind"], row["identity_id"], row["summary"])
            for row in rows
        ]


def simulated(
    url: str, ingest: IngestReader, protector: FieldProtector, *, crm: bool, knowledge: bool
) -> Extractor:
    """The only extractor a service builds: its model is rule-based and stays in the process."""
    return Extractor(url, ingest, protector, FakeLLM(), crm=crm, knowledge=knowledge)
