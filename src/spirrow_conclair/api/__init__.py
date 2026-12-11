"""FastAPI routers."""

from spirrow_conclair.api.agent_sessions import router as agent_sessions_router
from spirrow_conclair.api.control import router as control_router
from spirrow_conclair.api.digest import router as digest_router
from spirrow_conclair.api.events import router as events_router
from spirrow_conclair.api.identities import router as identities_router
from spirrow_conclair.api.integrity import router as integrity_router
from spirrow_conclair.api.messages import router as messages_router
from spirrow_conclair.api.projects import router as projects_router
from spirrow_conclair.api.read_cursor import router as read_cursor_router
from spirrow_conclair.api.threads import router as threads_router

__all__ = [
    "agent_sessions_router",
    "control_router",
    "digest_router",
    "events_router",
    "identities_router",
    "integrity_router",
    "messages_router",
    "projects_router",
    "read_cursor_router",
    "threads_router",
]
