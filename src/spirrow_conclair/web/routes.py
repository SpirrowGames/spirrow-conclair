"""UI routes (Jinja2 + HTMX). Mounted under /ui in main.py.

Each page route awaits the corresponding /v1 API handler directly (same
process, same session) and renders a Jinja2 template. Fragment routes
return partial HTML for HTMX polling / swap targets.

`ChatroomError` raised by the underlying handler is converted to a flash
partial — list endpoints don't normally raise (audit returns 200, list
returns empty), so this matters mostly for `get_thread` not-found.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Any, Literal
from urllib.parse import quote, unquote, urlsplit

from fastapi import APIRouter, Form, Path, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy import select

from spirrow_conclair import __version__
from spirrow_conclair.api.control import (
    get_control as api_get_control,
    get_control_history as api_get_control_history,
    set_control as api_set_control,
)
from spirrow_conclair.api.events import list_events as api_list_events
from spirrow_conclair.api.integrity import check_integrity as api_check_integrity
from spirrow_conclair.api.messages import post_message as api_post_message
from spirrow_conclair.api.threads import (
    close_thread as api_close_thread,
    get_thread as api_get_thread,
    list_threads as api_list_threads,
    open_thread as api_open_thread,
)
from spirrow_conclair.config import get_settings
from spirrow_conclair.db import SessionDep
from spirrow_conclair.exceptions import ChatroomError, ChatroomNotFoundError
from spirrow_conclair.models import ChatroomIdentity
from spirrow_conclair.schemas import (
    CloseThreadRequest,
    OpenThreadRequest,
    PostMessageRequest,
    SetControlRequest,
    ThreadStatus,
)
from spirrow_conclair.schemas.principal import PRINCIPAL_FIELDS
from spirrow_conclair.services.identity import note_identity
from spirrow_conclair.web.deps import get_templates
from spirrow_conclair.web.forms import parse_csv

router = APIRouter(prefix="/ui", tags=["ui"])

ProjectPath = Annotated[str, Path(min_length=1, max_length=200)]
ThreadIdPath = Annotated[str, Path(min_length=1, max_length=200)]


def _base_ctx(project: str | None, active_page: str) -> dict[str, Any]:
    """Common template context (navbar, version)."""
    return {
        "project": project,
        "active_page": active_page,
        "version": __version__,
    }


def _render(
    request: Request,
    name: str,
    extra: dict[str, Any] | None = None,
    *,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> HTMLResponse:
    templates: Jinja2Templates = get_templates()
    return templates.TemplateResponse(
        request, name, extra or {}, status_code=status_code, headers=headers
    )


#: Header Magickit's ``/ui`` proxy sets on every forwarded request.
#:
#: The 要約生成 button posts to a route **Magickit** claims (it is the
#: producer; Cognilens and the GPU are on that side), so through a direct
#: :8115 tunnel that POST would 404. Conclair therefore renders the button
#: only when it can see the request came through Magickit. A config flag
#: here could not do it: the same process serves both paths at once.
#:
#: Spoofable, and that is fine -- it decides what to *render*, not what is
#: allowed, the same stance as ``actor`` in loop control.
VIA_HEADER = "X-Spirrow-Via"
VIA_MAGICKIT = "magickit"


def _via_magickit(request: Request) -> bool:
    return request.headers.get(VIA_HEADER, "").lower() == VIA_MAGICKIT


def _messages_ctx(
    project: str,
    thread_id: str,
    view: Any,
    *,
    mode: str,
    digest: bool,
) -> dict[str, Any]:
    """The context ``partials/message_list.html`` needs, built once.

    Both render paths go through here — the page's ``{% include %}`` and the
    7-second fragment poll. They used to build their own dicts, and the
    fragment's omitted ``mode`` and ``thread_id``; that was harmless only
    while the partial referenced neither. A partial that branches on a key
    one path does not supply renders correctly on load and then differently
    every 7 seconds, which is a hard bug to see and an easy one to
    reintroduce.
    """
    return {
        "project": project,
        "thread_id": thread_id,
        "view": view,
        "mode": mode,
        "digest": digest,
        # Named separately from `digest` (the requested view) so the partial
        # reads as "which view am I rendering" rather than re-deriving it.
        "digest_view": digest,
    }


def _flash_response(
    request: Request,
    err: ChatroomError,
    *,
    status_code: int = 200,
) -> HTMLResponse:
    """Render a flash partial for HTMX swap targets (T17 will reuse this)."""
    return _render(
        request,
        "partials/flash.html",
        {
            "error_type": type(err).__name__,
            "error": err.message,
            "details": err.details,
        },
        status_code=status_code,
    )


# ---------------------------------------------------------------------------
# Viewer identity (閲覧者（既読用）) and the ui: identity warnings
# ---------------------------------------------------------------------------
#
# T-identity-required-and-auto-read-cursor PR3: scope v3 (msg-125) on design
# v2 §2; ruling msg-061 D-2 / D-3 / D-5.
#
# The UI calls the /v1 handlers as plain functions, so their own
# ``note_identity`` (behind ``via_http``) never runs here. Each chatroom UI
# entry therefore calls ``note_identity`` itself, exactly once per request,
# under a ``ui:``-prefixed route name -- and nothing else counts it. Pinned per
# entry (9 entries x missing / unknown / registered) by
# ``tests/integration/test_ui_identity.py::test_each_ui_entry_counts_once_under_its_ui_route``.
#
# Reads take the identity from the ``conclair_identity`` cookie; writes from
# the form's ``owner`` / ``author``. The two are not linked: changing the
# navbar author must not silently switch whose cursor a read moves.
#
# The cookie is self-declared and unsigned (D-5): it records whose cursor a
# read moves, and grants nothing.
#
# The viewer is changed on its own page (GET /ui/viewer), not from the
# navbar: the navbar sits on pages that hold unsent drafts and only shows the
# viewer in force (PR #47 gate round 5). The change itself is an ordinary
# form post and a redirect: the whole
# page is re-rendered for the new viewer, so what a tab shows never depends
# on the order in which asynchronous responses arrive (PR #47 gate rounds 1-2).
# A tab drawn for another viewer than the cookie now names -- the cookie is
# browser-wide, so another tab may have changed it -- is not reloaded: its
# next message poll moves no cursor and shows a reload banner, so an unsent
# post survives (see ``thread_messages_fragment``; PR #47 gate round 3).

VIEWER_COOKIE = "conclair_identity"
#: A year: the choice is a preference, re-made whenever the reader wants.
VIEWER_COOKIE_MAX_AGE = 365 * 24 * 60 * 60


async def _note_ui_read(request: Request, session: SessionDep, route: str) -> str | None:
    """Count this UI read under ``ui:<route>``; return the reader to use.

    Returns the cookie's name only when it is in the registry copy. An
    unregistered name is treated as no cookie at all: counted, and no
    identity is handed on, so no cursor row is made for it.
    """
    viewer = request.cookies.get(VIEWER_COOKIE) or None
    reason = await note_identity(session, route=f"ui:{route}", identity=viewer)
    return viewer if reason is None else None


async def _registry_names(session: SessionDep) -> list[str]:
    async with session.begin():
        rows = await session.scalars(
            select(ChatroomIdentity.name).order_by(ChatroomIdentity.name)
        )
        return list(rows)


def _viewer_ctx(
    request: Request,
    names: list[str],
    *,
    selected: str | None = None,
    next_url: str = "/ui/",
) -> dict[str, Any]:
    """Context for ``partials/viewer_widget.html`` from one registry read."""
    current = selected if selected is not None else request.cookies.get(VIEWER_COOKIE, "")
    return {
        "viewer_names": names,
        # A cookie naming someone the registry no longer has shows as
        # unselected: that is how the reads treat it too.
        "viewer": current if current in names else "",
        "viewer_next": next_url,
    }


def _safe_next(value: str | None) -> str:
    """A same-site ``/ui/`` path to return to, else ``/ui/`` (no open redirect).

    The ``/ui/`` prefix is judged on the path a browser would resolve: a
    dot segment (``.``/``..``, also percent-encoded, at any decoding depth)
    or a backslash (which browsers read as ``/``) is refused, and so is a
    value ``urlsplit`` cannot parse. Pinned by
    ``tests/integration/test_ui_identity.py::test_set_viewer_returns_only_to_a_ui_path``
    and ``::test_malformed_return_url_falls_back_to_ui``.
    """
    if not value:
        return "/ui/"
    try:
        parts = urlsplit(value)
    except ValueError:
        return "/ui/"
    if parts.scheme or parts.netloc or not parts.path.startswith("/ui/"):
        return "/ui/"
    decoded = parts.path
    for _ in range(5):
        step = unquote(decoded)
        if step == decoded:
            break
        decoded = step
    else:
        return "/ui/"
    if "\\" in decoded or any(seg in (".", "..") for seg in decoded.split("/")):
        return "/ui/"
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in decoded):
        return "/ui/"
    return parts.path + (f"?{parts.query}" if parts.query else "")


@router.get(
    "/viewer/_widget",
    response_class=HTMLResponse,
    summary="Viewer (read-cursor identity) read-only navbar partial",
)
async def viewer_widget(request: Request, session: SessionDep) -> HTMLResponse:
    # Loaded by hx-get from pages that move no cursor; HTMX names the page
    # it was loaded into, which is where the switch page returns to.
    # HTMX sends the page URL absolute; only its path and query are kept.
    try:
        current = urlsplit(request.headers.get("HX-Current-URL", ""))
        next_url = _safe_next(current.path + (f"?{current.query}" if current.query else ""))
    except ValueError:
        next_url = "/ui/"
    names = await _registry_names(session)
    return _render(
        request,
        "partials/viewer_widget.html",
        _viewer_ctx(request, names, next_url=next_url),
    )


@router.get(
    "/viewer",
    response_class=HTMLResponse,
    summary="Viewer (read-cursor identity) switch page",
)
async def viewer_page(
    request: Request,
    session: SessionDep,
    next: Annotated[str, Query()] = "/ui/",  # noqa: A002 -- the query name
) -> HTMLResponse:
    """The only place the viewer is switched; it holds no draft to lose.

    Pinned by ``tests/integration/test_ui_identity.py::test_viewer_page_switches_from_a_page_without_drafts``.
    """
    target = _safe_next(next)
    names = await _registry_names(session)
    ctx = _base_ctx(None, "viewer")
    ctx.update(_viewer_ctx(request, names, next_url=target))
    ctx["viewer_inline"] = True
    return _render(request, "viewer_settings.html", ctx)


@router.post(
    "/viewer",
    response_class=HTMLResponse,
    response_model=None,
    summary="Set the viewer identity cookie (registered names only)",
)
async def viewer_set(
    request: Request,
    session: SessionDep,
    identity_name: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "/ui/",  # noqa: A002 -- the form field name
) -> HTMLResponse | RedirectResponse:
    """Set or clear the cookie and send the browser back to the page.

    One registry read decides membership. An unregistered name is refused
    with a 422 page and leaves the cookie as it was. Pinned by
    ``tests/integration/test_ui_identity.py::test_set_viewer_refuses_unregistered_name``.
    """
    target = _safe_next(next)
    names = await _registry_names(session)
    if identity_name and identity_name not in names:
        ctx = _base_ctx(None, "viewer")
        ctx.update(_viewer_ctx(request, names, next_url=target))
        ctx.update({"viewer_refused": identity_name, "viewer_back": target})
        ctx["viewer_inline"] = True
        return _render(request, "viewer_refused.html", ctx, status_code=422)
    response = RedirectResponse(target, status_code=303)
    if identity_name:
        response.set_cookie(
            VIEWER_COOKIE,
            identity_name,
            max_age=VIEWER_COOKIE_MAX_AGE,
            path="/",
            httponly=True,
            samesite="lax",
        )
    else:
        response.delete_cookie(VIEWER_COOKIE, path="/", httponly=True, samesite="lax")
    return response


# ---------------------------------------------------------------------------
# Landing
# ---------------------------------------------------------------------------


@router.get("/", response_class=HTMLResponse, summary="Landing page (project picker)")
async def landing(request: Request) -> HTMLResponse:
    return _render(request, "landing.html", _base_ctx(None, "landing"))


# ---------------------------------------------------------------------------
# Loop control (HOLD / RESUME)
# ---------------------------------------------------------------------------
#
# The widget lives at the top of the thread list page: that route already
# carries the project scope, and it is the screen a human is on when they
# decide to stop something.
#
# One template renders the widget for all three entry points (page
# include, 7s poll, button post), so "what the widget looks like" has a
# single definition. Errors render *inside* it rather than replacing it —
# swapping a flash partial over the widget would take the buttons and the
# poll trigger off the page, leaving no way to retry.

#: How long observed_at may go unrefreshed before the widget says the
#: loop might be down. Long enough to sit through an implementation turn,
#: short enough to notice a sweep that never started.
CONTROL_STALE_MINUTES = 15


async def _control_ctx(
    project: str,
    session: SessionDep,
    *,
    flash_error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    control = await api_get_control(project=project, session=session)
    history = await api_get_control_history(project=project, session=session, limit=3)

    # "Pending" only makes sense against a setting someone actually made.
    # An unconfigured project is running on the default; there is nothing
    # for the loop to catch up to, even though observed_state is null.
    diverged = control.configured and control.observed_state != control.desired_state

    stale = False
    if control.observed_at is not None:
        observed_at = control.observed_at
        if observed_at.tzinfo is None:
            observed_at = observed_at.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - observed_at).total_seconds()
        stale = age > CONTROL_STALE_MINUTES * 60

    return {
        "project": project,
        "control": control,
        "history": history,
        "diverged": diverged,
        "stale": stale,
        "stale_minutes": CONTROL_STALE_MINUTES,
        "flash_error": flash_error,
    }


@router.get(
    "/projects/{project}/control/_widget",
    response_class=HTMLResponse,
    summary="Loop control widget partial (HTMX polling target)",
)
async def control_widget_fragment(
    request: Request,
    project: ProjectPath,
    session: SessionDep,
) -> HTMLResponse:
    return _render(
        request,
        "partials/control_widget.html",
        await _control_ctx(project, session),
    )


@router.post(
    "/projects/{project}/control",
    response_class=HTMLResponse,
    summary="Set the desired loop control state (form post)",
)
async def control_set(
    request: Request,
    project: ProjectPath,
    session: SessionDep,
    state: Annotated[str, Form()],
    # conclair.js injects the navbar's author into every HTMX request as
    # `author`, so the widget needs no field of its own. It lands in
    # `actor` because that is what the record is: who says they did this.
    author: Annotated[str, Form()] = "",
) -> HTMLResponse:
    if (refused := await _principal_field_flash(request)) is not None:
        return refused
    try:
        body = SetControlRequest(state=state, actor=author)  # type: ignore[arg-type]
    except ValidationError:
        # Both failure modes are the operator's, and both are fixable
        # from this screen, so they get one sentence rather than a
        # pydantic dump: an unknown state can only come from a tampered
        # request, and a blank actor means the navbar field is empty.
        detail = (
            f"未知の state '{state}' です。"
            if state not in ("run", "supervised", "hold")
            else "author を入れてください (navbar 右上)。"
        )
        ctx = await _control_ctx(
            project,
            session,
            flash_error={"error_type": "ValidationError", "error": detail},
        )
        return _render(request, "partials/control_widget.html", ctx)

    try:
        await api_set_control(project=project, body=body, session=session)
    except ChatroomError as e:
        ctx = await _control_ctx(
            project,
            session,
            flash_error={"error_type": type(e).__name__, "error": e.message},
        )
        return _render(request, "partials/control_widget.html", ctx)

    return _render(
        request,
        "partials/control_widget.html",
        await _control_ctx(project, session),
    )


# ---------------------------------------------------------------------------
# Threads — list + detail
# ---------------------------------------------------------------------------


def _parse_status_filter(status_filter: list[str] | None) -> list[ThreadStatus] | None:
    """Strip blanks (HTML <select multiple> often submits empty options)."""
    if not status_filter:
        return None
    filtered = [s for s in status_filter if s]
    return filtered or None  # type: ignore[return-value]


@router.get(
    "/projects/{project}/threads",
    response_class=HTMLResponse,
    summary="Thread list page",
)
async def threads_page(
    request: Request,
    project: ProjectPath,
    session: SessionDep,
    status: Annotated[list[str] | None, Query()] = None,
    owner: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> HTMLResponse:
    # Titles only: counted, never a cursor (D-3).
    await _note_ui_read(request, session, "list_threads")
    parsed_status = _parse_status_filter(status)
    result = await api_list_threads(
        project=project,
        session=session,
        status_filter=parsed_status,
        owner=owner or None,
        limit=limit,
        offset=offset,
    )
    ctx = _base_ctx(project, "threads")
    ctx.update(
        {
            "result": result,
            "filter_status": parsed_status or [],
            "filter_owner": owner or "",
            "filter_limit": limit,
            "filter_offset": offset,
        }
    )
    # The control widget is part of this page's first paint rather than a
    # post-load fetch: an operator arriving to stop something should see
    # the current state immediately, not a blank box for one poll cycle.
    ctx.update(await _control_ctx(project, session))
    return _render(request, "thread_list.html", ctx)


@router.get(
    "/projects/{project}/threads/_rows",
    response_class=HTMLResponse,
    summary="Thread list rows (HTMX polling target)",
)
async def threads_fragment(
    request: Request,
    project: ProjectPath,
    session: SessionDep,
    status: Annotated[list[str] | None, Query()] = None,
    owner: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> HTMLResponse:
    await _note_ui_read(request, session, "list_threads")
    result = await api_list_threads(
        project=project,
        session=session,
        status_filter=_parse_status_filter(status),
        owner=owner or None,
        limit=limit,
        offset=offset,
    )
    return _render(
        request,
        "partials/thread_rows.html",
        {"project": project, "result": result},
    )


@router.get(
    "/projects/{project}/threads/{thread_id}",
    response_class=HTMLResponse,
    summary="Thread detail page",
)
async def thread_detail_page(
    request: Request,
    project: ProjectPath,
    thread_id: ThreadIdPath,
    session: SessionDep,
    mode: Annotated[Literal["full", "summary"], Query()] = "full",
    digest: Annotated[bool, Query()] = False,
) -> HTMLResponse:
    viewer = await _note_ui_read(request, session, "get_thread")
    ctx = _base_ctx(project, "threads")
    ctx.update(
        {
            "thread_id": thread_id,
            "mode": mode,
            "digest": digest,
            "can_generate_digest": _via_magickit(request),
        }
    )
    # Rendered inline rather than loaded afterwards, and from the viewer
    # this read resolved (not a second look at the cookie), so the page
    # shows the one its read used. ``shown_viewer`` goes back with every
    # poll of this page.
    next_url = _safe_next(
        request.url.path + (f"?{request.url.query}" if request.url.query else "")
    )
    ctx.update(
        _viewer_ctx(
            request, await _registry_names(session), selected=viewer or "", next_url=next_url
        )
    )
    ctx["viewer_inline"] = True
    ctx["shown_viewer"] = viewer or ""

    try:
        view = await api_get_thread(
            project=project,
            thread_id=thread_id,
            session=session,
            mode=mode,
            include_digest=digest,
            identity_name=viewer,
        )
    except ChatroomNotFoundError as e:
        ctx.update(
            {
                "view": None,
                "error_type": type(e).__name__,
                "error": e.message,
                "details": e.details,
            }
        )
        return _render(request, "thread_detail.html", ctx, status_code=404)

    ctx.update(_messages_ctx(project, thread_id, view, mode=mode, digest=digest))
    return _render(request, "thread_detail.html", ctx)


@router.get(
    "/projects/{project}/threads/{thread_id}/_messages",
    response_class=HTMLResponse,
    summary="Thread messages partial (HTMX polling target)",
)
async def thread_messages_fragment(
    request: Request,
    project: ProjectPath,
    thread_id: ThreadIdPath,
    session: SessionDep,
    mode: Annotated[Literal["full", "summary"], Query()] = "full",
    digest: Annotated[bool, Query()] = False,
    # The viewer the page was rendered for, fixed in its hx-vals at render
    # time -- not the live select, which may hold a choice still being posted.
    shown_viewer: Annotated[str, Query(max_length=200)] = "",
) -> HTMLResponse:
    # The 7-second poll returns bodies to an open page, so it reads like
    # the page does (D-3) -- but only as the viewer that page was rendered
    # for. If the cookie now resolves to someone else (another tab switched
    # or cleared it), this poll moves no cursor and shows a banner asking
    # the reader to reload; it does not reload by itself, so an unsent post
    # in the form is not thrown away. Pinned by
    # ``tests/integration/test_ui_identity.py::
    # test_poll_moves_no_cursor_and_prompts_when_the_page_was_drawn_for_another_viewer``.
    viewer = await _note_ui_read(request, session, "get_thread")
    stale = shown_viewer != (viewer or "")
    try:
        view = await api_get_thread(
            project=project,
            thread_id=thread_id,
            session=session,
            mode=mode,
            include_digest=digest,
            identity_name=None if stale else viewer,
        )
    except ChatroomNotFoundError as e:
        return _flash_response(request, e, status_code=404)

    ctx = _messages_ctx(project, thread_id, view, mode=mode, digest=digest)
    ctx["viewer_stale"] = stale
    return _render(request, "partials/message_list.html", ctx)


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


_EVENT_ACTIONS = ("open_thread", "post_message", "status_transition")


def _parse_action(action: str | None) -> str | None:
    if not action:
        return None
    if action not in _EVENT_ACTIONS:
        return None
    return action


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        # accept both "Z" suffix and naive ISO; normalize to aware UTC handled
        # by handler.
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


@router.get(
    "/projects/{project}/events",
    response_class=HTMLResponse,
    summary="Events timeline page",
)
async def events_page(
    request: Request,
    project: ProjectPath,
    session: SessionDep,
    thread_id: Annotated[str | None, Query(max_length=200)] = None,
    action: Annotated[str | None, Query(max_length=64)] = None,
    since: Annotated[str | None, Query(max_length=64)] = None,
    until: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> HTMLResponse:
    await _note_ui_read(request, session, "events")
    parsed_action = _parse_action(action)
    result = await api_list_events(
        project=project,
        session=session,
        thread_id=thread_id or None,
        action=parsed_action,  # type: ignore[arg-type]
        since=_parse_dt(since),
        until=_parse_dt(until),
        limit=limit,
        offset=offset,
    )
    ctx = _base_ctx(project, "events")
    ctx.update(
        {
            "result": result,
            "filter_thread_id": thread_id or "",
            "filter_action": parsed_action or "",
            "filter_since": since or "",
            "filter_until": until or "",
            "filter_limit": limit,
            "filter_offset": offset,
            "actions": _EVENT_ACTIONS,
        }
    )
    return _render(request, "events.html", ctx)


@router.get(
    "/projects/{project}/events/_rows",
    response_class=HTMLResponse,
    summary="Event rows partial (HTMX polling target)",
)
async def events_fragment(
    request: Request,
    project: ProjectPath,
    session: SessionDep,
    thread_id: Annotated[str | None, Query(max_length=200)] = None,
    action: Annotated[str | None, Query(max_length=64)] = None,
    since: Annotated[str | None, Query(max_length=64)] = None,
    until: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> HTMLResponse:
    await _note_ui_read(request, session, "events")
    result = await api_list_events(
        project=project,
        session=session,
        thread_id=thread_id or None,
        action=_parse_action(action),  # type: ignore[arg-type]
        since=_parse_dt(since),
        until=_parse_dt(until),
        limit=limit,
        offset=offset,
    )
    return _render(
        request,
        "partials/event_rows.html",
        {"project": project, "result": result},
    )


# ---------------------------------------------------------------------------
# Integrity
# ---------------------------------------------------------------------------


@router.get(
    "/projects/{project}/integrity",
    response_class=HTMLResponse,
    summary="Integrity audit page",
)
async def integrity_page(
    request: Request,
    project: ProjectPath,
    session: SessionDep,
) -> HTMLResponse:
    result = await api_check_integrity(
        project=project, session=session, settings=get_settings()
    )
    ctx = _base_ctx(project, "integrity")
    ctx["result"] = result
    return _render(request, "integrity.html", ctx)


@router.get(
    "/projects/{project}/integrity/_body",
    response_class=HTMLResponse,
    summary="Integrity audit body partial (HTMX polling target)",
)
async def integrity_fragment(
    request: Request,
    project: ProjectPath,
    session: SessionDep,
) -> HTMLResponse:
    result = await api_check_integrity(
        project=project, session=session, settings=get_settings()
    )
    return _render(
        request,
        "partials/integrity_body.html",
        {"project": project, "result": result},
    )


# ---------------------------------------------------------------------------
# Form posts — open / post / close
# ---------------------------------------------------------------------------
#
# Each POST endpoint:
#   1. parses Form(...) values, builds a pydantic Request schema
#   2. catches pydantic ValidationError → flash partial (200 OK)
#   3. awaits the corresponding /v1 handler in-process
#   4. catches ChatroomError → flash partial (200 OK)
#   5. returns success flash + an HX-* response header to drive the UI:
#       - HX-Redirect: full navigation (open_thread → detail)
#       - HX-Trigger: messagePosted → forces #messages partial re-fetch
#       - HX-Refresh: full reload (close → reflect resolved status)
#
# We always return status 200 + flash partial because HTMX swap behaviour on
# 4xx is server-defined and surfacing the error inline is more useful than
# letting the browser show a default error overlay.


def _validation_flash(request: Request, err: ValidationError) -> HTMLResponse:
    return _render(
        request,
        "partials/flash.html",
        {
            "error_type": "ValidationError",
            "error": "Form validation failed",
            "details": {"errors": err.errors()},
        },
    )


# Claims these handlers are structurally unable to honour. `role` is only
# meaningful once it has been checked against the identity's `allowed_roles`,
# and the two override flags only once the author has been confirmed human --
# all of which lives in Magickit, which owns identity. Conclair validates
# nothing by design.
_GATED_CLAIM_FIELDS = ("role", "owner_override_reason", "naysayer_override_reason")


def _gated_claim_flash(request: Request, supplied: list[str]) -> HTMLResponse:
    """Refuse a claim this path cannot validate, instead of dropping it.

    The forms carry these fields because the Magickit-served UI enforces them.
    Reaching Conclair directly (loopback :8115) bypasses that enforcement, so
    silently ignoring the field would be the worse failure: the post would
    succeed while `messages.role` stayed null, and the invariant "role is
    non-null <-> it passed allowed_roles validation" would look satisfied
    while the user believed they had declared one. Refusing says which door
    to use.
    """
    return _render(
        request,
        "partials/flash.html",
        {
            "error_type": "UngatedClaimRejected",
            "error": (
                "この経路 (conclair 直, :8115) は role / override を検証できません。"
                "Magickit 経由の UI から投稿してください。"
            ),
            "details": {"supplied_fields": supplied},
        },
    )


async def _principal_field_flash(request: Request) -> HTMLResponse | None:
    """422 flash if the form carries a principal field, else None.

    The form handlers declare their fields, so an undeclared
    ``authenticated_principal`` / ``relay_origin`` would otherwise be
    dropped without a word -- the same failure ``_gated_claim_flash`` exists
    to prevent. Only the UDS principal app records a principal
    (T-conclair-relay-principal-surface v1 §3, msg-027). A 422 rather than
    the usual 200 flash because this is the one refusal the design fixes to
    a status code. Pinned by
    ``tests/integration/test_principal_surface.py::test_web_form_refuses_principal_fields``.
    """
    form = await request.form()
    supplied = [key for key in PRINCIPAL_FIELDS if key in form]
    if not supplied:
        return None
    return _render(
        request,
        "partials/flash.html",
        {
            "error_type": "PrincipalFieldForbidden",
            "error": (
                "authenticated_principal / relay_origin はこの経路では送れません。"
            ),
            "details": {"fields": supplied},
        },
        status_code=422,
    )


def _gated_claims(**fields: str) -> list[str]:
    """Names of the supplied claim fields, in declaration order."""
    return [name for name in _GATED_CLAIM_FIELDS if fields.get(name)]


@router.post(
    "/projects/{project}/threads",
    response_class=HTMLResponse,
    summary="Open a new thread (form post)",
)
async def threads_open(
    request: Request,
    project: ProjectPath,
    session: SessionDep,
    thread_id: Annotated[str, Form()],
    title: Annotated[str, Form()],
    propose_content: Annotated[str, Form()],
    # Optional at the form layer so a missing owner reaches the count below
    # and is then refused by OpenThreadRequest (min_length=1) as a flash.
    owner: Annotated[str, Form()] = "",
    tags: Annotated[str, Form()] = "",
    commit_ref: Annotated[str, Form()] = "",
    role: Annotated[str, Form()] = "",
) -> HTMLResponse:
    # Counted first, like the API counts before it may refuse.
    await note_identity(session, route="ui:open_thread", identity=owner)
    if (refused := await _principal_field_flash(request)) is not None:
        return refused
    supplied = _gated_claims(role=role)
    if supplied:
        return _gated_claim_flash(request, supplied)

    try:
        body = OpenThreadRequest(
            thread_id=thread_id,
            title=title,
            owner=owner,
            propose_content=propose_content,
            tags=parse_csv(tags),
            commit_ref=commit_ref or None,
        )
    except ValidationError as e:
        return _validation_flash(request, e)

    try:
        result = await api_open_thread(project=project, body=body, session=session)
    except ChatroomError as e:
        return _flash_response(request, e)

    target = f"/ui/projects/{quote(project, safe='')}/threads/{quote(result.thread.thread_id, safe='')}"
    return _render(
        request,
        "partials/flash.html",
        {"message": f"opened thread '{result.thread.thread_id}' — redirecting…"},
        headers={"HX-Redirect": target},
    )


@router.post(
    "/projects/{project}/threads/{thread_id}/messages",
    response_class=HTMLResponse,
    summary="Post a message in a thread (form post)",
)
async def messages_post(
    request: Request,
    project: ProjectPath,
    thread_id: ThreadIdPath,
    session: SessionDep,
    type: Annotated[str, Form()],
    content: Annotated[str, Form()],
    # Optional at the form layer so a missing author is counted, then
    # refused by PostMessageRequest (min_length=1) as a flash.
    author: Annotated[str, Form()] = "",
    reply_to: Annotated[str, Form()] = "",
    references_threads: Annotated[str, Form()] = "",
    related_tasks: Annotated[str, Form()] = "",
    closes_thread: Annotated[str, Form()] = "",
    tags: Annotated[str, Form()] = "",
    commit_ref: Annotated[str, Form()] = "",
    role: Annotated[str, Form()] = "",
    owner_override_reason: Annotated[str, Form()] = "",
    naysayer_override_reason: Annotated[str, Form()] = "",
) -> HTMLResponse:
    await note_identity(session, route="ui:post_message", identity=author)
    if (refused := await _principal_field_flash(request)) is not None:
        return refused
    supplied = _gated_claims(
        role=role,
        owner_override_reason=owner_override_reason,
        naysayer_override_reason=naysayer_override_reason,
    )
    if supplied:
        return _gated_claim_flash(request, supplied)

    try:
        body = PostMessageRequest(
            type=type,  # type: ignore[arg-type]
            author=author,
            content=content,
            reply_to=reply_to or None,
            references_threads=parse_csv(references_threads),
            related_tasks=parse_csv(related_tasks),
            closes_thread=closes_thread or None,
            tags=parse_csv(tags),
            commit_ref=commit_ref or None,
        )
    except ValidationError as e:
        return _validation_flash(request, e)

    try:
        result = await api_post_message(
            project=project, thread_id=thread_id, body=body, session=session
        )
    except ChatroomError as e:
        return _flash_response(request, e)

    msg = f"posted {result.msg.msg_id} ({result.msg.type})"
    if result.thread_status_changed_to:
        msg += f" — status → {result.thread_status_changed_to}"

    return _render(
        request,
        "partials/flash.html",
        {"message": msg},
        headers={"HX-Trigger": "messagePosted"},
    )


@router.post(
    "/projects/{project}/threads/{thread_id}/close",
    response_class=HTMLResponse,
    summary="Close a thread (owner-only, form post)",
)
async def threads_close(
    request: Request,
    project: ProjectPath,
    thread_id: ThreadIdPath,
    session: SessionDep,
    summary_content: Annotated[str, Form()],
    # Optional at the form layer so a missing author is counted, then
    # refused by CloseThreadRequest (min_length=1) as a flash.
    author: Annotated[str, Form()] = "",
    affects_threads: Annotated[str, Form()] = "",
    related_tasks: Annotated[str, Form()] = "",
    tags: Annotated[str, Form()] = "",
    commit_ref: Annotated[str, Form()] = "",
    role: Annotated[str, Form()] = "",
    owner_override_reason: Annotated[str, Form()] = "",
    naysayer_override_reason: Annotated[str, Form()] = "",
) -> HTMLResponse:
    await note_identity(session, route="ui:close_thread", identity=author)
    if (refused := await _principal_field_flash(request)) is not None:
        return refused
    supplied = _gated_claims(
        role=role,
        owner_override_reason=owner_override_reason,
        naysayer_override_reason=naysayer_override_reason,
    )
    if supplied:
        return _gated_claim_flash(request, supplied)

    try:
        body = CloseThreadRequest(
            author=author,
            summary_content=summary_content,
            affects_threads=parse_csv(affects_threads),
            related_tasks=parse_csv(related_tasks),
            tags=parse_csv(tags),
            commit_ref=commit_ref or None,
        )
    except ValidationError as e:
        return _validation_flash(request, e)

    try:
        await api_close_thread(
            project=project, thread_id=thread_id, body=body, session=session
        )
    except ChatroomError as e:
        return _flash_response(request, e)

    return _render(
        request,
        "partials/flash.html",
        {"message": f"closed thread '{thread_id}'"},
        headers={"HX-Refresh": "true"},
    )


# Re-exported so future modules can attach more endpoints + reuse helpers.
__all__ = [
    "router",
    "_render",
    "_flash_response",
    "_base_ctx",
]
