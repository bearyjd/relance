"""Commit validated extraction results together with the acknowledgement of their work."""

from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import DictRow

from relance.crm.dedupe import Existing, Proposal, choose
from relance.crm.items import Action, ItemState, record_transition
from relance.crm.resolution import Obligation, ResolutionEvidence, recommend
from relance.ingest.versions import SourceRevision, StaleSources, verify_sources
from relance.knowledge.proposals import stage_proposals

from .leases import Lease, Leases
from .output import Item, Resolution, validate_output
from .provider import ExtractionInput
from .window import Window

Connection = psycopg.Connection[DictRow]

MIN_CONFIDENCE = 0.4
MIN_GROUP_CONFIDENCE = 0.7
MIN_CLOSE_CONFIDENCE = 0.8
MAX_DUE_DISTANCE = timedelta(days=3660)


@dataclass(frozen=True)
class Written:
    items: int
    resolutions: int
    candidates: int


@dataclass
class Known:
    """An item in the window's conversation, as locked by this transaction."""

    id: UUID
    ref: int
    kind: str
    identity: UUID | None
    summary: str = field(repr=False)
    state: ItemState
    maybe_done: bool
    redacted: bool
    sources: set[UUID] = field(repr=False)
    # Messages classified for this item whose text is unchanged, and cited ones since edited.
    seen: frozenset[UUID] = field(repr=False)
    edited: frozenset[UUID] = field(repr=False)

    @property
    def active(self) -> bool:
        return self.state.status in {"open", "snoozed"} and not self.redacted


@dataclass(frozen=True)
class Lineage:
    """Every message behind the prompt: the window and the sources of its open items."""

    revisions: list[SourceRevision] = field(repr=False)
    # Revisions known to match what the model saw. Feedback capture requires them all.
    classified: list[SourceRevision] = field(repr=False)


class ProposalWriter:
    def __init__(self, url: str) -> None:
        self._leases = Leases(url)

    def commit(
        self,
        lease: Lease,
        window: Window,
        output: object,
        *,
        crm_enabled: bool = True,
        knowledge_enabled: bool = True,
    ) -> Written:
        """Store one window's proposals and remove its leased work, or change nothing."""
        fresh = {window.sources[alias].message_id for alias in window.new_sources}
        if lease.conversation != window.conversation_id or fresh != {
            job.message_id for job in lease.jobs
        }:
            raise ValueError("The extraction window does not cover its leased work")
        if window.request["examples"]:
            # Example sources are not part of the window, so their erasure could not propagate.
            raise ValueError("Correction examples need source revisions before persistence")
        conversation = window.request["conversation"]
        request: ExtractionInput = {
            **window.request,
            "conversation": {
                "type": conversation["type"],
                "knowledge": conversation["knowledge"] and knowledge_enabled,
            },
        }
        proposals = validate_output(output, request, crm_enabled=crm_enabled)
        versions = {
            alias: SourceRevision(
                source.message_id, source.edited_at, source.quote_author, source.quote_timestamp
            )
            for alias, source in window.sources.items()
        }
        with self._leases.settle(lease) as (connection, scope):
            if (
                scope["knowledge_generation"] != window.knowledge_generation
                or scope["knowledge_enabled"] != conversation["knowledge"]
            ):
                raise StaleSources("The conversation settings changed")
            verify_sources(connection, window.conversation_id, list(versions.values()))
            known = _load(connection, window)
            lineage = _lineage(connection, window, known, list(versions.values()))
            batch = _Batch(connection, window, scope["channel"], versions, known, lineage)
            items = sum(batch.item(item) for item in proposals.items)
            resolutions = sum(batch.resolve(entry) for entry in proposals.resolutions)
            candidates = stage_proposals(
                connection,
                window.conversation_id,
                versions,
                proposals.knowledge,
                lineage.revisions,
            )
        return Written(items, resolutions, candidates)


