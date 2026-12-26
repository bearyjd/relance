"""Item rules that need no model. The database decides from its own rows whether one applies."""

from collections.abc import Iterable
from typing import Any
from uuid import UUID

import psycopg


def raise_voice_note(connection: psycopg.Connection[Any], message: UUID) -> None:
    """Add an `fyi` item if this is someone else's voice note in an enabled direct chat."""
    connection.execute("SELECT crm.raise_voice_note(%s)", (message,))


def flag_done_reactions(
    connection: psycopg.Connection[Any], conversation: UUID, messages: Iterable[UUID]
) -> None:
    """Mark open asks behind these messages "maybe done" if the owner's reaction says so."""
    connection.execute(
        "SELECT crm.flag_done_reactions(%s, %s::uuid[])", (conversation, list(messages))
    )
