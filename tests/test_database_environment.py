"""Demo and live data never share a database."""

from __future__ import annotations

import pytest

from neeldesk.config import NeeldeskEnv, Settings
from neeldesk.db import create_engine
from neeldesk.db.environment import DatabaseEnvironmentError, assert_database_environment
from neeldesk.db.migrations import run_migrations


def test_each_environment_selects_its_own_database():
    demo = Settings(_env_file=None, NEELDESK_ENV="demo", SESSION_SECRET_KEY="t" * 64,
                    DATABASE_DEMO_URL="sqlite+aiosqlite:///./d.db",
                    DATABASE_LIVE_URL="postgresql+psycopg://u:p@h/live")
    live = Settings(_env_file=None, NEELDESK_ENV="prod", SESSION_SECRET_KEY="t" * 64,
                    DATABASE_DEMO_URL="sqlite+aiosqlite:///./d.db",
                    DATABASE_LIVE_URL="postgresql+psycopg://u:p@h/live")
    assert demo.database_url == "sqlite+aiosqlite:///./d.db"
    assert live.database_url == "postgresql+psycopg://u:p@h/live"
    over = Settings(_env_file=None, NEELDESK_ENV="demo", SESSION_SECRET_KEY="t" * 64,
                    DATABASE_URL="sqlite+aiosqlite:///./x.db")
    assert over.database_url == "sqlite+aiosqlite:///./x.db"


def _fresh(tmp_path) -> Settings:
    return Settings(_env_file=None, NEELDESK_ENV="demo", SESSION_SECRET_KEY="t" * 64,
                    DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'env.db'}")


@pytest.mark.asyncio
async def test_a_database_refuses_the_other_kind_of_environment(tmp_path):
    engine = create_engine(_fresh(tmp_path))
    try:
        await run_migrations(engine)
        assert await assert_database_environment(engine, NeeldeskEnv.DEMO) == "sandbox"
        # demo, testnet and test are one family: no false alarm
        assert await assert_database_environment(engine, NeeldeskEnv.TESTNET) == "sandbox"
        with pytest.raises(DatabaseEnvironmentError) as err:
            await assert_database_environment(engine, NeeldeskEnv.PROD)
        assert "DATABASE_LIVE_URL" in str(err.value)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_a_database_first_used_by_prod_refuses_demo(tmp_path):
    engine = create_engine(_fresh(tmp_path))
    try:
        await run_migrations(engine)
        assert await assert_database_environment(engine, NeeldeskEnv.PROD) == "prod"
        with pytest.raises(DatabaseEnvironmentError):
            await assert_database_environment(engine, NeeldeskEnv.DEMO)
    finally:
        await engine.dispose()