def _load(connection: Connection, window: Window) -> list[Known]:
    """Lock the active items, the prompted items and any item citing a window message."""
    rows = connection.execute(
        """
        SELECT item.id, item.ref, item.kind, item.identity_id, item.summary, item.status,
               item.created_at, item.snoozed_until, item.resolution, item.dismiss_reason,
               item.closed_at, item.maybe_done,
               (item.source_redacted OR EXISTS (
                   SELECT 1 FROM crm.item_source_privacy link
                   LEFT JOIN ingest.messages source ON source.id = link.message_id
                    AND source.conversation_id = item.conversation_id
                   WHERE link.item_id = item.id
                     AND (source.id IS NULL OR source.erased_reason = 'remote')
               )) AS redacted,
               ARRAY(SELECT message_id FROM crm.item_sources WHERE item_id = item.id) AS sources,
               ARRAY(SELECT original.message_id FROM crm.item_classification_sources original
                       JOIN ingest.messages source ON source.id = original.message_id
                      WHERE original.item_id = item.id
                        AND source.edited_at IS NOT DISTINCT FROM original.edited_at) AS seen,
               ARRAY(SELECT original.message_id FROM crm.item_classification_sources original
                       JOIN crm.item_sources cited ON cited.item_id = original.item_id
                        AND cited.message_id = original.message_id
                       JOIN ingest.messages source ON source.id = original.message_id
                      WHERE original.item_id = item.id
                        AND source.edited_at IS DISTINCT FROM original.edited_at) AS edited
          FROM crm.items item
         WHERE item.conversation_id = %s
           AND (item.status IN ('open', 'snoozed') OR item.ref = ANY(%s) OR EXISTS (
               SELECT 1 FROM crm.item_sources WHERE item_id = item.id AND message_id = ANY(%s)
           ))
         ORDER BY item.ref FOR UPDATE OF item
        """,
        (
            window.conversation_id,
            list(window.references.values()),
            [source.message_id for source in window.sources.values()],
        ),
    ).fetchall()
    return [
        Known(
            row["id"],
            row["ref"],
            row["kind"],
            row["identity_id"],
            row["summary"],
            ItemState(
                row["status"],
                row["kind"],
                row["created_at"],
                row["snoozed_until"],
                row["resolution"],
                row["dismiss_reason"],
                row["closed_at"],
            ),
            row["maybe_done"],
            row["redacted"],
            set(row["sources"]),
            frozenset(row["seen"]),
            frozenset(row["edited"]),
        )
        for row in rows
    ]


def _lineage(
    connection: Connection, window: Window, known: list[Known], shown: list[SourceRevision]
) -> Lineage:
    """Check the prompted open items and add the sources behind their summaries."""
    if not window.references:
        return Lineage(shown, shown)
    by_ref = {item.ref: item for item in known}
    prompted: list[UUID] = []
    for entry in window.request["open_items"]:
        item = by_ref.get(window.references[entry["ref"]])
        if (
            item is None
            or item.redacted
            or (item.kind, item.summary, item.identity)
            != (entry["kind"], entry["summary"], window.participants[entry["who"]])
        ):
            raise StaleSources("An open item in the prompt changed")
        prompted.append(item.id)
    rows = connection.execute(
        """
        SELECT source.id, source.edited_at, source.quote_author_key, source.quote_ts_ms,
               bool_and(original.message_id IS NOT NULL
                   AND source.edited_at IS NOT DISTINCT FROM original.edited_at
                   AND source.quote_author_key IS NOT DISTINCT FROM original.quote_author_key
                   AND source.quote_ts_ms IS NOT DISTINCT FROM original.quote_ts_ms) AS unchanged
          FROM crm.item_source_privacy link
          JOIN ingest.messages source ON source.id = link.message_id
          LEFT JOIN crm.item_classification_sources original
            ON original.item_id = link.item_id AND original.message_id = link.message_id
         WHERE link.item_id = ANY(%s) AND NOT source.id = ANY(%s)
         GROUP BY source.id
        """,
        (prompted, [source.id for source in shown]),
    ).fetchall()
    unchanged = {row["id"] for row in rows if row.pop("unchanged")}
    behind = [SourceRevision(**row) for row in rows]
    return Lineage(shown + behind, shown + [source for source in behind if source.id in unchanged])


def _same_text(left: str, right: str) -> bool:
    return " ".join(left.casefold().split()) == " ".join(right.casefold().split())


