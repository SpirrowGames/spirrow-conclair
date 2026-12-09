"""Route sets: the UDS app has exactly the four writes; TCP has no relay."""

from __future__ import annotations

from fastapi.routing import APIRoute

from spirrow_conclair.config import Settings
from spirrow_conclair.main import create_app
from spirrow_conclair.principal_app import create_principal_app

_SETTINGS = Settings(database_url="postgresql+asyncpg://u:p@127.0.0.1:1/x")

UDS_ROUTES = {
    ("POST", "/v1/projects/{project}/threads"),
    ("POST", "/v1/projects/{project}/threads/{thread_id}/messages"),
    ("POST", "/v1/projects/{project}/threads/{thread_id}/close"),
    ("POST", "/v1/projects/{project}/threads/{thread_id}/relay"),
}


def _routes(app) -> set[tuple[str, str]]:  # type: ignore[no-untyped-def]
    out = set()
    for route in app.routes:
        methods = getattr(route, "methods", None) or {"*"}
        for method in methods:
            out.add((method, getattr(route, "path", "")))
    return out


def test_principal_app_has_exactly_the_four_writes() -> None:
    app = create_principal_app(_SETTINGS)
    api_routes = {
        (m, r.path) for r in app.routes if isinstance(r, APIRoute) for m in r.methods
    }
    assert api_routes == UDS_ROUTES
    # No docs, no static, no UI: every route is one of the four.
    assert _routes(app) == UDS_ROUTES


def test_tcp_app_has_no_relay_route() -> None:
    app = create_app(_SETTINGS)
    assert not [path for _, path in _routes(app) if path.endswith("/relay")]
