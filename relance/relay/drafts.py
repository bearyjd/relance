"""Post the drafts the worker has written to Note to Self, each at most once."""

import asyncio
import logging

import httpx2
import psycopg

from relance.channels import channel_tag
from relance.logs import log_event

from .actions import clean
from .service import RETRY_INTERVAL, Relay, RelayUnavailable
from .store import RelayStore, TakenDraft

logger = logging.getLogger(__name__)
MAX_REPLY = 1000


def wording(draft: TakenDraft) -> str:
    tag = channel_tag(draft.channel)
    reply = "" if draft.reply is None else clean(draft.reply, MAX_REPLY)
    if draft.over_budget:
        return (
            f"{tag}No draft for item {draft.item.number}: today's model calls are used up. "
            "Ask again tomorrow."
        )
    if not reply:
        return f"{tag}No draft for item {draft.item.number}. Check the item, then ask again."
    return f"{tag}Draft for item {draft.item.number}: {reply}"


async def deliver_draft(relay: Relay, store: RelayStore) -> bool:
    """Send one answer, or return False if there is none.

    Its text is gone from the database before it is sent, so a crash in between loses it.
    """
    taken = await asyncio.to_thread(store.take_draft)
    if taken is None:
        return False
    outbound, draft = taken
    try:
        await relay.transmit(outbound, wording(draft))
    except (httpx2.HTTPError, RelayUnavailable, psycopg.Error) as error:
        log_event(logger, logging.WARNING, "draft_not_confirmed", error=type(error))
    return True


async def deliver_drafts(relay: Relay, store: RelayStore) -> None:
    while True:
        try:
            while await deliver_draft(relay, store):
                pass
        except Exception as error:  # A database outage must not end the deliveries.
            log_event(logger, logging.ERROR, "draft_delivery_failed", error=type(error))
        await asyncio.sleep(RETRY_INTERVAL)
