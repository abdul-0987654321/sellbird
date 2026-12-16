"""The SQLite state tests, re-run against the Postgres backend.

Skipped unless ``SELLBIRD_TEST_PG_DSN`` names a Postgres database to use
(the tests drop and recreate every table in it, so point it at a scratch
database, never a real one).
"""

import os

import pytest
import pytest_asyncio

pytest.importorskip("asyncpg")

DSN = os.environ.get("SELLBIRD_TEST_PG_DSN", "").strip()

pytestmark = pytest.mark.skipif(not DSN, reason="SELLBIRD_TEST_PG_DSN is not set")

if DSN:
    os.environ["SELLBIRD_PG_DSN"] = DSN
    import sellbird.storage_pg  # noqa: F401  (registers the 'pg' backend)

    from sellbird.state import StateManager

    import tests.test_state as sqlite_tests
    import tests.test_state_extra as sqlite_tests_extra

    LOCATOR = "pg:sellbird_test"

    async def _blank_database():
        import asyncpg

        import sellbird.storage_pg as pg

        conn = await asyncpg.connect(pg.dsn())
        try:
            await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        finally:
            await conn.close()
        pg.storage.split(LOCATOR)[0]._schema_ready.clear()

    @pytest_asyncio.fixture
    async def state():
        """A StateManager on a freshly created Postgres schema."""
        await _blank_database()
        sm = StateManager(LOCATOR)
        await sm.init_db()
        yield sm

    def _adopt(module):
        """Re-expose the module's tests here, so they run against Postgres
        with the fixture above instead of the SQLite one."""
        for name, obj in vars(module).items():
            if name.startswith("test_") and callable(obj):
                globals()[name] = obj

    _adopt(sqlite_tests)
    _adopt(sqlite_tests_extra)