class _Batch:
    """Apply one output's CRM proposals inside the settling transaction."""

    def __init__(
        self,
        connection: Connection,
        window: Window,
        channel: str,
        versions: dict[str, SourceRevision],
        known: list[Known],
        lineage: Lineage,
    ) -> None:
        self._connection = connection
        self._window = window
        self._channel = channel
        self._versions = versions
        self._known = known
        self._lineage = lineage
        self._replayable = list(known)
        self._messages = {
            row["mid"]: row for row in window.request["context"] + window.request["new"]
        }

    def item(self, item: Item) -> bool:
        if not self._surfaces(item):
            return False
        cited = {self._versions[alias].id for alias in item.sources}
        # An earlier pass over the same text already reported what it found there. Items added
        # by this output are not replays: one message can carry several obligations.
        if any(
            prior.sources & cited and cited <= prior.seen
            for prior in self._replayable
            if prior.active or prior.state.status in {"done", "dismissed"}
        ):
            return False
        identity = self._window.participants[item.who]
        ref = self._window.references[item.same_as] if item.same_as is not None else None
        choice = choose(
            Proposal(self._window.conversation_id, item.kind, identity, frozenset(cited), ref),
            [
                Existing(
                    self._window.conversation_id,
                    prior.ref,
                    prior.kind,
                    prior.identity,
                    prior.state.status,
                    frozenset(prior.sources),
                )
                for prior in self._known
                # Overlap alone does not identify an obligation, so it also needs the same text
                # or an explicit reference.
                if not prior.redacted
                and (prior.ref == ref or _same_text(prior.summary, item.summary))
            ],
        )
        if choice.disposition == "ignore":
            return False
        if choice.disposition == "merge":
            return self._merge(next(row for row in self._known if row.ref == choice.ref), item)
        revised = [
            prior
            for prior in self._known
            if prior.active
            and (prior.kind, prior.identity) == (item.kind, identity)
            and prior.edited & cited
        ]
        if len(revised) == 1:
            return self._merge(revised[0], item)
        self._insert(item, identity, cited)
        return True

    def _surfaces(self, item: Item) -> bool:
        if item.confidence < MIN_CONFIDENCE or not item.directed_at_me or not item.summary.strip():
            return False
        return (
            self._window.request["conversation"]["type"] == "direct"
            or item.confidence >= MIN_GROUP_CONFIDENCE
            or any(
                self._messages[alias].get("mentions_me", False)
                or self._window.sources[alias].quote_author == "me"
                for alias in item.sources
            )
        )

    def _due(self, item: Item) -> datetime | None:
        if item.due_date is None:
            return None
        try:
            due = datetime.combine(
                date.fromisoformat(item.due_date),
                time(),
                ZoneInfo(self._window.request["timezone"]),
            )
            distance = abs(due - datetime.fromisoformat(self._window.request["now"]))
        except OverflowError:
            return None
        # A model can return any calendar date. Extreme ones cannot be read back.
        return due if distance <= MAX_DUE_DISTANCE else None

    def _insert(self, item: Item, identity: UUID | None, cited: set[UUID]) -> None:
        summary = item.summary.strip()
        row = self._connection.execute(
            """
            INSERT INTO crm.items
              (kind, channel, conversation_id, identity_id, summary, due_at, due_hint, confidence)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id, ref, created_at
            """,
            (
                item.kind,
                self._channel,
                self._window.conversation_id,
                identity,
                summary,
                self._due(item),
                item.due_hint,
                item.confidence,
            ),
        ).fetchone()
        if row is None:
            raise RuntimeError("Could not insert the CRM item")
        self._link(row["id"], cited)
        self._event(row["id"], "extract", None, "open")
        self._known.append(
            Known(
                row["id"],
                row["ref"],
                item.kind,
                identity,
                summary,
                ItemState("open", item.kind, row["created_at"]),
                False,
                False,
                cited,
                frozenset(),
                frozenset(),
            )
        )

    def _merge(self, prior: Known, item: Item) -> bool:
        cited = {self._versions[alias].id for alias in item.sources}
        revised = bool(prior.edited & cited)
        if not revised and cited <= prior.sources:
            return False
        if revised:
            # The summary came from text its author has since replaced.
            prior.summary = item.summary.strip()
            prior.edited = frozenset()
            self._connection.execute(
                "UPDATE crm.items SET summary = %s, due_at = %s, due_hint = %s, confidence = %s "
                "WHERE id = %s",
                (prior.summary, self._due(item), item.due_hint, item.confidence, prior.id),
            )
        self._touch(prior.id)
        self._link(prior.id, cited)
        prior.sources |= cited
        status = prior.state.status
        self._event(prior.id, "refresh" if revised else "merge_sources", status, status)
        return True

    def _link(self, item: UUID, cited: set[UUID]) -> None:
        """Record citations, every privacy dependency and the revisions behind this result."""
        self._connection.execute(
            "INSERT INTO crm.item_sources (item_id, message_id) "
            "SELECT %s, unnest(%s::uuid[]) ON CONFLICT DO NOTHING",
            (item, sorted(cited)),
        )
        self._connection.execute(
            "INSERT INTO crm.item_dependencies (item_id, message_id) "
            "SELECT %s, unnest(%s::uuid[]) ON CONFLICT DO NOTHING",
            (item, [source.id for source in self._lineage.revisions]),
        )
        classified = self._lineage.classified
        self._connection.execute(
            """
            INSERT INTO crm.item_classification_sources
                (item_id, message_id, edited_at, quote_author_key, quote_ts_ms)
            SELECT %s, seen.message_id, seen.edited_at, seen.quote_author, seen.quoted_at
              FROM unnest(%s::uuid[], %s::timestamptz[], %s::text[], %s::bigint[])
                   AS seen(message_id, edited_at, quote_author, quoted_at)
            ON CONFLICT (item_id, message_id) DO UPDATE SET
                edited_at = EXCLUDED.edited_at,
                quote_author_key = EXCLUDED.quote_author_key,
                quote_ts_ms = EXCLUDED.quote_ts_ms
            """,
            (
                item,
                [source.id for source in classified],
                [source.edited_at for source in classified],
                [source.quote_author_key for source in classified],
                [source.quote_ts_ms for source in classified],
            ),
        )

    def _touch(self, item: UUID) -> None:
        self._connection.execute(
            "UPDATE crm.items SET updated_at = "
            "GREATEST(clock_timestamp(), updated_at + interval '1 microsecond') WHERE id = %s",
            (item,),
        )

    def _event(self, item: UUID, event: str, before: str | None, after: str) -> None:
        self._connection.execute(
            "INSERT INTO crm.item_events (item_id, actor, event, from_status, to_status) "
            "VALUES (%s, 'pipeline', %s, %s, %s)",
            (item, event, before, after),
        )

    def resolve(self, entry: Resolution) -> bool:
        ref = self._window.references[entry.ref]
        item = next(row for row in self._known if row.ref == ref)
        evidence = ResolutionEvidence(
            self._window.conversation_id,
            {alias: source.author for alias, source in self._window.sources.items()},
            self._window.new_sources,
            self._window.references,
        )
        advice = recommend(evidence, entry, self._obligation(item))
        if advice is None:
            return False
        order = self._order(item, [self._versions[alias].id for alias in entry.sources])
        if not order["later"]:
            return False
        # Authorship shows who may settle an item, not which one they meant. Closing needs a
        # reply to the item's own source, or no other item the same evidence could settle.
        linked = order["replies"] or not any(
            recommend(
                replace(evidence, references={entry.ref: other.ref}),
                entry,
                self._obligation(other),
            )
            for other in self._known
            if other.ref != ref
        )
        if entry.confidence >= MIN_CLOSE_CONFIDENCE and linked:
            action = Action.WITHDRAWN if advice == "maybe_withdrawn" else Action.AUTO_DONE
            item.state = record_transition(self._connection, item.id, item.state, action)
            return True
        if item.maybe_done:
            return False
        self._connection.execute("UPDATE crm.items SET maybe_done = true WHERE id = %s", (item.id,))
        self._touch(item.id)
        self._event(item.id, advice, item.state.status, item.state.status)
        item.maybe_done = True
        return True

    def _obligation(self, item: Known) -> Obligation:
        return Obligation(
            self._window.conversation_id, item.ref, item.state.status, item.kind, item.identity
        )

    def _order(self, item: Known, evidence: list[UUID]) -> DictRow:
        """Compare evidence with the request it settles and the owner's last reopening."""
        row = self._connection.execute(
            """
            WITH evidence AS (
                SELECT sent_at, quote_author_key, quote_ts_ms FROM ingest.messages
                 WHERE conversation_id = %(conversation)s AND id = ANY(%(evidence)s)
            ), request AS (
                SELECT source.sent_at, source.author_key, source.sent_ts_ms
                  FROM crm.item_sources link JOIN ingest.messages source
                    ON source.id = link.message_id AND source.conversation_id = %(conversation)s
                 WHERE link.item_id = %(item)s
            )
            SELECT COALESCE(
                       (SELECT max(sent_at) FROM evidence) >= (SELECT max(sent_at) FROM request)
                       AND (SELECT max(sent_at) FROM evidence) > COALESCE(
                           (SELECT max(at) FROM crm.item_events
                             WHERE item_id = %(item)s AND actor = 'user'
                               AND event IN ('reopen', 'undo')), '-infinity'), false) AS later,
                   EXISTS (SELECT 1 FROM evidence JOIN request
                            ON request.author_key = evidence.quote_author_key
                           AND request.sent_ts_ms = evidence.quote_ts_ms) AS replies
            """,
            {
                "conversation": self._window.conversation_id,
                "evidence": evidence,
                "item": item.id,
            },
        ).fetchone()
        if row is None:
            raise RuntimeError("Could not order the resolution evidence")
        return row
