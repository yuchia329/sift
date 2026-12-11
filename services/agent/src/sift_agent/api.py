"""HTTP routes. The contract is documented in docs/architecture.md."""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .config import Settings
from .prompting import ClientContext
from .schemas import (
    ActiveTurnOut,
    CancelOut,
    ConversationDetailOut,
    ConversationListOut,
    ConversationOut,
    ConversationSummaryOut,
    LastRunOut,
    MailAccountOut,
    MailStatusOut,
    MediaOut,
    MessageErrorOut,
    MessageOut,
    PlaceOut,
    PlaceRefOut,
    PlacesOut,
    ProposalOut,
    RateLimitOut,
    SearchedOut,
    SourceEmailOut,
    SourceOut,
    StartTurnIn,
    StartTurnOut,
    StatusOut,
    dt_to_iso,
    iso_to_ms,
    ms_to_iso,
)
from .scope import Scope
from .store import Store
from .turns import Turn, TurnManager, TurnRejected

PREVIEW_MAX_CHARS = 120


class ApiError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details
        self.headers = headers


def error_response(
    status_code: int,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message, "details": details}},
        status_code=status_code,
        headers=headers,
    )


def _rejection(exc: TurnRejected) -> ApiError:
    headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after is not None else None
    return ApiError(exc.status_code, exc.code, exc.message, details=exc.details, headers=headers)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
        return error_response(exc.status_code, exc.code, exc.message, exc.details, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Never echo the submitted values back (they may contain the message text).
        errors = [
            {"loc": list(err.get("loc", ())), "msg": err.get("msg", ""), "type": err.get("type")}
            for err in exc.errors()
        ]
        return error_response(
            422, "invalid_request", "The request is not valid.", {"errors": errors}
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        codes = {404: "not_found", 405: "method_not_allowed"}
        return error_response(
            exc.status_code,
            codes.get(exc.status_code, "http_error"),
            str(exc.detail),
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        return error_response(500, "internal", "Something went wrong on the server.")


# ----- dependencies -----


def _manager(request: Request) -> TurnManager:
    return request.app.state.manager


def _store(request: Request) -> Store:
    return request.app.state.store


def _settings(request: Request) -> Settings:
    return request.app.state.settings


ManagerDep = Annotated[TurnManager, Depends(_manager)]
StoreDep = Annotated[Store, Depends(_store)]
SettingsDep = Annotated[Settings, Depends(_settings)]


def _turn(turn_id: uuid.UUID, manager: ManagerDep) -> Turn:
    turn = manager.get_turn(str(turn_id))
    if turn is None:
        raise ApiError(
            404, "turn_not_found", "This reply is no longer live. Reload the conversation."
        )
    return turn


def _replay_from(
    after: Annotated[int, Query(ge=0)] = 0,
    last_event_id: Annotated[str | None, Header()] = None,
) -> int:
    start = after
    if last_event_id:
        try:
            start = max(start, int(last_event_id.strip()))
        except ValueError:
            pass
    return start


TurnDep = Annotated[Turn, Depends(_turn)]


router = APIRouter()


@router.get("/healthz")
async def healthz(store: StoreDep) -> Any:
    try:
        await asyncio.wait_for(store.ping(), timeout=2)
    except Exception:
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return {"status": "ok"}


@router.get("/v1/places", response_model=PlacesOut)
async def get_places(manager: ManagerDep) -> PlacesOut:
    """The mailboxes and chat apps a message can be limited to (`scope` on a turn)."""
    places = await manager.places()
    return PlacesOut(
        places=[
            PlaceOut(id=p.id, kind=p.kind, name=p.name, detail=p.detail, items=p.items)
            for p in places
        ]
    )


@router.get("/v1/status", response_model=StatusOut)
async def get_status(request: Request, manager: ManagerDep, settings: SettingsDep) -> StatusOut:
    snapshot = manager.rate_limit
    last = manager.last_diagnostics
    return StatusOut(
        version=__version__,
        revision=settings.revision,
        runner=settings.runner,
        model=settings.model,
        effort=settings.effort,
        claude_auth=settings.claude_auth,
        cli_version=request.app.state.cli_version,
        active_turns=manager.active_count,
        max_concurrent_turns=settings.max_concurrent_turns,
        rate_limit=RateLimitOut(
            status=snapshot.status,
            resets_at=dt_to_iso(snapshot.resets_at) if snapshot.resets_at else None,
            rate_limit_type=snapshot.rate_limit_type,
            utilization=snapshot.utilization,
            observed_at=dt_to_iso(snapshot.observed_at),
        )
        if snapshot
        else None,
        last_run=LastRunOut(
            observed_at=dt_to_iso(last[0]),
            tools=list(last[1].tools) if last[1].tools is not None else None,
            api_key_source=last[1].api_key_source,
            model=last[1].model,
            cli_version=last[1].cli_version,
        )
        if last
        else None,
        mail=await _mail_status(request),
    )


async def _mail_status(request: Request) -> MailStatusOut | None:
    source = getattr(request.app.state, "mail_source", None)
    if source is None or not source.enabled:
        return None
    accounts = await asyncio.to_thread(source.overview) or []

    def iso(value: datetime | None) -> str | None:
        return dt_to_iso(value) if value else None

    return MailStatusOut(
        enabled=bool(accounts),
        accounts=[
            MailAccountOut(
                id=a.id,
                provider=a.provider,
                display_name=a.display_name,
                address=a.address,
                messages=a.messages,
                oldest=iso(a.oldest),
                newest=iso(a.newest),
                last_sync_at=iso(a.last_sync_at),
                last_success_at=iso(a.last_success_at),
                last_error=a.last_error,
            )
            for a in accounts
        ],
    )


@router.get("/v1/conversations", response_model=ConversationListOut)
async def list_conversations(
    store: StoreDep,
    manager: ManagerDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    before: str | None = None,
) -> ConversationListOut:
    before_ms = None
    if before:
        try:
            before_ms = iso_to_ms(before)
        except ValueError:
            raise ApiError(422, "invalid_request", "`before` must be an ISO-8601 time.") from None
    rows = await store.list_conversations(limit=limit, before_ms=before_ms)
    items = []
    for row in rows:
        active = manager.active_turn(row.id)
        items.append(
            ConversationSummaryOut(
                id=row.id,
                title=row.title,
                created_at=ms_to_iso(row.created_at),
                updated_at=ms_to_iso(row.updated_at),
                preview=_preview(row.preview),
                active_turn_id=active.id if active else None,
            )
        )
    next_before = ms_to_iso(rows[-1].updated_at) if len(rows) == limit else None
    return ConversationListOut(conversations=items, next_before=next_before)


@router.get("/v1/conversations/{conversation_id}", response_model=ConversationDetailOut)
async def get_conversation(
    conversation_id: uuid.UUID, store: StoreDep, manager: ManagerDep
) -> ConversationDetailOut:
    cid = str(conversation_id)
    # Read the active turn before the messages: a turn persists its result before it stops
    # being active, so "no active turn" guarantees the messages below are final.
    active = manager.active_turn(cid)
    active_out = ActiveTurnOut(id=active.id, last_seq=active.last_seq) if active else None
    conversation = await store.get_conversation(cid)
    if conversation is None:
        raise ApiError(404, "conversation_not_found", "No such conversation.")
    messages = await store.list_messages(cid)
    return ConversationDetailOut(
        conversation=ConversationOut(
            id=conversation.id,
            title=conversation.title,
            created_at=ms_to_iso(conversation.created_at),
            updated_at=ms_to_iso(conversation.updated_at),
        ),
        messages=[
            MessageOut(
                id=m.id,
                turn_id=m.turn_id,
                role=m.role,
                text=m.text,
                status=m.status,
                created_at=ms_to_iso(m.created_at),
                error=_message_error(m.meta),
                proposals=_proposals(m.meta),
                sources=_sources(m.meta),
                media=_media(m.meta),
                scope=_saved(m.meta, "scope", PlaceRefOut),
                searched=_saved(m.meta, "searched", SearchedOut),
            )
            for m in messages
        ],
        active_turn=active_out,
    )


@router.get(
    "/v1/conversations/{conversation_id}/messages/{message_id}/sources/{source_id}",
    response_model=SourceEmailOut,
)
async def get_source(
    conversation_id: uuid.UUID,
    message_id: uuid.UUID,
    source_id: str,
    request: Request,
    store: StoreDep,
    manager: ManagerDep,
) -> SourceEmailOut:
    """One email listed under a reply, as the index keeps it. Only the emails a reply lists
    can be opened: this is not a way to browse the mailbox. Found by the key saved with the
    reply (mailbox and provider id), so a rebuilt index cannot hand back a different email."""
    cid, mid = str(conversation_id), str(message_id)
    keys = manager.live_source_keys(cid, mid)
    if keys is None:
        message = await store.get_message(cid, mid)
        keys = _source_keys(message.meta) if message is not None else {}
    key = keys.get(source_id)
    if key is None:
        raise ApiError(404, "source_not_found", "This reply did not use that email.")
    mail_source = getattr(request.app.state, "mail_source", None)

    def lookup() -> dict[str, Any] | None:  # in a thread: the index may be busy with a search
        tools = mail_source() if mail_source is not None else None
        return tools.source_email(source_id, (key[0], key[1])) if tools is not None else None

    email = await asyncio.to_thread(lookup)
    if email is None:
        raise ApiError(404, "source_not_found", "That email is no longer in the mail index.")
    return SourceEmailOut.model_validate(email)


MEDIA_CACHE_CONTROL = "private, max-age=86400"


@router.get("/v1/conversations/{conversation_id}/messages/{message_id}/media/{media_id}")
async def get_media_image(
    conversation_id: uuid.UUID,
    message_id: uuid.UUID,
    media_id: str,
    request: Request,
    store: StoreDep,
    manager: ManagerDep,
    size: Annotated[Literal["small", "large"], Query()] = "small",
    page: Annotated[int, Query(ge=1, le=1000)] = 1,
) -> Response:
    """One image of a file listed under a reply (show_media): the preview, or a large copy
    of a page. Only the files a reply lists can be fetched: this is not a way to browse the
    library. Found by the SHA-256 saved with the reply, never by the file id, which changes
    when a chat is collected again. The web service reads previews and large copies only;
    it has no access to the originals."""
    cid, mid = str(conversation_id), str(message_id)
    keys = manager.live_media_keys(cid, mid)
    if keys is None:
        message = await store.get_message(cid, mid)
        keys = _media_keys(message.meta) if message is not None else {}
    sha = keys.get(media_id)
    if sha is None:
        raise ApiError(404, "media_not_found", "This reply did not show that file.")
    media_source = getattr(request.app.state, "media_source", None)

    def lookup() -> tuple[bool, bytes | None]:  # in a thread: reads media.db and a file
        tools = media_source() if media_source is not None else None
        if tools is None or not tools.known(sha):
            return False, None
        return True, tools.image(sha, size=size, page=page)

    known, image = await asyncio.to_thread(lookup)
    if not known:
        raise ApiError(404, "media_not_found", "That file is no longer kept.")
    if image is None:
        raise ApiError(404, "preview_not_found", "There is no image for this file or page.")
    return Response(
        content=image,
        media_type="image/webp",
        headers={"Cache-Control": MEDIA_CACHE_CONTROL},
    )


@router.delete("/v1/conversations/{conversation_id}", status_code=204)
async def delete_conversation(conversation_id: uuid.UUID, manager: ManagerDep) -> Response:
    try:
        found = await manager.delete_conversation(str(conversation_id))
    except TurnRejected as exc:
        raise _rejection(exc) from None
    if not found:
        raise ApiError(404, "conversation_not_found", "No such conversation.")
    return Response(status_code=204)


@router.post(
    "/v1/conversations/{conversation_id}/turns", status_code=202, response_model=StartTurnOut
)
async def start_turn(
    conversation_id: uuid.UUID, body: StartTurnIn, manager: ManagerDep, settings: SettingsDep
) -> JSONResponse:
    if len(body.text) > settings.max_message_chars:
        raise ApiError(
            422,
            "invalid_request",
            f"The message is too long (at most {settings.max_message_chars} characters).",
        )
    context = ClientContext(
        tz=body.client_context.tz, now=body.client_context.now, locale=body.client_context.locale
    )
    scope, scope_places = Scope(), []
    if body.scope is not None:
        known = {place.id: place for place in await manager.places(counts=False)}
        scope_places = [known[p] for p in body.scope.places if p in known]
        if not scope_places:
            raise ApiError(
                422,
                "invalid_request",
                "None of these places can be searched any more. Reload the list.",
            )
        scope = Scope.of(place.id for place in scope_places)
    try:
        records, created = await manager.start_turn(
            conversation_id=str(conversation_id),
            text=body.text,
            client_message_id=str(body.client_message_id),
            context=context,
            scope=scope,
            scope_places=scope_places,
        )
    except TurnRejected as exc:
        raise _rejection(exc) from None
    payload = StartTurnOut(
        turn_id=records.turn_id,
        conversation_id=records.conversation_id,
        user_message_id=records.user_message_id,
        assistant_message_id=records.assistant_message_id,
    )
    return JSONResponse(payload.model_dump(), status_code=202 if created else 200)


@router.get("/v1/turns/{turn_id}/events", response_class=EventSourceResponse)
async def turn_events(
    turn: TurnDep, start: Annotated[int, Depends(_replay_from)]
) -> AsyncIterator[ServerSentEvent]:
    # Everything that can fail runs in the dependencies above, before the stream starts.
    async for event in turn.subscribe(start):
        yield ServerSentEvent(data=event.data, event=event.type, id=str(event.seq))


@router.post("/v1/turns/{turn_id}/cancel", status_code=202, response_model=CancelOut)
async def cancel_turn(turn: TurnDep, manager: ManagerDep) -> CancelOut:
    manager.cancel_turn(turn.id)
    return CancelOut()


def _preview(text: str) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= PREVIEW_MAX_CHARS:
        return collapsed
    return collapsed[: PREVIEW_MAX_CHARS - 1].rstrip() + "…"


def _proposals(meta: dict[str, Any]) -> list[ProposalOut]:
    saved = meta.get("proposals")
    if not isinstance(saved, list):
        return []
    proposals = []
    for item in saved:
        try:
            proposals.append(ProposalOut.model_validate(item))
        except ValidationError:  # written by an older or newer server: skip it
            continue
    return proposals


def _sources(meta: dict[str, Any]) -> list[SourceOut]:
    saved = meta.get("sources")
    if not isinstance(saved, list):
        return []
    sources = []
    for item in saved:
        try:
            sources.append(SourceOut.model_validate(item))
        except ValidationError:  # written by an older or newer server: skip it
            continue
    return sources


def _media(meta: dict[str, Any]) -> list[MediaOut]:
    saved = meta.get("media")
    if not isinstance(saved, list):
        return []
    media = []
    for item in saved:
        try:
            media.append(MediaOut.model_validate(item))
        except ValidationError:  # written by an older or newer server: skip it
            continue
    return media


def _saved[M: BaseModel](meta: dict[str, Any], key: str, model: type[M]) -> list[M]:
    """A list saved in a message's meta; items an older or newer server wrote that do not
    fit the model are skipped."""
    saved = meta.get(key)
    if not isinstance(saved, list):
        return []
    items = []
    for item in saved:
        try:
            items.append(model.model_validate(item))
        except ValidationError:
            continue
    return items


_SHA256 = re.compile(r"[0-9a-f]{64}")


def _media_keys(meta: dict[str, Any]) -> dict[str, str]:
    """`file id -> SHA-256` of a saved reply; malformed entries are skipped."""
    saved = meta.get("media_keys")
    if not isinstance(saved, dict):
        return {}
    return {
        media_id: sha
        for media_id, sha in saved.items()
        if isinstance(sha, str) and _SHA256.fullmatch(sha)
    }


def _source_keys(meta: dict[str, Any]) -> dict[str, list[str]]:
    """`source id -> [mailbox, provider id]` of a saved reply; malformed entries are skipped."""
    saved = meta.get("source_keys")
    if not isinstance(saved, dict):
        return {}
    return {
        source_id: key
        for source_id, key in saved.items()
        if isinstance(key, list) and len(key) == 2 and all(isinstance(k, str) for k in key)
    }


def _message_error(meta: dict[str, Any]) -> MessageErrorOut | None:
    error = meta.get("error")
    if isinstance(error, dict) and error.get("code"):
        return MessageErrorOut(code=str(error["code"]), message=str(error.get("message", "")))
    return None
