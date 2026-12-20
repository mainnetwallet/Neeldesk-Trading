"""Keep demo and live data apart: a database belongs to one kind of environment.

Orders, fills, positions, equity history, the kill-switch state, ``live_enabled`` and the
account risk governor's day baseline are all stored without an environment column.  Reusing a
demo database for ``prod`` (or the other way round) would mix a virtual account's history with
a real account's, so the risk governor would compare real equity against demo equity.  The
first start stamps the database; any later start with the other kind of environment refuses.

``demo``, ``testnet`` and ``test`` are one family (``sandbox``); ``prod`` is the other.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine

from neeldesk.config import NeeldeskEnv
from neeldesk.db.engine import session_factory
from neeldesk.db.models import SystemState

STATE_KEY = "environment_family"


class DatabaseEnvironmentError(RuntimeError):
    """The database was used by the other kind of environment."""


def environment_family(env: NeeldeskEnv) -> str:
    return "prod" if env.is_production else "sandbox"


async def assert_database_environment(engine: AsyncEngine, env: NeeldeskEnv) -> str:
    """Stamp a new database with the environment family, or refuse a mismatching one.

    Returns the family.  Raises :class:`DatabaseEnvironmentError` on a mismatch; there is
    deliberately no bypass.
    """
    family = environment_family(env)
    sessions = session_factory(engine)
    async with sessions() as session:
        row = await session.get(SystemState, STATE_KEY)
        if row is None:
            session.add(SystemState(key=STATE_KEY, value=family))
            await session.commit()
            return family
        stored = str(row.value)
    if stored != family:
        raise DatabaseEnvironmentError(
            f"This database was used with a {stored!r} environment but NEELDESK_ENV="
            f"{env.value!r} is a {family!r} one. Demo and live data must not share a database: "
            "point DATABASE_DEMO_URL / DATABASE_LIVE_URL at two different databases "
            "(or delete the demo database if its data is disposable)."
        )
    return family
