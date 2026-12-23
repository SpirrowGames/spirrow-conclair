"""SQLAlchemy ORM models."""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Common DeclarativeBase for all chatroom tables."""


# Re-export concrete models so `Base.metadata` includes them when this
# package is imported (alembic env.py imports this for autogenerate).
from spirrow_conclair.models.agent_session import AgentSession  # noqa: E402, F401
from spirrow_conclair.models.digest import ThreadDigest  # noqa: E402, F401
from spirrow_conclair.models.event import ChatroomEvent  # noqa: E402, F401
from spirrow_conclair.models.idempotency_key import (  # noqa: E402, F401
    MessageIdempotencyKey,
)
from spirrow_conclair.models.identity import (  # noqa: E402, F401
    ChatroomIdentity,
    IdentityRegistryMeta,
    IdentityWarning,
)
from spirrow_conclair.models.listener_start import ListenerStart  # noqa: E402, F401
from spirrow_conclair.models.message import Message  # noqa: E402, F401
from spirrow_conclair.models.operator_end import AgentSessionOperatorEnd  # noqa: E402, F401
from spirrow_conclair.models.project_control import (  # noqa: E402, F401
    ProjectControl,
    ProjectControlHistory,
    ProjectSummonHistory,
)
from spirrow_conclair.models.read_cursor import ActorReadCursor  # noqa: E402, F401
from spirrow_conclair.models.thread import Thread  # noqa: E402, F401

__all__ = [
    "Base",
    "AgentSession",
    "Thread",
    "Message",
    "MessageIdempotencyKey",
    "ChatroomEvent",
    "ActorReadCursor",
    "ChatroomIdentity",
    "IdentityRegistryMeta",
    "IdentityWarning",
    "ThreadDigest",
    "ProjectControl",
    "ProjectControlHistory",
    "ProjectSummonHistory",
    "AgentSessionOperatorEnd",
    "ListenerStart",
]
