"""Commit validated extraction results together with the acknowledgement of their work."""

from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import DictRow

from relance.crm.dedupe import Existing, Proposal, choose
from relance.crm.items import Action, ItemState, Status, record_transition
from relance.crm.resolution import Obligation, ResolutionEvidence, recommend
from relance.crm.rules import flag_done_reactions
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
    # Messages with unchanged text that were visible to the passes behind this item, and those
    # that were their new input. A visible message may still be waiting for its own pass.
    seen: frozenset[UUID] = field(repr=False)
    extracted: frozenset[UUID] = field(repr=False)
    # Cited messages whose text changed since this item last took it into account.
    edited: frozenset[UUID] = field(repr=False)
    # The citations the summary was written from, and who wrote them (None for the owner).
    # A merge adds a citation without changing the summary.
    origin: frozenset[UUID] = field(repr=False)
    authors: frozenset[str | None] = field(repr=False)
    # The origin messages that the owner wrote.
    owned: frozenset[UUID] = field(repr=False)

    @property
    def active(self) -> bool:
        return self.state.status in {"open", "snoozed"} and not self.redacted


@dataclass(frozen=True)
class Lineage:
    """Every message behind the prompt: the window, its examples and its open items."""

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
        if window.prompt["examples"] and not window.example_sources:
            # Without them the erasure of a message behind an example could not propagate.
            raise ValueError("Correction examples need source revisions before persistence")
        conversation = window.prompt["conversation"]
        request: ExtractionInput = {
            **window.prompt,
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
            examples = list(window.example_sources)
            if examples:
                verify_sources(
                    connection, window.conversation_id, examples, expired=window.expired_sources
                )
            known = _load(connection, window)
            shown = list(dict.fromkeys([*versions.values(), *examples]))
            lineage = _lineage(connection, window, known, shown)
            batch = _Batch(connection, window, scope["channel"], versions, known, lineage)
            items = batch.items(proposals.items)
            resolutions = sum(batch.resolve(entry) for entry in proposals.resolutions)
            if crm_enabled:
                # The owner may have reacted before the item, or its link to the message, existed.
                visible = [source.id for source in versions.values()]
                flag_done_reactions(connection, window.conversation_id, visible)
            candidates = stage_proposals(
                connection,
                window.conversation_id,
                versions,
                proposals.knowledge,
                lineage.revisions,
                [versions[alias] for alias in sorted(window.new_sources)],
            )
        return Written(items, resolutions, candidates)


def _load(connection: Connection, window: Window) -> list[Known]:
    """Lock the active and prompted items and any item built from a window message.

    Items closed since the oldest visible message are included: a reply may have meant one.
    """
    visible = [source.message_id for source in window.sources.values()]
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
               ARRAY(SELECT original.message_id FROM crm.item_extracted_sources original
                       JOIN ingest.messages source ON source.id = original.message_id
                      WHERE original.item_id = item.id
                        AND source.edited_at IS NOT DISTINCT FROM original.edited_at) AS extracted,
               ARRAY(SELECT original.message_id FROM crm.item_classification_sources original
                       JOIN crm.item_sources cited ON cited.item_id = original.item_id
                        AND cited.message_id = original.message_id
                       JOIN ingest.messages source ON source.id = original.message_id
                       LEFT JOIN crm.item_extracted_sources handled
                         ON handled.item_id = original.item_id
                        AND handled.message_id = original.message_id
                      WHERE original.item_id = item.id
                        AND source.edited_at IS DISTINCT FROM original.edited_at
                        AND (cited.origin OR handled.message_id IS NULL
                             OR source.edited_at IS DISTINCT FROM handled.edited_at)) AS edited,
               ARRAY(SELECT message_id FROM crm.item_sources
                      WHERE item_id = item.id AND origin) AS origin,
               -- An empty string marks a missing message, which matches nobody.
               ARRAY(SELECT CASE WHEN source.id IS NULL THEN ''
                                 WHEN NOT source.from_me THEN source.author_key END
                       FROM crm.item_sources cited
                       LEFT JOIN ingest.messages source ON source.id = cited.message_id
                      WHERE cited.item_id = item.id AND cited.origin) AS authors,
               ARRAY(SELECT source.id FROM crm.item_sources cited
                       JOIN ingest.messages source ON source.id = cited.message_id
                      WHERE cited.item_id = item.id AND cited.origin AND source.from_me) AS owned
          FROM crm.items item
         WHERE item.conversation_id = %s
           AND (item.status IN ('open', 'snoozed') OR item.ref = ANY(%s) OR item.closed_at > (
               SELECT min(sent_at) FROM ingest.messages WHERE id = ANY(%s)
           ) OR EXISTS (
               SELECT 1 FROM crm.item_sources
                WHERE item_id = item.id AND message_id = ANY(%s)
           ) OR EXISTS (
               SELECT 1 FROM crm.item_extracted_sources
                WHERE item_id = item.id AND message_id = ANY(%s)
           ))
         ORDER BY item.ref FOR UPDATE OF item
        """,
        (window.conversation_id, list(window.references.values()), visible, visible, visible),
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
            frozenset(row["extracted"]),
            frozenset(row["edited"]),
            frozenset(row["origin"]),
            frozenset(row["authors"]),
            frozenset(row["owned"]),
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
    for entry in window.prompt["open_items"]:
        item = by_ref.get(window.references[entry["ref"]])
        if (
            item is None
            or not item.active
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
        self._stored = list(known)
        self._opening = {prior.id: prior.state.status for prior in known}
        self._refreshed: set[int] = set()
        self._fresh = [versions[alias] for alias in sorted(window.new_sources)]
        self._messages = {
            row["mid"]: row for row in window.prompt["context"] + window.prompt["new"]
        }

    def items(self, items: list[Item]) -> int:
        # Proposals that repeat a stored text go first, so another one cannot take its item.
        ordered = sorted(
            items,
            key=lambda item: (
                not any(_same_text(prior.summary, item.summary) for prior in self._stored)
            ),
        )
        return sum(self._item(item) for item in ordered)

    def _item(self, item: Item) -> bool:
        if not self._surfaces(item):
            return False
        cited = {self._versions[alias].id for alias in item.sources}
        identity = self._window.participants[item.who]
        if self._replayed(item, identity, cited):
            return False
        ref = self._window.references[item.same_as] if item.same_as is not None else None
        named = next((prior for prior in self._known if prior.ref == ref), None)
        if named is not None and not _same_text(named.summary, item.summary):
            if named.ref in self._refreshed:
                # This output already rewrote that item. A second text is another request.
                ref = None
            elif named.edited & cited and not self._rewrites(named, item):
                # The edited message is not what the summary says, or not its author's to change.
                # Merging would hide the new text, so it becomes a separate item.
                self._cover(named.id)
                ref = None
        # Overlap alone does not identify an obligation, so it also needs the same text or an
        # explicit reference.
        matching = [
            prior
            for prior in self._known
            if not prior.redacted and (prior.ref == ref or _same_text(prior.summary, item.summary))
        ]
        if not any(
            prior.active
            and prior.sources & cited
            and (prior.kind, prior.identity) == (item.kind, identity)
            for prior in matching
        ):
            # A dismissal covers its messages whatever a later pass or an edit calls them.
            matching += [
                prior
                for prior in self._known
                if prior.state.status == "dismissed"
                and not prior.redacted
                and prior not in matching
            ]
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
                for prior in matching
            ],
        )
        if choice.disposition == "ignore":
            if choice.ref is not None:
                self._cover(next(row.id for row in self._known if row.ref == choice.ref))
            return False
        if choice.disposition == "merge":
            return self._merge(next(row for row in self._known if row.ref == choice.ref), item)
        for prior in self._known:
            if (
                (prior.state.status == "dismissed" or prior.state.resolution == "user")
                and not prior.redacted
                and (prior.kind, prior.identity) == (item.kind, identity)
                and prior.sources & cited
                and _same_text(prior.summary, item.summary)
            ):
                # Citing one more message does not make a request the owner closed a new one. An
                # item the pipeline closed may be asked for again because that was wrong.
                self._cover(prior.id)
                return False
        self._insert(item, identity, cited)
        return True

    def _replayed(self, item: Item, identity: UUID | None, cited: set[UUID]) -> bool:
        """Whether an earlier pass already reported on this evidence with its current text.

        Items added by this output do not count: one message can carry several obligations.
        """
        fresh = cited & {source.id for source in self._fresh}
        covering = [
            prior
            for prior in self._stored
            if fresh <= prior.extracted
            and cited - fresh <= prior.seen | prior.extracted
            and (
                prior.sources & cited
                or (
                    not prior.redacted
                    and (prior.kind, prior.identity) == (item.kind, identity)
                    and _same_text(prior.summary, item.summary)
                )
            )
        ]
        if any(not prior.redacted for prior in covering):
            return True
        # Redaction removed the texts but not the kind and person, so those narrow the match.
        # If an open item lost its text, let the proposals through to rebuild it.
        alike = [
            prior for prior in covering if (prior.kind, prior.identity) == (item.kind, identity)
        ]
        return bool(covering) and all(
            prior.state.status in {"done", "dismissed"} for prior in alike or covering
        )

    def _authors(self, item: Item) -> frozenset[str | None]:
        authors = (self._window.sources[alias].author for alias in item.sources)
        return frozenset(None if author is None else str(author) for author in authors)

    def _owned(self, item: Item) -> frozenset[UUID]:
        return frozenset(
            self._versions[alias].id
            for alias in item.sources
            if self._window.sources[alias].author is None
        )

    def _third_party(self, identity: UUID | None, authors: frozenset[str | None]) -> bool:
        """Whether text rests on someone in a group other than the owner and the counterparty."""
        return self._window.prompt["conversation"]["type"] != "direct" and bool(
            authors - {None, str(identity)}
        )

    def _rewrites(self, prior: Known, item: Item) -> bool:
        """Whether a proposal reports an edit of the very text behind an item's summary.

        An edit changes only its author's words. The other side's unchanged origin messages still
        support the old summary, so the new one must cite them too. The owner's unchanged words
        keep a commitment whatever the proposal cites.
        """
        cited = {self._versions[alias].id for alias in item.sources}
        changed = prior.edited & prior.origin & cited
        # A group's third person is refused below, so there are only two sides.
        editors = {source in prior.owned for source in changed}
        standing = {
            source
            for source in prior.origin - prior.edited
            if (source in prior.owned) not in editors
        }
        return (
            bool(changed)
            and standing <= cited
            and not (prior.kind == "commitment" and standing & prior.owned)
            and not self._third_party(prior.identity, prior.authors | self._authors(item))
        )

    def _surfaces(self, item: Item) -> bool:
        if item.confidence < MIN_CONFIDENCE or not item.directed_at_me or not item.summary.strip():
            return False
        return (
            self._window.prompt["conversation"]["type"] == "direct"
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
                ZoneInfo(self._window.prompt["timezone"]),
            )
            distance = abs(due - datetime.fromisoformat(self._window.prompt["now"]))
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
        self._link(row["id"], cited, origin=True)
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
                frozenset(),
                frozenset(cited),
                self._authors(item),
                self._owned(item),
            )
        )

    def _merge(self, prior: Known, item: Item) -> bool:
        cited = {self._versions[alias].id for alias in item.sources}
        revised = self._rewrites(prior, item)
        if not revised and cited <= prior.sources:
            self._cover(prior.id)
            return False
        if revised:
            # The summary came from text its author has since replaced.
            prior.summary = item.summary.strip()
            prior.edited -= cited
            prior.origin, prior.authors = frozenset(cited), self._authors(item)
            prior.owned = self._owned(item)
            self._refreshed.add(prior.ref)
            self._connection.execute(
                "UPDATE crm.items SET summary = %s, due_at = %s, due_hint = %s, confidence = %s "
                "WHERE id = %s",
                (prior.summary, self._due(item), item.due_hint, item.confidence, prior.id),
            )
        self._touch(prior.id)
        self._link(prior.id, cited, stale=prior.edited)
        if revised:
            self._connection.execute(
                "UPDATE crm.item_sources SET origin = message_id = ANY(%s) WHERE item_id = %s",
                (sorted(cited), prior.id),
            )
        prior.sources |= cited
        status = prior.state.status
        self._event(prior.id, "refresh" if revised else "merge_sources", status, status)
        return True

    def _cover(self, item: UUID) -> None:
        """Record that this pass took its new messages into account for an item."""
        self._connection.execute(
            """
            INSERT INTO crm.item_extracted_sources (item_id, message_id, edited_at)
            SELECT %s, fresh.message_id, fresh.edited_at
              FROM unnest(%s::uuid[], %s::timestamptz[]) AS fresh(message_id, edited_at)
            ON CONFLICT (item_id, message_id) DO UPDATE SET edited_at = EXCLUDED.edited_at
            """,
            (
                item,
                [source.id for source in self._fresh],
                [source.edited_at for source in self._fresh],
            ),
        )

    def _link(
        self,
        item: UUID,
        cited: set[UUID],
        *,
        origin: bool = False,
        stale: frozenset[UUID] = frozenset(),
    ) -> None:
        """Record citations, every privacy dependency and the revisions behind this result.

        Stale messages keep the revision behind the current summary, so their own pass can still
        tell that the text changed.
        """
        self._cover(item)
        self._connection.execute(
            "INSERT INTO crm.item_sources (item_id, message_id, origin) "
            "SELECT %s, unnest(%s::uuid[]), %s ON CONFLICT DO NOTHING",
            (item, sorted(cited), origin),
        )
        self._connection.execute(
            "INSERT INTO crm.item_dependencies (item_id, message_id) "
            "SELECT %s, unnest(%s::uuid[]) ON CONFLICT DO NOTHING",
            (item, [source.id for source in self._lineage.revisions]),
        )
        classified = [source for source in self._lineage.classified if source.id not in stale]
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
        advice = recommend(evidence, entry, self._obligation(item, item.state.status))
        if advice is None:
            return False
        order = self._order(item, [self._versions[alias].id for alias in entry.sources])
        if not order["later"]:
            return False
        # A re-run of these messages must not turn the settled request into a new item.
        self._cover(item.id)
        # Authorship shows who may settle an item, not which one they meant. Closing needs a
        # reply that identifies this item, or no other item the same evidence could settle.
        # Closing a rival after the reply was sent, here or by the owner, does not say which item
        # the reply meant.
        rivals = {
            other.id
            for other in self._known
            if other.ref != ref
            and recommend(
                replace(evidence, references={entry.ref: other.ref}),
                entry,
                self._obligation(other, self._status_at(other, order["sent"])),
            )
        }
        quoted = set(order["quoted"])
        # A quote speaks only for its own message. Any unquoted one may have meant a rival.
        linked = not order["astray"] and (
            not rivals if order["unquoted"] else item.id in quoted and not rivals & quoted
        )
        # A withdrawal never closes an item, whoever wrote it. The owner confirms it.
        if (
            advice == "maybe_done"
            and entry.confidence >= MIN_CLOSE_CONFIDENCE
            and linked
            and order["all_later"]
            and not order["waiting"]
            and self._authorized(item, entry)
        ):
            item.state = record_transition(self._connection, item.id, item.state, Action.AUTO_DONE)
            return True
        if item.maybe_done:
            return False
        self._connection.execute("UPDATE crm.items SET maybe_done = true WHERE id = %s", (item.id,))
        self._touch(item.id)
        self._event(item.id, advice, item.state.status, item.state.status)
        item.maybe_done = True
        return True

    def _status_at(self, item: Known, sent: datetime) -> Status:
        closed = item.state.closed_at
        if closed is not None and closed > sent:
            return "open"
        return self._opening.get(item.id, item.state.status)

    def _authorized(self, item: Known, entry: Resolution) -> bool:
        """Check the counterparty against stored authorship. The model alone chose that person."""
        if all(self._window.sources[alias].author is None for alias in entry.sources):
            return True
        return not self._third_party(item.identity, item.authors)

    def _obligation(self, item: Known, status: Status) -> Obligation:
        return Obligation(self._window.conversation_id, item.ref, status, item.kind, item.identity)

    def _order(self, item: Known, evidence: list[UUID]) -> DictRow:
        """Compare evidence with the request it settles and the owner's last word that it is open.

        A request dates from its last edit: earlier evidence answered another text. One newer
        message makes evidence worth showing, but only evidence that is all newer can close an
        item. Otherwise any new message would let an old reply count again.
        """
        row = self._connection.execute(
            """
            WITH evidence AS (
                SELECT sent_at, quote_author_key, quote_ts_ms, quote_lost
                  FROM ingest.messages
                 WHERE conversation_id = %(conversation)s AND id = ANY(%(evidence)s)
            ), request AS (
                SELECT GREATEST(source.sent_at, source.edited_at) AS stated_at
                  FROM crm.item_sources link JOIN ingest.messages source
                    ON source.id = link.message_id AND source.conversation_id = %(conversation)s
                 WHERE link.item_id = %(item)s
            ), waiting AS (
                -- Messages whose own pass has yet to run, so no item shows what they ask.
                SELECT author_key, sent_ts_ms, sent_at FROM ingest.messages
                 WHERE conversation_id = %(conversation)s AND NOT id = ANY(%(fresh)s) AND id IN (
                     SELECT message_id FROM core.extraction_pending
                      WHERE conversation_id = %(conversation)s
                     UNION ALL SELECT message_id FROM ingest.events
                      WHERE seq > (SELECT seq FROM core.extraction_cursor WHERE singleton))
            ), span AS (
                SELECT min(sent_at) AS first, max(sent_at) AS last,
                       (SELECT max(stated_at) FROM request) AS stated,
                       COALESCE((SELECT max(at) FROM crm.item_events
                                  WHERE item_id = %(item)s AND actor = 'user'
                                    AND event IN ('reopen', 'undo', 'still_open')),
                                '-infinity') AS reopened,
                       bool_or(quote_author_key IS NULL) AS unquoted
                  FROM evidence
            )
            SELECT COALESCE(span.last >= span.stated AND span.last > span.reopened, false) AS later,
                   COALESCE(span.first >= span.stated AND span.first > span.reopened, false)
                       AS all_later,
                   span.first AS sent,
                   span.unquoted,
                   -- Each cited message may answer an earlier one that is still waiting. Its own
                   -- quote rules that out, unless the quoted message itself is waiting.
                   EXISTS (SELECT 1 FROM waiting JOIN evidence
                               ON CASE WHEN evidence.quote_author_key IS NULL
                                       THEN waiting.sent_at <= evidence.sent_at
                                       ELSE waiting.author_key = evidence.quote_author_key
                                        AND waiting.sent_ts_ms = evidence.quote_ts_ms
                                  END) AS waiting,
                   -- A quote of anything but this item's own messages points elsewhere. So does
                   -- one whose target was erased or never stored.
                   EXISTS (SELECT 1 FROM evidence WHERE evidence.quote_lost OR (
                            evidence.quote_author_key IS NOT NULL AND NOT EXISTS (
                                SELECT 1 FROM ingest.messages source
                                  JOIN crm.item_sources link ON link.message_id = source.id
                                 WHERE source.conversation_id = %(conversation)s
                                   AND source.author_key = evidence.quote_author_key
                                   AND source.sent_ts_ms = evidence.quote_ts_ms
                                   AND link.item_id = %(item)s
                            ))) AS astray,
                   ARRAY(SELECT DISTINCT link.item_id FROM evidence
                           JOIN ingest.messages source
                             ON source.conversation_id = %(conversation)s
                            AND source.author_key = evidence.quote_author_key
                            AND source.sent_ts_ms = evidence.quote_ts_ms
                           JOIN crm.item_sources link ON link.message_id = source.id) AS quoted
              FROM span
            """,
            {
                "conversation": self._window.conversation_id,
                "evidence": evidence,
                "item": item.id,
                "fresh": [source.id for source in self._fresh],
            },
        ).fetchone()
        if row is None:
            raise RuntimeError("Could not order the resolution evidence")
        return row
