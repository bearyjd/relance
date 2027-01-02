"""Server-rendered owner UI. Network access is limited to the private discovery route."""

import asyncio
import hashlib
import logging
import os
import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Protocol, cast
from urllib.parse import parse_qs, urlencode
from uuid import UUID

import httpx2
import psycopg
from anyio import to_thread
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi import Path as RoutePath
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg.rows import DictRow
from starlette.middleware.trustedhost import TrustedHostMiddleware

from relance.channels import channel_tag
from relance.crm.corrections import CorrectionStore
from relance.crm.items import Action, InvalidTransition, ItemNotFound, ItemStore
from relance.crm.lanes import context, initials, lanes
from relance.crm.people import (
    CIRCLES,
    SHOWS,
    SORTS,
    TIER_FILTERS,
    TIERS,
    Person,
    arrange,
    parse_profile,
    reach_out,
)
from relance.crm.people import FIELDS as PROFILE_FIELDS
from relance.db import audit
from relance.db.fields import FieldProtector, InvalidProtectedField
from relance.extraction.budget import CallBudget, daily_calls
from relance.extraction.evaluation import KINDS
from relance.extraction.examples import Feedback
from relance.extraction.queue import ExtractionQueue
from relance.extraction.schedule import ZONE
from relance.ingest.envelope import ConversationType, Json
from relance.ingest.identity import ContactBook, ContactConflict
from relance.ingest.store import IngestStore
from relance.ingest.whatsapp_export import (
    MAX_BYTES,
    AmbiguousDateOrder,
    DateOrder,
    Export,
    ExportError,
    parse_export,
)
from relance.ingest.whatsapp_import import (
    MAX_PARTICIPANTS,
    ImportRefused,
    ImportUnavailable,
    import_export,
    last_import,
    participants,
)
from relance.knowledge.candidates import Action as KnowledgeAction
from relance.knowledge.candidates import (
    CandidateNotFound,
    CandidateStore,
    CandidateText,
    InvalidDecision,
)
from relance.logs import log_event

from .auth import DEVICE_LIFETIME, LIFETIME, InactiveSession, Sessions
from .contacts import Connection, Contacts, ContactUnavailable
from .item_views import VIEWS, ItemViews
from .knowledge_views import KnowledgeViews, candidate_cursor, note_cursor
from .label_file import LabelFile, LabelFileError
from .labelling import (
    FIELDS as LABEL_FIELDS,
)
from .labelling import (
    ITEM_ROWS,
    KNOWLEDGE_KINDS,
    KNOWLEDGE_ROWS,
    OPEN_ROWS,
    OUTCOMES,
    InvalidLabel,
    Labelling,
    LabelUnavailable,
    SegmentChanged,
)
from .merges import Merges
from .purges import KINDS as PURGE_KINDS
from .purges import PurgeBusy, PurgeChanged, Purges, PurgeUnavailable
from .search import Matches, SearchStore, SearchTimedOut, SearchUnavailable, normalize
from .uploads import Upload, Uploads, multipart

logger = logging.getLogger(__name__)
ROOT = Path(__file__).parent
SESSION = "__Host-relance-session"
LOGIN_CSRF = "__Host-relance-login"
DEVICE = "__Host-relance-device"
MAX_FORM = 8192
UPLOAD_SECONDS = 300
DATE_ORDERS: dict[str, DateOrder] = {"dmy": "dmy", "mdy": "mdy"}
CORRECTIONS: dict[Action, tuple[Feedback, str]] = {
    Action.DONE: ("done", "Completed by the owner"),
    Action.NOT_A_TASK: ("not_a_task", "Not a task"),
    Action.WRONG: ("wrong", "Incorrect extraction"),
}
CANDIDATE_REFUSALS = {
    "changed": "This candidate changed since you opened the page. Reload it.",
    "expired": "This candidate is past its 30-day review window.",
    "rejected_match": "Matching text was rejected. Undo it under Rejected first.",
    "sources": (
        "Its sources changed or can no longer be verified. Reject it or wait for the next "
        "extraction."
    ),
    "deleted": "A source of this candidate was deleted, so it can no longer be changed.",
    "state": "That action is not available for this candidate now.",
}
RECONCILE_SECONDS = 60
# Conversations offered on one settings page. A name search finds the rest.
MAX_OFFERED = 100
PEOPLE_PER_PAGE = 50
# Cards shown in a lane before "show more", and at most behind it.
LANE_SHOWN = 4
LANE_MORE = 30


class Discovery(Protocol):
    async def list_conversations(self) -> list[Json]: ...


class GatewayDiscovery:
    def __init__(self, origin: str, token: str) -> None:
        self.origin = origin
        self._token = token

    async def list_conversations(self) -> list[Json]:
        # The gateway allows each of its two listings a minute.
        async with httpx2.AsyncClient(base_url=self.origin, timeout=130, trust_env=False) as client:
            result = await client.get(
                "/conversations",
                headers={"Authorization": f"Bearer {self._token}"},
            )
            result.raise_for_status()
            rows = result.json()
        if not isinstance(rows, list):
            raise ValueError("Gateway listing unavailable")
        return [
            {"id": row["id"], "type": row["type"], "name": row["name"]}
            for row in rows
            if isinstance(row, dict)
            and row.get("type") in ("direct", "group")
            and isinstance(row.get("id"), str)
            and isinstance(row.get("name"), str)
        ]


def equivalent(value: str, expected: str) -> bool:
    return bool(expected) and secrets.compare_digest(value.encode(), expected.encode())


async def form(request: Request, fields: set[str], *, max_bytes: int = MAX_FORM) -> dict[str, str]:
    if request.headers.get("content-type", "").partition(";")[0] != (
        "application/x-www-form-urlencoded"
    ):
        raise HTTPException(status_code=415, detail="Expected a form submission")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            raise HTTPException(status_code=413, detail="Form too large")
        body.extend(chunk)
    try:
        values = parse_qs(
            body.decode(),
            max_num_fields=len(fields),
            strict_parsing=True,
            keep_blank_values=True,
            errors="strict",
        )
    except (UnicodeError, ValueError):
        raise HTTPException(status_code=422, detail="Invalid form") from None
    if values.keys() != fields or any(len(value) != 1 for value in values.values()):
        raise HTTPException(status_code=422, detail="Invalid form")
    return {key: values[key][0] for key in fields}


SUGGEST_NOTICES = {
    "requested": "Writing a suggestion. It will arrive in your Note to Self.",
    "pending": "A suggestion is already being written. It will arrive in your Note to Self.",
    "no_chat": "There are no messages in a direct chat with them that is switched on.",
    "off": "No model is switched on, so there are no suggestions.",
}


def create_app(
    store: IngestStore,
    sessions: Sessions,
    discovery: Discovery,
    allowed_hosts: list[str],
    *,
    item_views: ItemViews | None = None,
    items: ItemStore | None = None,
    search: SearchStore | None = None,
    contacts: Contacts | None = None,
    corrections: CorrectionStore | None = None,
    knowledge_views: KnowledgeViews | None = None,
    candidates: CandidateStore | None = None,
    protector: FieldProtector | None = None,
    labelling: Labelling | None = None,
    merges: Merges | None = None,
    purges: Purges | None = None,
    bridge: bool = False,
    queue: ExtractionQueue | None = None,
    budget: CallBudget | None = None,
) -> FastAPI:
    if not allowed_hosts or any(not host or "*" in host for host in allowed_hosts):
        raise ValueError("Configure explicit web hostnames")

    async def reconcile_labels(store: Labelling) -> None:
        while True:
            try:
                await asyncio.to_thread(store.reconcile)
            except Exception as error:  # the loop must survive; details may carry private text
                log_event(logger, logging.WARNING, "label_recheck_failed", error=type(error))
            await asyncio.sleep(RECONCILE_SECONDS)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        task = None if labelling is None else asyncio.create_task(reconcile_labels(labelling))
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.mount("/assets", StaticFiles(directory=ROOT / "static"), name="assets")
    templates = Jinja2Templates(directory=ROOT / "templates")
    templates.env.filters["channel_tag"] = channel_tag
    templates.env.filters["initials"] = initials
    templates.env.globals["circles"] = CIRCLES
    # One password check at a time for each limit, so strangers cannot keep the owner waiting.
    login_locks = {known: asyncio.Lock() for known in (False, True)}
    uploads = Uploads()
    upload_lock = asyncio.Lock()

    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts, www_redirect=False)

    @app.middleware("http")
    async def response_headers(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        try:
            response = await call_next(request)
        except (psycopg.Error, InvalidProtectedField, LabelFileError) as error:
            log_event(logger, logging.WARNING, "storage_unavailable", error=type(error))
            response = Response("Relance storage unavailable", status_code=503)
        except InactiveSession:
            response = Response("Sign in first", status_code=401)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'self'; form-action 'self'; "
            "base-uri 'none'; frame-ancestors 'none'"
        )
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def display(request: Request, name: str, *, status: int = 200, **context: object) -> Response:
        return templates.TemplateResponse(
            request,
            name,
            {
                "items_enabled": item_views is not None,
                "search_enabled": search is not None,
                "contacts_enabled": contacts is not None,
                "merges_enabled": merges is not None,
                "knowledge_enabled": knowledge_views is not None,
                "labelling_enabled": labelling is not None,
                "purges_enabled": purges is not None,
                **context,
            },
            status_code=status,
        )

    async def session(request: Request) -> str | None:
        token = request.cookies.get(SESSION, "")
        return token if await asyncio.to_thread(sessions.active, token) else None

    async def authorized_form(
        request: Request, fields: set[str], *, max_bytes: int = MAX_FORM
    ) -> tuple[str, dict[str, str]]:
        token = await session(request)
        if token is None:
            raise HTTPException(status_code=401, detail="Sign in first")
        fields_with_csrf = await form(request, fields | {"csrf"}, max_bytes=max_bytes)
        if not equivalent(fields_with_csrf.pop("csrf"), sessions.csrf(token)):
            raise HTTPException(status_code=403, detail="Invalid form token")
        return token, fields_with_csrf

    def login_page(request: Request, *, denied: bool = False) -> Response:
        # Keep a challenge the browser already has, so a second tab does not spoil the first.
        challenge = request.cookies.get(LOGIN_CSRF, "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge):
            challenge = secrets.token_urlsafe(32)
        response = display(
            request,
            "login.html",
            status=401 if denied else 200,
            title="Sign in",
            challenge=challenge,
            denied=denied,
        )
        response.set_cookie(
            LOGIN_CSRF,
            challenge,
            max_age=600,
            secure=True,
            httponly=True,
            samesite="lax",
        )
        return response

    @app.get("/healthz")
    def health() -> dict[str, str]:
        if not sessions.ready():
            raise HTTPException(status_code=503, detail="Web database unavailable")
        return {"status": "ok"}

    @app.get("/login")
    async def login(request: Request) -> Response:
        if await session(request):
            return RedirectResponse("/", 303)
        return login_page(request)

    @app.post("/login")
    async def login_submit(request: Request) -> Response:
        values = await form(request, {"csrf", "password"})
        if not equivalent(values["csrf"], request.cookies.get(LOGIN_CSRF, "")):
            raise HTTPException(status_code=403, detail="Invalid form token")
        known = equivalent(request.cookies.get(DEVICE, ""), sessions.device_token())
        if login_locks[known].locked():
            raise HTTPException(status_code=429, detail="Try again shortly")
        async with login_locks[known]:
            if not await asyncio.to_thread(sessions.take_attempt, known_device=known):
                raise HTTPException(status_code=429, detail="Try again shortly")
            if not await to_thread.run_sync(sessions.password_matches, values["password"]):
                await asyncio.to_thread(sessions.record_failure, known_device=known)
                return login_page(request, denied=True)
            await asyncio.to_thread(sessions.clear_attempts, known_device=known)
            previous = await session(request)
            if previous:
                await asyncio.to_thread(sessions.revoke, previous)
            token = await asyncio.to_thread(sessions.create, known_device=known)
        response = RedirectResponse("/", 303)
        response.delete_cookie(LOGIN_CSRF, secure=True, httponly=True, samesite="lax")
        response.set_cookie(
            SESSION,
            token,
            max_age=LIFETIME,
            secure=True,
            httponly=True,
            samesite="lax",
        )
        response.set_cookie(
            DEVICE,
            sessions.device_token(),
            max_age=DEVICE_LIFETIME,
            secure=True,
            httponly=True,
            samesite="lax",
        )
        return response

    @app.post("/logout")
    async def logout(request: Request) -> Response:
        token, _ = await authorized_form(request, set())
        uploads.clear()
        await asyncio.to_thread(sessions.revoke, token)
        response = RedirectResponse("/login", 303)
        response.delete_cookie(SESSION, secure=True, httponly=True, samesite="lax")
        return response

    def home(request: Request, views: Contacts, token: str) -> Response:
        picked = sessions.authorized_write(token, views.reconnect)

        def render(people: list[Person]) -> Response:
            now = views.now()
            old = next((person for person in people if person.id == picked), None)
            found = lanes(people, now, left_out=picked)
            return display(
                request,
                "home.html",
                title="Who to get back to",
                csrf=sessions.csrf(token),
                reconnect=old,
                lanes=(
                    ("Overdue", found.overdue),
                    ("This week", found.week),
                    ("Later", found.later),
                ),
                older=found.older,
                context=context,
                shown=LANE_SHOWN,
                most=LANE_MORE,
                zone=ZONE,
            )

        return sessions.authorized_read(token, lambda tx: views.render_index(tx, render))

    @app.get("/")
    async def landing(request: Request) -> Response:
        token = await session(request)
        if token is None:
            return RedirectResponse("/login", 303)
        if contacts is None:
            return await conversations_page(request, token)
        return await asyncio.to_thread(home, request, contacts, token)

    @app.get("/conversations")
    async def inbox(request: Request) -> Response:
        token = await session(request)
        if token is None:
            return RedirectResponse("/login", 303)
        return await conversations_page(request, token)

    async def conversations_page(request: Request, token: str) -> Response:
        rows = await asyncio.to_thread(store.configured_conversations)
        return display(
            request,
            "inbox.html",
            title="Conversations",
            csrf=sessions.csrf(token),
            conversations=[row for row in rows if row["enabled"]],
        )

    @app.get("/conversations/{conversation}")
    @app.get("/conversations/{conversation}/messages/{source}")
    async def messages(
        request: Request, conversation: UUID, source: UUID | None = None
    ) -> Response:
        token = await session(request)
        if token is None:
            return RedirectResponse("/login", 303)
        rows = await asyncio.to_thread(store.configured_conversations)
        row = next((row for row in rows if row["id"] == conversation and row["enabled"]), None)
        if row is None:
            raise HTTPException(status_code=404, detail="Conversation unavailable")
        if source is None:
            history = await asyncio.to_thread(store.messages, conversation, 100)
        else:
            history = await asyncio.to_thread(store.messages, conversation, 1, only=source)
        if history is None or (source is not None and not history):
            raise HTTPException(status_code=404, detail="Conversation unavailable")
        for message in history:
            message["sent_at"] = message["sent_at"].astimezone(UTC)
        return display(
            request,
            "messages.html",
            title=channel_tag(row.get("channel")) + row["title"],
            csrf=sessions.csrf(token),
            messages=history,
        )

    @app.get("/items")
    async def list_items(request: Request, view: str = "today", feedback: str = "") -> Response:
        token = await session(request)
        if token is None:
            return RedirectResponse("/login", 303)
        if item_views is None or view not in VIEWS:
            raise HTTPException(status_code=404, detail="Item view unavailable")
        rows = await asyncio.to_thread(item_views.list_rows, view)
        return display(
            request,
            "items.html",
            title=VIEWS[view],
            csrf=sessions.csrf(token),
            views=VIEWS,
            current_view=view,
            items=rows[:100],
            overflow=len(rows) > 100,
            feedback_unavailable=corrections is not None and feedback == "unavailable",
        )

    @app.get("/i/{ref}")
    async def item_page(
        request: Request, ref: Annotated[int, RoutePath(ge=1, le=2**63 - 1)]
    ) -> Response:
        token = await session(request)
        if token is None:
            return RedirectResponse("/login", 303)
        rows = [] if item_views is None else await asyncio.to_thread(item_views.find, ref)
        if not rows:
            raise HTTPException(status_code=404, detail="Item unavailable")
        return display(
            request,
            "items.html",
            title=f"Item {ref}",
            csrf=sessions.csrf(token),
            views=VIEWS,
            items=rows,
        )

    @app.post("/items/{conversation}/{ref}")
    async def change_item(
        request: Request, conversation: UUID, ref: Annotated[int, RoutePath(ge=1, le=2**63 - 1)]
    ) -> Response:
        token, values = await authorized_form(request, {"action", "version", "evidence"})
        if items is None:
            raise HTTPException(status_code=404, detail="Item unavailable")
        owner_actions = {
            action.value: action
            for action in (
                Action.DONE,
                Action.SNOOZE,
                Action.UNSNOOZE,
                Action.NOT_A_TASK,
                Action.WRONG,
                Action.UNDO,
            )
        }
        action = owner_actions.get(values["action"])
        if action is None and values["action"] != "still_open":
            raise HTTPException(status_code=422, detail="Unknown item action")
        try:
            shown_at = datetime.fromisoformat(values["version"])
            if (
                shown_at.utcoffset() is None
                or re.fullmatch(r"[0-9a-f]{64}", values["evidence"]) is None
            ):
                raise ValueError
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid item revision") from None
        until = datetime.now(UTC) + timedelta(hours=24) if action == Action.SNOOZE else None

        def apply(transaction: psycopg.Connection[DictRow]) -> bool:
            if action is None:
                items.keep_open(
                    conversation,
                    ref,
                    transaction=transaction,
                    expected_updated_at=shown_at,
                    expected_sources=values["evidence"],
                )
                return True
            items.apply_owner_action(
                conversation,
                ref,
                action,
                until=until,
                transaction=transaction,
                expected_updated_at=shown_at,
                expected_sources=values["evidence"],
            )
            feedback = CORRECTIONS.get(action)
            return (
                corrections.record(transaction, conversation, ref, *feedback)
                if corrections is not None and feedback is not None
                else True
            )

        try:
            recorded = await asyncio.to_thread(sessions.authorized_write, token, apply)
        except ItemNotFound:
            raise HTTPException(status_code=404, detail="Item unavailable") from None
        except InvalidTransition:
            raise HTTPException(status_code=409, detail="Item state changed") from None
        return RedirectResponse("/items" if recorded else "/items?feedback=unavailable", 303)

    def show_search(
        request: Request,
        token: str,
        *,
        term: str = "",
        selected: UUID | None = None,
        results: Matches | None = None,
        conversations: list[dict[str, object]],
    ) -> Response:
        if search is None:
            raise HTTPException(status_code=404, detail="Search unavailable")
        return display(
            request,
            "search.html",
            title="Search",
            csrf=sessions.csrf(token),
            conversations=conversations,
            term=term,
            selected=selected,
            results=results,
        )

    @app.get("/search")
    async def search_page(request: Request) -> Response:
        token = await session(request)
        if token is None:
            return RedirectResponse("/login", 303)
        conversations = await asyncio.to_thread(store.configured_conversations)
        return show_search(
            request, token, conversations=[row for row in conversations if row["enabled"]]
        )

    @app.post("/search")
    async def search_submit(request: Request) -> Response:
        token, values = await authorized_form(request, {"term", "conversation"})
        if search is None:
            raise HTTPException(status_code=404, detail="Search unavailable")
        try:
            selected = UUID(values["conversation"]) if values["conversation"] else None
            term = normalize(values["term"])
        except ValueError:
            raise HTTPException(
                status_code=422, detail="Invalid search term or conversation"
            ) from None
        try:
            return await asyncio.to_thread(
                search.render,
                term,
                selected,
                lambda results, conversations: show_search(
                    request,
                    token,
                    term=values["term"],
                    selected=selected,
                    results=results,
                    conversations=conversations,
                ),
            )
        except SearchUnavailable:
            raise HTTPException(status_code=404, detail="Conversation unavailable") from None
        except SearchTimedOut:
            raise HTTPException(status_code=503, detail="Search timed out") from None

    async def people_page(
        request: Request,
        arranged: Callable[[list[Person], date], list[Person]],
        name: str,
        title: str,
        page: int,
        query: dict[str, str],
    ) -> Response:
        token = await session(request)
        if token is None:
            return RedirectResponse("/login", 303)
        if contacts is None:
            raise HTTPException(status_code=404, detail="Contacts unavailable")

        def render(rows: list[Person]) -> Response:
            today = contacts.today()
            found = arranged(rows, today)
            start = (page - 1) * PEOPLE_PER_PAGE

            def link(number: int) -> str:
                kept = {key: value for key, value in query.items() if value}
                return "?" + urlencode({**kept, "page": number})

            return display(
                request,
                name,
                title=title,
                csrf=sessions.csrf(token),
                people=found[start : start + PEOPLE_PER_PAGE],
                total=len(found),
                page=page,
                previous=link(page - 1) if page > 1 else None,
                following=link(page + 1) if start + PEOPLE_PER_PAGE < len(found) else None,
                today=today,
                zone=ZONE,
                tiers=TIERS,
                shows=SHOWS,
                tier_filters=TIER_FILTERS,
                sorts=SORTS,
                query=query,
            )

        return await asyncio.to_thread(
            sessions.authorized_read, token, lambda tx: contacts.render_index(tx, render)
        )

    @app.get("/contacts")
    async def contact_index(
        request: Request,
        q: Annotated[str, Query(max_length=100)] = "",
        show: str = "",
        tier: str = "",
        sort: str = "name",
        page: Annotated[int, Query(ge=1, le=100_000)] = 1,
    ) -> Response:
        if show not in SHOWS or tier not in TIER_FILTERS or sort not in SORTS:
            raise HTTPException(status_code=422, detail="Unknown filter")
        return await people_page(
            request,
            lambda rows, today: arrange(rows, today, term=q, show=show, tier=tier, sort=sort),
            "contacts.html",
            "People",
            page,
            {"q": q, "show": show, "tier": tier, "sort": sort},
        )

    # Declared before /contacts/{contact}, which would otherwise take the path.
    @app.get("/contacts/reach-out")
    async def reach_out_page(
        request: Request, page: Annotated[int, Query(ge=1, le=100_000)] = 1
    ) -> Response:
        return await people_page(request, reach_out, "reach_out.html", "Reach out", page, {})

    async def show_contact(
        request: Request, lookup: Callable[[Contacts, Connection], UUID]
    ) -> Response:
        token = await session(request)
        if token is None:
            return RedirectResponse("/login", 303)
        if contacts is None:
            raise HTTPException(status_code=404, detail="Contact unavailable")
        try:
            return await asyncio.to_thread(
                sessions.authorized_read,
                token,
                lambda tx: contacts.render(
                    tx,
                    lookup(contacts, tx),
                    lambda page: display(
                        request,
                        "contact.html",
                        title=page.contact["display_name"],
                        csrf=sessions.csrf(token),
                        contact_id=page.contact["id"],
                        page=page,
                        zone=ZONE,
                        tiers=TIERS,
                        notice=SUGGEST_NOTICES.get(request.query_params.get("suggest", "")),
                    ),
                ),
            )
        except ContactUnavailable:
            raise HTTPException(status_code=404, detail="Contact unavailable") from None

    def require_merges() -> Merges:
        if merges is None:
            raise HTTPException(status_code=404, detail="Merge suggestions unavailable")
        return merges

    # Declared before /contacts/{contact}, which would otherwise take the path.
    @app.get("/contacts/suggestions")
    async def merge_page(request: Request) -> Response:
        token = await session(request)
        if token is None:
            return RedirectResponse("/login", 303)
        views = require_merges()

        def render(tx: Connection) -> Response:
            return display(
                request,
                "merges.html",
                title="Merge suggestions",
                csrf=sessions.csrf(token),
                page=views.page(tx),
            )

        return await asyncio.to_thread(sessions.authorized_read, token, render)

    async def change_merge(token: str, change: Callable[[Connection], None]) -> Response:
        try:
            await asyncio.to_thread(sessions.authorized_write, token, change)
        except ContactConflict as refused:  # fixed messages: no names or message text
            raise HTTPException(status_code=409, detail=str(refused)) from None
        return RedirectResponse("/contacts/suggestions", 303)

    @app.post("/contacts/suggestions/{decision}")
    async def merge_decision(request: Request, decision: str) -> Response:
        token, values = await authorized_form(request, {"whatsapp", "signal"})
        views = require_merges()
        decide = {"confirm": views.confirm, "dismiss": views.dismiss}.get(decision)
        if decide is None:
            raise HTTPException(status_code=404, detail="Unknown decision")
        try:
            whatsapp, signal = UUID(values["whatsapp"]), UUID(values["signal"])
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid contact") from None
        return await change_merge(token, lambda tx: decide(tx, whatsapp, signal))

    @app.post("/contacts/merges/{merge_id}/undo")
    async def merge_undo(
        request: Request, merge_id: Annotated[int, RoutePath(ge=1, le=2**63 - 1)]
    ) -> Response:
        token, _ = await authorized_form(request, set())
        views = require_merges()
        return await change_merge(token, lambda tx: views.undo(tx, merge_id))

    @app.get("/contacts/by-item/{ref}")
    async def item_contact(request: Request, ref: int) -> Response:
        return await show_contact(request, lambda views, tx: views.contact_for_item(tx, ref))

    @app.get("/p/{ref}")
    async def person_link(
        request: Request, ref: Annotated[int, RoutePath(ge=1, le=2**63 - 1)]
    ) -> Response:
        return await show_contact(request, lambda views, tx: views.contact_for_number(tx, ref))

    @app.get("/contacts/{contact}")
    async def contact_page(request: Request, contact: UUID) -> Response:
        return await show_contact(request, lambda _views, _tx: contact)

    @app.post("/contacts/{contact}/vip")
    async def contact_vip(request: Request, contact: UUID) -> Response:
        token, values = await authorized_form(request, {"vip"})
        if values["vip"] not in {"on", "off"}:
            raise HTTPException(status_code=422, detail="Invalid VIP setting")
        if contacts is None:
            raise HTTPException(status_code=404, detail="Contact unavailable")
        try:
            await asyncio.to_thread(
                sessions.authorized_write,
                token,
                lambda txn: contacts.set_vip(txn, contact, values["vip"] == "on"),
            )
        except ContactUnavailable:
            raise HTTPException(status_code=404, detail="Contact unavailable") from None
        return RedirectResponse(f"/contacts/{contact}", 303)

    @app.post("/contacts/{contact}/profile")
    async def contact_profile(request: Request, contact: UUID) -> Response:
        # Notes of 4000 characters can take twelve bytes each in a form.
        token, values = await authorized_form(request, set(PROFILE_FIELDS), max_bytes=80_000)
        if contacts is None:
            raise HTTPException(status_code=404, detail="Contact unavailable")
        try:
            profile = parse_profile(values)
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid profile") from None
        try:
            await asyncio.to_thread(
                sessions.authorized_write,
                token,
                lambda txn: contacts.save_profile(txn, contact, profile),
            )
        except ContactUnavailable:
            raise HTTPException(status_code=404, detail="Contact unavailable") from None
        return RedirectResponse(f"/contacts/{contact}", 303)

    async def change_person(
        token: str, contact: UUID, change: Callable[[Contacts, Connection], None], then: str
    ) -> Response:
        if contacts is None:
            raise HTTPException(status_code=404, detail="Contact unavailable")
        views = contacts
        try:
            await asyncio.to_thread(
                sessions.authorized_write, token, lambda txn: change(views, txn)
            )
        except ContactUnavailable:
            raise HTTPException(status_code=404, detail="Contact unavailable") from None
        return RedirectResponse(then, 303)

    @app.post("/contacts/{contact}/suggest")
    async def contact_suggest(request: Request, contact: UUID) -> Response:
        token, _ = await authorized_form(request, set())
        if contacts is None:
            raise HTTPException(status_code=404, detail="Contact unavailable")
        views = contacts
        try:
            code = await asyncio.to_thread(
                sessions.authorized_write, token, lambda txn: views.suggest(txn, contact)
            )
        except ContactUnavailable:
            raise HTTPException(status_code=404, detail="Contact unavailable") from None
        # Only a fixed word goes into the address.
        word = code if code in SUGGEST_NOTICES else "requested"
        return RedirectResponse(f"/contacts/{contact}?suggest={word}", 303)

    @app.post("/contacts/{contact}/circle")
    async def contact_circle(request: Request, contact: UUID) -> Response:
        token, values = await authorized_form(request, {"circle"})
        if values["circle"] not in {"", *CIRCLES}:
            raise HTTPException(status_code=422, detail="Unknown circle")
        return await change_person(
            token,
            contact,
            lambda views, tx: views.set_circle(tx, contact, values["circle"]),
            f"/contacts/{contact}",
        )

    async def seen_form(request: Request) -> tuple[str, datetime | None]:
        """The form token, and their latest message on the page the button was pressed on."""
        token, values = await authorized_form(request, {"seen"})
        if not values["seen"]:
            return token, None
        try:
            seen = datetime.fromisoformat(values["seen"])
            if seen.utcoffset() is None:
                raise ValueError
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid page revision") from None
        return token, seen

    @app.post("/contacts/{contact}/talked")
    async def contact_talked(request: Request, contact: UUID) -> Response:
        token, seen = await seen_form(request)
        return await change_person(
            token,
            contact,
            lambda views, tx: views.talked(tx, contact, seen),
            f"/contacts/{contact}",
        )

    @app.post("/contacts/{contact}/later")
    async def contact_later(request: Request, contact: UUID) -> Response:
        token, seen = await seen_form(request)
        return await change_person(
            token, contact, lambda views, tx: views.later(tx, contact, seen), "/"
        )

    @app.post("/contacts/{contact}/dismiss-reconnect")
    async def dismiss_reconnect(request: Request, contact: UUID) -> Response:
        token, _ = await authorized_form(request, set())
        return await change_person(
            token, contact, lambda views, tx: views.dismiss_reconnect(tx, contact), "/"
        )

    @app.post("/contacts/{contact}/notes")
    async def contact_note(request: Request, contact: UUID) -> Response:
        token, values = await authorized_form(
            request, {"subject", "body", "conversation"}, max_bytes=52_000
        )
        if contacts is None:
            raise HTTPException(status_code=404, detail="Contact unavailable")
        try:
            scope = UUID(values["conversation"])
            await asyncio.to_thread(
                sessions.authorized_write,
                token,
                lambda txn: contacts.note(txn, contact, scope, values["subject"], values["body"]),
            )
        except ContactUnavailable:
            raise HTTPException(status_code=404, detail="Contact unavailable") from None
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid contact note") from None
        return RedirectResponse(f"/contacts/{contact}", 303)

    @app.get("/knowledge")
    @app.get("/notes")
    async def knowledge_page(
        request: Request, view: str = "pending", after: str | None = None
    ) -> Response:
        token = await session(request)
        if token is None:
            return RedirectResponse("/login", 303)
        if knowledge_views is None:
            raise HTTPException(status_code=404, detail="Knowledge unavailable")
        if request.url.path == "/notes":
            older = None
            if after is not None:
                try:
                    older = note_cursor(after)
                except ValueError:
                    raise HTTPException(status_code=404, detail="Page unavailable") from None
            return await asyncio.to_thread(
                sessions.authorized_read,
                token,
                lambda tx: knowledge_views.render_notes(
                    tx,
                    lambda rows, overflow: display(
                        request,
                        "notes.html",
                        title="Saved notes",
                        csrf=sessions.csrf(token),
                        notes=rows,
                        overflow=overflow,
                    ),
                    after=older,
                ),
            )
        if view not in ("pending", "rejected"):
            raise HTTPException(status_code=404, detail="Knowledge view unavailable")
        following = None
        if after is not None:
            try:
                following = candidate_cursor(after)
            except ValueError:
                raise HTTPException(status_code=404, detail="Page unavailable") from None
        return await asyncio.to_thread(
            sessions.authorized_read,
            token,
            lambda tx: knowledge_views.render_review(
                tx,
                lambda rows, overflow: display(
                    request,
                    "knowledge.html",
                    title="Knowledge review",
                    csrf=sessions.csrf(token),
                    candidates=rows,
                    overflow=overflow,
                    current_view=view,
                ),
                status=view,
                after=following,
            ),
        )

    def candidate_revision(value: str) -> int:
        if re.fullmatch(r"[1-9][0-9]{0,18}", value) is None or int(value) > 2**63 - 1:
            raise HTTPException(status_code=422, detail="Invalid candidate revision")
        return int(value)

    async def change_candidate(
        token: str,
        conversation: UUID,
        ref: int,
        action: KnowledgeAction,
        revision: int,
        text: CandidateText | None = None,
    ) -> Response:
        if candidates is None:
            raise HTTPException(status_code=404, detail="Candidate unavailable")
        try:
            await asyncio.to_thread(
                sessions.authorized_write,
                token,
                lambda txn: candidates.decide(
                    conversation,
                    ref,
                    action,
                    expected_revision=revision,
                    text=text,
                    transaction=txn,
                ),
            )
        except CandidateNotFound:
            raise HTTPException(status_code=404, detail="Candidate unavailable") from None
        except InvalidDecision as refused:
            raise HTTPException(
                status_code=409,
                detail=CANDIDATE_REFUSALS.get(refused.code, "This candidate changed. Reload."),
            ) from None
        return RedirectResponse("/knowledge", 303)

    @app.post("/knowledge/{conversation}/{ref}/decision")
    async def candidate_decision(
        request: Request, conversation: UUID, ref: Annotated[int, RoutePath(ge=1, le=2**63 - 1)]
    ) -> Response:
        token, values = await authorized_form(request, {"action", "version"})
        decisions = {
            action.value: action
            for action in (KnowledgeAction.APPROVE, KnowledgeAction.REJECT, KnowledgeAction.UNDO)
        }
        action = decisions.get(values["action"])
        if action is None:
            raise HTTPException(status_code=422, detail="Unknown candidate decision")
        revision = candidate_revision(values["version"])
        return await change_candidate(token, conversation, ref, action, revision)

    @app.post("/knowledge/{conversation}/{ref}/edit")
    async def candidate_edit(
        request: Request, conversation: UUID, ref: Annotated[int, RoutePath(ge=1, le=2**63 - 1)]
    ) -> Response:
        token, values = await authorized_form(
            request, {"version", "subject", "body"}, max_bytes=52_000
        )
        revision = candidate_revision(values["version"])
        try:
            text = CandidateText(values["subject"], values["body"]).normalized()
        except InvalidDecision:
            raise HTTPException(status_code=422, detail="Invalid candidate text") from None
        return await change_candidate(
            token, conversation, ref, KnowledgeAction.EDIT, revision, text
        )

    def require_labelling() -> Labelling:
        if labelling is None:
            raise HTTPException(status_code=404, detail="Labelling is off")
        return labelling

    async def labelled[T](token: str, operation: Callable[[Connection], T]) -> T:
        try:
            return await asyncio.to_thread(sessions.authorized_read, token, operation)
        except LabelUnavailable:
            raise HTTPException(status_code=404, detail="Segment unavailable") from None
        except SegmentChanged:
            raise HTTPException(
                status_code=409, detail="These messages changed. Choose the segment again."
            ) from None
        except InvalidLabel as refused:
            raise HTTPException(status_code=422, detail=str(refused)) from None

    @app.get("/label")
    async def label_index(request: Request) -> Response:
        token = await session(request)
        if token is None:
            return RedirectResponse("/login", 303)
        labels = require_labelling()
        rows = await asyncio.to_thread(store.configured_conversations)
        count = await labelled(token, labels.refresh)
        return display(
            request,
            "label.html",
            title="Label segments",
            csrf=sessions.csrf(token),
            conversations=[row for row in rows if row["enabled"]],
            count=count,
        )

    @app.get("/label/{conversation}")
    async def label_messages(request: Request, conversation: UUID) -> Response:
        token = await session(request)
        if token is None:
            return RedirectResponse("/login", 303)
        labels = require_labelling()

        def render(tx: Connection) -> Response:
            policy, messages = labels.recent(tx, conversation)
            return display(
                request,
                "label_messages.html",
                title=channel_tag(policy.get("channel")) + policy["title"],
                csrf=sessions.csrf(token),
                conversation=conversation,
                messages=messages,
            )

        return await labelled(token, render)

    @app.get("/label/{conversation}/segment")
    async def label_segment(
        request: Request, conversation: UUID, start: UUID, end: UUID
    ) -> Response:
        token = await session(request)
        if token is None:
            return RedirectResponse("/login", 303)
        labels = require_labelling()

        def render(tx: Connection) -> Response:
            view = labels.view(tx, conversation, start, end)
            return display(
                request,
                "label_segment.html",
                title=channel_tag(view.conversation.get("channel")) + view.conversation["title"],
                csrf=sessions.csrf(token),
                view=view,
                others=[party for party in view.participants if party != "me"],
                kinds=KINDS,
                knowledge_kinds=KNOWLEDGE_KINDS,
                outcomes=OUTCOMES,
                item_rows=range(ITEM_ROWS),
                note_rows=range(KNOWLEDGE_ROWS),
                open_rows=range(OPEN_ROWS),
            )

        return await labelled(token, render)

    @app.post("/label/{conversation}/segment")
    async def label_save(request: Request, conversation: UUID, start: UUID, end: UUID) -> Response:
        token, values = await authorized_form(request, set(LABEL_FIELDS), max_bytes=52_000)
        labels = require_labelling()
        await labelled(token, lambda tx: labels.save(tx, conversation, start, end, values))
        return RedirectResponse("/label", 303)

    @app.get("/settings")
    async def settings(request: Request, q: Annotated[str, Query(max_length=100)] = "") -> Response:
        token = await session(request)
        if token is None:
            return RedirectResponse("/login", 303)
        configured = await asyncio.to_thread(store.configured_conversations)
        available: list[Json] = []
        unavailable = False
        try:
            available = await discovery.list_conversations()
        except (httpx2.HTTPError, ValueError):
            unavailable = True
        running = (
            []
            if purges is None
            else await asyncio.to_thread(sessions.authorized_read, token, purges.running)
        )
        enabled = {row["external_id"] for row in configured if row["enabled"]}
        waiting: list[Json] | None = None
        if queue is not None:
            backlog = {row.conversation_id: row for row in await asyncio.to_thread(queue.backlog)}
            waiting = [
                {"title": row["title"], "backlog": backlog[row["id"]]}
                for row in configured
                if row["enabled"] and row["id"] in backlog
            ]
        spent = None if budget is None else await asyncio.to_thread(budget.spent_until)
        # A linked phone brings every contact it knows, so the list is sorted and searched.
        offered = [row for row in available if row["id"] not in enabled]
        wanted = q.strip().casefold()
        matching = sorted(
            (row for row in offered if wanted in row["name"].casefold()),
            key=lambda row: (not row["name"], row["name"].casefold()),
        )
        return display(
            request,
            "settings.html",
            title="Settings",
            csrf=sessions.csrf(token),
            configured=[row for row in configured if row["enabled"]],
            whatsapp_off=[
                row for row in configured if not row["enabled"] and row["channel"] == "whatsapp"
            ],
            signal_off=[
                row for row in configured if not row["enabled"] and row["channel"] != "whatsapp"
            ],
            running=running,
            new_chats=await asyncio.to_thread(store.new_chats_enabled),
            available=matching[:MAX_OFFERED],
            offered=len(offered),
            matched=len(matching),
            query=q.strip(),
            discovery_unavailable=unavailable,
            bridge_enabled=bridge,
            waiting=waiting,
            calls=budget.calls if budget is not None and spent is not None else None,
            spent=spent and f"{spent:%Y-%m-%d %H:%M %Z}",
        )

    @app.get("/audit")
    async def audit_page(
        request: Request, before: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None
    ) -> Response:
        token = await session(request)
        if token is None:
            return RedirectResponse("/login", 303)
        entries, older = await asyncio.to_thread(
            sessions.authorized_read, token, lambda tx: audit.page(tx, before)
        )
        return display(
            request,
            "audit.html",
            title="Activity log",
            csrf=sessions.csrf(token),
            entries=entries,
            older=older,
        )

    @app.post("/settings/new-chats")
    async def new_chats(request: Request) -> Response:
        token, values = await authorized_form(request, {"enable"})
        if values["enable"] not in {"yes", "no"}:
            raise HTTPException(status_code=422, detail="Invalid setting")
        await asyncio.to_thread(
            sessions.authorized_write,
            token,
            lambda tx: store.set_new_chats(values["enable"] == "yes", transaction=tx),
        )
        return RedirectResponse("/settings", 303)

    @app.post("/settings/enable")
    async def enable(request: Request) -> Response:
        token, values = await authorized_form(request, {"id", "kind", "knowledge"})
        if values["knowledge"] not in {"yes", "no"}:
            raise HTTPException(status_code=422, detail="Invalid knowledge setting")
        try:
            available = await discovery.list_conversations()
        except (httpx2.HTTPError, ValueError):
            raise HTTPException(status_code=503, detail="Signal listing unavailable") from None
        row = next(
            (
                row
                for row in available
                if row["id"] == values["id"] and row["type"] == values["kind"]
            ),
            None,
        )
        if row is None:
            raise HTTPException(status_code=404, detail="Conversation unavailable")
        try:
            await asyncio.to_thread(
                sessions.authorized_write,
                token,
                lambda transaction: store.enable(
                    row["id"],
                    cast(ConversationType, row["type"]),
                    row["name"],
                    knowledge=values["knowledge"] == "yes",
                    transaction=transaction,
                ),
            )
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid Signal conversation") from None
        return RedirectResponse("/settings", 303)

    @app.post("/settings/{conversation}/knowledge")
    async def knowledge(request: Request, conversation: UUID) -> Response:
        token, values = await authorized_form(request, {"knowledge"})
        if values["knowledge"] not in {"yes", "no"}:
            raise HTTPException(status_code=422, detail="Invalid knowledge setting")
        if not await asyncio.to_thread(
            sessions.authorized_write,
            token,
            lambda transaction: store.set_knowledge(
                conversation, values["knowledge"] == "yes", transaction=transaction
            ),
        ):
            raise HTTPException(status_code=404, detail="Conversation unavailable")
        return RedirectResponse("/settings", 303)

    @app.post("/settings/{conversation}/disable")
    async def disable(request: Request, conversation: UUID) -> Response:
        token, _ = await authorized_form(request, set())
        uploads.clear()
        if not await asyncio.to_thread(
            sessions.authorized_write,
            token,
            lambda transaction: store.disable(conversation, transaction=transaction),
        ):
            raise HTTPException(status_code=404, detail="Conversation unavailable")
        return RedirectResponse("/settings", 303)

    @app.post("/settings/whatsapp")
    async def create_whatsapp(request: Request) -> Response:
        token, values = await authorized_form(request, {"title", "kind", "knowledge"})
        if values["knowledge"] not in {"yes", "no"}:
            raise HTTPException(status_code=422, detail="Invalid knowledge setting")
        try:
            created = await asyncio.to_thread(
                sessions.authorized_write,
                token,
                lambda transaction: store.create_whatsapp(
                    cast(ConversationType, values["kind"]),
                    values["title"],
                    knowledge=values["knowledge"] == "yes",
                    transaction=transaction,
                ),
            )
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid conversation") from None
        return RedirectResponse(f"/conversations/{created}/import", 303)

    @app.post("/settings/{conversation}/enable")
    async def enable_whatsapp(request: Request, conversation: UUID) -> Response:
        token, values = await authorized_form(request, {"knowledge"})
        if values["knowledge"] not in {"yes", "no"}:
            raise HTTPException(status_code=422, detail="Invalid knowledge setting")
        if not await asyncio.to_thread(
            sessions.authorized_write,
            token,
            lambda transaction: store.enable_whatsapp(
                conversation, knowledge=values["knowledge"] == "yes", transaction=transaction
            ),
        ):
            raise HTTPException(status_code=404, detail="Conversation unavailable")
        return RedirectResponse("/settings", 303)

    @app.post("/settings/bridge")
    async def enable_bridged(request: Request) -> Response:
        if not bridge:
            raise HTTPException(status_code=404, detail="The bridge adapter is off")
        token, values = await authorized_form(request, {"room", "title", "kind", "knowledge"})
        if values["knowledge"] not in {"yes", "no"}:
            raise HTTPException(status_code=422, detail="Invalid knowledge setting")
        try:
            await asyncio.to_thread(
                sessions.authorized_write,
                token,
                lambda transaction: store.enable_bridged(
                    values["room"],
                    cast(ConversationType, values["kind"]),
                    values["title"],
                    knowledge=values["knowledge"] == "yes",
                    transaction=transaction,
                ),
            )
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid bridged room") from None
        return RedirectResponse("/settings", 303)

    def require_purges(kind: str) -> Purges:
        if purges is None or kind not in PURGE_KINDS:
            raise HTTPException(status_code=404, detail="Purge unavailable")
        return purges

    @app.get("/purge/contact")
    async def purge_contacts(
        request: Request, page: Annotated[int, Query(ge=1, le=10_000)] = 1
    ) -> Response:
        token = await session(request)
        if token is None:
            return RedirectResponse("/login", 303)
        views = require_purges("contact")
        people, more = await asyncio.to_thread(
            sessions.authorized_read, token, lambda tx: views.contacts(tx, page)
        )
        return display(
            request,
            "purge_contacts.html",
            title="Purge a contact",
            csrf=sessions.csrf(token),
            people=people,
            page=page,
            more=more,
        )

    @app.get("/purge/{kind}/{target}")
    async def purge_page(request: Request, kind: str, target: UUID) -> Response:
        token = await session(request)
        if token is None:
            return RedirectResponse("/login", 303)
        views = require_purges(kind)
        try:
            return await asyncio.to_thread(
                sessions.authorized_read,
                token,
                lambda tx: display(
                    request,
                    "purge.html",
                    title=f"Purge a {kind}",
                    csrf=sessions.csrf(token),
                    page=views.page(tx, kind, target),
                    target=target,
                ),
            )
        except PurgeUnavailable:
            raise HTTPException(status_code=404, detail="Nothing here to purge") from None

    @app.post("/purge/{kind}/{target}")
    async def purge_submit(request: Request, kind: str, target: UUID) -> Response:
        token, values = await authorized_form(request, {"seen", "confirm"})
        views = require_purges(kind)
        if values["confirm"] != "purge":
            raise HTTPException(status_code=422, detail="Confirm the purge first")
        # A held export could belong to the purged conversation.
        uploads.clear()
        try:
            await asyncio.to_thread(
                sessions.authorized_write,
                token,
                lambda tx: views.record(tx, kind, target, values["seen"]),
            )
        except PurgeUnavailable:
            raise HTTPException(status_code=404, detail="Nothing here to purge") from None
        except PurgeChanged:
            raise HTTPException(
                status_code=409,
                detail="What this purge covers changed since you opened the page. Reload it.",
            ) from None
        except PurgeBusy:
            raise HTTPException(
                status_code=503, detail="Relance is busy. Nothing was purged, so try again."
            ) from None
        return RedirectResponse("/settings", 303)

    async def import_scope(conversation: UUID) -> Json:
        rows = await asyncio.to_thread(store.configured_conversations)
        for row in rows:
            if (
                row["id"] == conversation
                and row["enabled"]
                and row["channel"] == "whatsapp"
                and not row["external_id"].startswith("!")
            ):
                return row
        raise HTTPException(status_code=404, detail="Conversation unavailable")

    async def import_page(
        request: Request,
        token: str,
        scope: Json,
        *,
        error: str | None = None,
        upload: Upload | None = None,
        order: DateOrder | None = None,
    ) -> Response:
        """The upload form, or the questions about a held upload."""
        parsed: Export | AmbiguousDateOrder | None = None
        if upload is not None:
            try:
                parsed = await asyncio.to_thread(parse_export, upload.data, date_order=order)
                if isinstance(parsed, Export) and len(participants(parsed)) > MAX_PARTICIPANTS:
                    raise ExportError("the file has too many participants")
            except ExportError as refused:
                uploads.clear()
                error, upload, parsed = f"Not imported: {refused}.", None, None
        latest = await asyncio.to_thread(
            sessions.authorized_read, token, lambda tx: last_import(tx, scope["id"])
        )
        return display(
            request,
            "import.html",
            status=422 if error else 200,
            title=f"Import into {channel_tag(scope.get('channel'))}{scope['title']}",
            csrf=sessions.csrf(token),
            conversation=scope["id"],
            error=error,
            upload=upload,
            question=parsed if isinstance(parsed, AmbiguousDateOrder) else None,
            export=parsed if isinstance(parsed, Export) else None,
            names=participants(parsed) if isinstance(parsed, Export) else [],
            latest=latest,
        )

    @app.get("/conversations/{conversation}/import")
    async def import_start(request: Request, conversation: UUID) -> Response:
        token = await session(request)
        if token is None:
            return RedirectResponse("/login", 303)
        return await import_page(request, token, await import_scope(conversation))

    @app.post("/conversations/{conversation}/import")
    async def import_upload(request: Request, conversation: UUID) -> Response:
        token = await session(request)
        if token is None:
            raise HTTPException(status_code=401, detail="Sign in first")
        # Checked before the body is read: nothing from another conversation is accepted.
        scope = await import_scope(conversation)
        if upload_lock.locked():
            raise HTTPException(status_code=429, detail="Another upload is in progress")
        async with upload_lock:
            body = bytearray()
            try:
                async with asyncio.timeout(UPLOAD_SECONDS):
                    async for chunk in request.stream():
                        if len(body) + len(chunk) > MAX_BYTES + MAX_FORM:
                            raise HTTPException(status_code=413, detail="File too large")
                        body.extend(chunk)
            except TimeoutError:
                raise HTTPException(status_code=408, detail="Upload timed out") from None
            try:
                values = await asyncio.to_thread(
                    multipart,
                    request.headers.get("content-type", ""),
                    bytes(body),
                    {"csrf", "file"},
                )
            except ValueError:
                raise HTTPException(status_code=422, detail="Invalid form") from None
            if not equivalent(values["csrf"].decode("latin-1"), sessions.csrf(token)):
                raise HTTPException(status_code=403, detail="Invalid form token")
            # A long upload can outlast the owner's consent.
            scope = await import_scope(conversation)
            upload = uploads.hold(token, conversation, values["file"])
        return await import_page(request, token, scope, upload=upload)

    async def held_upload(token: str, conversation: UUID, identifier: str) -> tuple[Json, Upload]:
        scope = await import_scope(conversation)
        upload = uploads.get(token, conversation, identifier)
        if upload is None:
            raise HTTPException(status_code=409, detail="The upload is gone. Choose the file again")
        return scope, upload

    @app.post("/conversations/{conversation}/import/{identifier}/dates")
    async def import_dates(request: Request, conversation: UUID, identifier: str) -> Response:
        token, values = await authorized_form(request, {"order"})
        order = DATE_ORDERS.get(values["order"])
        if order is None:
            raise HTTPException(status_code=422, detail="Invalid date order")
        scope, upload = await held_upload(token, conversation, identifier)
        return await import_page(request, token, scope, upload=upload, order=order)

    @app.post("/conversations/{conversation}/import/{identifier}")
    async def import_commit(request: Request, conversation: UUID, identifier: str) -> Response:
        token, values = await authorized_form(request, {"order", "owner"})
        order = DATE_ORDERS.get(values["order"])
        if order is None or re.fullmatch(r"none|[0-9]{1,4}", values["owner"]) is None:
            raise HTTPException(status_code=422, detail="Invalid import answers")
        if protector is None:
            raise HTTPException(status_code=404, detail="Import unavailable")
        scope, upload = await held_upload(token, conversation, identifier)
        # Dropped before the write, so a second click cannot import it again.
        uploads.clear()

        def store_export() -> None:
            export = parse_export(upload.data, date_order=order)
            if not isinstance(export, Export):
                raise ExportError("the date order is not settled")
            names = participants(export)
            if values["owner"] != "none" and int(values["owner"]) >= len(names):
                raise ImportRefused("Choose one of the participants in the file.")
            sessions.authorized_write(
                token,
                lambda transaction: import_export(
                    transaction,
                    protector,
                    conversation,
                    export,
                    digest=hashlib.sha256(upload.data).hexdigest(),
                    owner=None if values["owner"] == "none" else names[int(values["owner"])],
                ),
            )

        try:
            await asyncio.to_thread(store_export)
        except ImportUnavailable:
            raise HTTPException(status_code=404, detail="Conversation unavailable") from None
        except ImportRefused as refused:
            return await import_page(request, token, scope, error=f"Not imported. {refused}")
        except ExportError as refused:
            return await import_page(request, token, scope, error=f"Not imported: {refused}.")
        return RedirectResponse(f"/conversations/{conversation}/import", 303)

    return app


def from_env() -> FastAPI:
    database = os.environ["DATABASE_URL"]
    protector = FieldProtector.from_file(Path(os.environ["RELANCE_FIELD_KEY_FILE"]))
    return create_app(
        IngestStore(
            database,
            protector,
            UUID(os.environ["RELANCE_SIGNAL_OWNER_ACI"]),
        ),
        Sessions(database, Path(os.environ["RELANCE_WEB_PASSWORD_FILE"]).read_text().strip()),
        GatewayDiscovery(
            os.environ["RELANCE_GATEWAY_ORIGIN"],
            Path(os.environ["RELANCE_GATEWAY_DISCOVERY_TOKEN_FILE"]).read_text().strip(),
        ),
        [host.strip() for host in os.environ["RELANCE_WEB_HOSTS"].split(",")],
        item_views=ItemViews(database),
        items=ItemStore(database),
        search=SearchStore(database, protector),
        contacts=Contacts(
            IngestStore(database, protector, UUID(os.environ["RELANCE_SIGNAL_OWNER_ACI"]))
        ),
        merges=Merges(ContactBook(database)),
        purges=Purges(protector),
        corrections=CorrectionStore(database, protector),
        knowledge_views=KnowledgeViews(),
        candidates=CandidateStore(database),
        protector=protector,
        bridge=os.environ.get("RELANCE_MATRIX_BRIDGE") == "true",
        queue=ExtractionQueue(database),
        budget=CallBudget(database, daily_calls()),
        # Off unless the owner asks for it. The file goes under this checkout's data/eval/.
        # The overlay names its anchor mount, which shows a link at data from inside.
        labelling=Labelling(
            database,
            protector,
            LabelFile(
                ROOT.resolve().parents[1],
                Path(anchor) if (anchor := os.environ.get("RELANCE_LABELLING_ANCHOR")) else None,
            ),
        )
        if os.environ.get("RELANCE_LABELLING") == "true"
        else None,
    )
