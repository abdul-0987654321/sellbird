"""A Postgres storage backend, for running Sellbird where there is no disk.

Registered under the prefix ``pg``: a locator like ``pg:sellbird`` sends every
store through Postgres instead of a SQLite file. Built for Supabase (or any
Postgres), so a host with an ephemeral filesystem — Render's free plan, a
container that restarts — keeps its data.

The connection string comes from ``SELLBIRD_PG_DSN`` (or ``DATABASE_URL``).
On Supabase use the *session pooler* string: the direct one is IPv6-only and
most hosts are not.

How it works: the stores are written against aiosqlite, so this module hands
back a connection shaped like aiosqlite's and rewrites each statement from
SQLite's dialect into Postgres on the way through (:func:`translate`). The
schema is the same ``MIGRATIONS`` list the SQLite path uses, translated the
same way, so the two stay in step as the project changes.
"""

from __future__ import annotations

import os
import re
import sqlite3
from typing import Any, Iterable, Sequence

from sellbird import storage

DSN_ENV = ("SELLBIRD_PG_DSN", "DATABASE_URL")

# Every table gets this column so SQLite's implicit ``rowid`` (used for
# insertion-order tie-breaks) keeps working.
ROWID = "_rid"


def dsn() -> str:
    for name in DSN_ENV:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    raise RuntimeError(
        "No Postgres connection string: set SELLBIRD_PG_DSN (Supabase: the session pooler URI)."
    )


# ── SQLite → Postgres ──────────────────────────────────────────────────────

def _split_literals(sql: str) -> list[tuple[bool, str]]:
    """The statement as (is_string_literal, text) pieces, with SQL comments
    dropped. One scan, so an apostrophe inside a comment ("the code's own")
    never looks like the start of a string."""
    pieces: list[tuple[bool, str]] = []
    buf: list[str] = []
    i, n = 0, len(sql)

    def flush() -> None:
        if buf:
            pieces.append((False, "".join(buf)))
            buf.clear()

    while i < n:
        ch = sql[i]
        if ch == "'":
            flush()
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            pieces.append((True, sql[i : j + 1]))
            i = j + 1
        elif ch == '"':  # a quoted identifier: not a string, but never rewritten
            flush()
            j = sql.find('"', i + 1)
            j = n - 1 if j == -1 else j
            pieces.append((True, sql[i : j + 1]))
            i = j + 1
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j == -1 else j  # the newline itself is kept
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = n if j == -1 else j + 2
        else:
            buf.append(ch)
            i += 1
    flush()
    return pieces


def _outside_strings(sql: str, rewrite) -> str:
    return "".join(text if literal else rewrite(text) for literal, text in _split_literals(sql))


def placeholders(sql: str) -> str:
    """``?`` → ``$1, $2, …``, left alone inside string literals."""
    count = 0

    def rewrite(part: str) -> str:
        nonlocal count
        out = []
        for ch in part:
            if ch == "?":
                count += 1
                out.append(f"${count}")
            else:
                out.append(ch)
        return "".join(out)

    return _outside_strings(sql, rewrite)


_JSON_EXTRACT = re.compile(r"json_extract\(\s*([^,]+?)\s*,\s*'\$\.([A-Za-z0-9_]+)'\s*\)")
_JULIANDAY = re.compile(r"julianday\(", re.I)
_DATETIME_NOW_ARG = re.compile(r"datetime\(\s*'now'\s*,\s*([^)]+?)\s*\)", re.I)
_DATETIME_NOW = re.compile(r"datetime\(\s*'now'\s*\)", re.I)
_DATE_NOW = re.compile(r"date\(\s*'now'\s*\)", re.I)
_DATE_CALL = re.compile(r"\bdate\(\s*([^()]+?)\s*\)", re.I)
_DATETIME_ARG = re.compile(r"\bdatetime\(\s*([^(),]+?)\s*,\s*([^(),]+?)\s*\)", re.I)
_DATETIME_CALL = re.compile(r"\bdatetime\(\s*([^(),]+?)\s*\)", re.I)
_STRFTIME = re.compile(r"strftime\(\s*'([^']+)'\s*,\s*([^)]+?)\s*\)", re.I)
# SQLite has no real date type: its TIMESTAMP columns are text, and the stores
# write and compare ISO strings. Postgres is strict, so these stay TEXT.
_TIMESTAMP_COL = re.compile(r"\bTIMESTAMP\b(?!\s*\))", re.I)
_CURRENT_TIMESTAMP = re.compile(r"\bCURRENT_TIMESTAMP\b", re.I)
_NOW_TEXT = "to_char(NOW() AT TIME ZONE 'utc', 'YYYY-MM-DD HH24:MI:SS')"
_AUTOINC = re.compile(r"INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT", re.I)
_IFNULL = re.compile(r"\bIFNULL\s*\(", re.I)
_GROUP_CONCAT = re.compile(r"\bGROUP_CONCAT\s*\(\s*([^),]+?)\s*\)", re.I)
_COLLATE_INDEX = re.compile(r"\(\s*([A-Za-z0-9_]+)\s+COLLATE\s+NOCASE\s*\)", re.I)
_COLLATE = re.compile(r"\s+COLLATE\s+NOCASE", re.I)
# SQLite compares with ``IS``/``IS NOT`` against any value; Postgres needs
# IS [NOT] DISTINCT FROM for anything that isn't NULL/TRUE/FALSE.
_IS_NOT = re.compile(r"\bIS\s+NOT\s+(?=['$]|$)", re.I)
_IS = re.compile(r"\bIS\s+(?=['$]|$)", re.I)
# Sellbird never turns SQLite's foreign keys on, so they are not enforced
# there. Postgres would enforce them, which would reject rows the app
# writes on purpose (an empty company_id, a conversation before its person).
_REFERENCES = re.compile(r"\s+REFERENCES\s+[A-Za-z0-9_]+\s*\([^)]*\)", re.I)
_DO_UPDATE = re.compile(
    r"(INSERT\s+INTO\s+([A-Za-z0-9_]+).*?ON\s+CONFLICT\s*(?:\([^)]*\))?\s*DO\s+UPDATE\s+SET\s+)(.*)$",
    re.I | re.S,
)
_INSTR = re.compile(r"\binstr\(\s*([^,]+?)\s*,\s*([^)]+?)\s*\)", re.I)
_ROWID = re.compile(r"(?<![A-Za-z0-9_])rowid(?![A-Za-z0-9_])", re.I)

# SQLite format codes → Postgres to_char patterns.
_TIME_FORMATS = {
    "%Y-%m-%d %H:%M:%S": "YYYY-MM-DD HH24:MI:SS",
    "%Y-%m-%dT%H:%M:%S": 'YYYY-MM-DD"T"HH24:MI:SS',
    "%Y-%m-%d": "YYYY-MM-DD",
    "%Y-%m": "YYYY-MM",
    "%H": "HH24",
    "%H:%M": "HH24:MI",
    "%I": "HH12",
    "%w": "D",
    "%s": "epoch",
}


def _interval(expr: str) -> str:
    """A SQLite datetime() modifier as a Postgres interval expression."""
    expr = expr.strip()
    if expr.startswith("$"):  # a bound parameter, e.g. datetime('now', ?)
        return f"({expr}::text)::interval"
    if expr.startswith("'") and expr.endswith("'"):
        return f"INTERVAL {expr}"
    return f"({expr}::text)::interval"


def _functions(part: str) -> str:
    part = _JSON_EXTRACT.sub(r"((\1)::jsonb ->> '\2')", part)
    part = _DATETIME_NOW_ARG.sub(
        lambda m: (
            "to_char((NOW() AT TIME ZONE 'utc') + "
            f"{_interval(m.group(1))}, 'YYYY-MM-DD HH24:MI:SS')"
        ),
        part,
    )
    part = _DATETIME_NOW.sub(_NOW_TEXT, part)
    part = _DATETIME_ARG.sub(
        lambda m: (
            f"to_char(({m.group(1)})::text::timestamp + {_interval(m.group(2))},"
            " 'YYYY-MM-DD HH24:MI:SS')"
        ),
        part,
    )
    part = _DATETIME_CALL.sub(
        lambda m: f"to_char(({m.group(1)})::text::timestamp, 'YYYY-MM-DD HH24:MI:SS')", part
    )
    part = _DATE_NOW.sub("to_char(NOW() AT TIME ZONE 'utc', 'YYYY-MM-DD')", part)
    part = _STRFTIME.sub(
        lambda m: (
            f"to_char(({m.group(2)})::text::timestamp, '{_TIME_FORMATS.get(m.group(1), 'YYYY-MM-DD')}')"
            if m.group(1) != "%s"
            else f"EXTRACT(EPOCH FROM ({m.group(2)})::text::timestamp)"
        ),
        part,
    )
    part = _JULIANDAY.sub("_julianday(", part)
    part = _IFNULL.sub("COALESCE(", part)
    part = _GROUP_CONCAT.sub(r"string_agg(\1, ',')", part)
    part = _INSTR.sub(r"position(\2 in \1)", part)
    part = _COLLATE_INDEX.sub(r"(lower(\1))", part)
    part = _COLLATE.sub("", part)
    return part


def _identifiers(part: str) -> str:
    """Rewrites that must never touch the inside of a string literal."""
    return _ROWID.sub(ROWID, part)


def _dates(part: str) -> str:
    """``date(col)`` → ``(col)::date``, after the 'now' forms are already gone."""
    return _DATE_CALL.sub(
        lambda m: m.group(0) if m.group(1).upper().startswith("CURRENT_") else f"(({m.group(1)})::date)",
        part,
    )


_PRIMARY_KEYS: dict[str, str] = {}


def _conflict_target(sql: str) -> str:
    """The ON CONFLICT target for an INSERT OR REPLACE, from the schema's primary keys."""
    m = re.search(r"INSERT\s+OR\s+REPLACE\s+INTO\s+([A-Za-z0-9_]+)", sql, re.I)
    table = m.group(1).lower() if m else ""
    return _PRIMARY_KEYS.get(table, "")


def _insert_or_replace(sql: str) -> str:
    m = re.search(
        r"INSERT\s+OR\s+REPLACE\s+INTO\s+([A-Za-z0-9_]+)\s*\(([^)]*)\)", sql, re.I
    )
    if not m:
        return sql.replace("INSERT OR REPLACE INTO", "INSERT INTO")
    columns = [c.strip() for c in m.group(2).split(",") if c.strip()]
    key = _conflict_target(sql) or columns[0]
    keys = [k.strip() for k in key.split(",")]
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in columns if c not in keys)
    sql = re.sub(r"INSERT\s+OR\s+REPLACE\s+INTO", "INSERT INTO", sql, flags=re.I)
    if not updates:
        return sql.rstrip().rstrip(";") + f" ON CONFLICT ({key}) DO NOTHING"
    return sql.rstrip().rstrip(";") + f" ON CONFLICT ({key}) DO UPDATE SET {updates}"


def _split_assignments(text: str) -> list[str]:
    """``a = 1, b = f(x, y)`` as parts, splitting only on top-level commas."""
    parts, depth, buf = [], 0, []
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf))
    return parts


def _qualify_upsert(sql: str) -> str:
    """In ``DO UPDATE SET col = col + 1``, the bare ``col`` on the right is
    ambiguous in Postgres. Point it at the row already there, which is what
    SQLite means. The left of each ``=`` is a target column, which Postgres
    forbids qualifying, so it is left exactly as it is."""
    m = _DO_UPDATE.search(sql)
    if not m:
        return sql
    head, table, clause = m.group(1), m.group(2), m.group(3)

    assignments = _split_assignments(clause)
    names = {
        a.split("=", 1)[0].strip().split(".")[-1]
        for a in assignments
        if "=" in a
    }

    out = []
    for assignment in assignments:
        if "=" not in assignment:
            out.append(assignment)
            continue
        target, _, value = assignment.partition("=")
        # The target keeps its bare name; only the value is qualified.
        for name in names:
            value = re.sub(
                rf"(?<![.\w]){name}\b(?!\s*\.)", f"{table}.{name}", value
            )
        value = value.replace(f"excluded.{table}.", "excluded.")
        value = value.replace(f"EXCLUDED.{table}.", "EXCLUDED.")
        out.append(f"{target.strip()} = {value.strip()}")

    return sql[: m.start()] + head + ", ".join(out)


def translate(sql: str, *, schema: bool = False) -> str:
    """One SQLite statement as Postgres. ``schema=True`` for DDL."""
    if re.match(r"\s*PRAGMA", sql, re.I):
        return "SELECT 1"

    if re.search(r"INSERT\s+OR\s+REPLACE\s+INTO", sql, re.I):
        sql = _insert_or_replace(sql)
    elif re.search(r"INSERT\s+OR\s+IGNORE\s+INTO", sql, re.I):
        sql = re.sub(r"INSERT\s+OR\s+IGNORE\s+INTO", "INSERT INTO", sql, flags=re.I)
        if not re.search(r"ON\s+CONFLICT", sql, re.I):
            sql = sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"

    sql = _IS_NOT.sub("IS DISTINCT FROM ", sql)
    sql = _IS.sub("IS NOT DISTINCT FROM ", sql)
    # Function calls can hold string literals ("instr(email, '@')"), so these
    # run over the whole statement; only the identifier pass avoids literals.
    sql = _functions(sql)
    sql = _outside_strings(sql, _identifiers)
    sql = _dates(sql)
    sql = _qualify_upsert(sql)

    if schema:
        sql = _AUTOINC.sub("BIGSERIAL PRIMARY KEY", sql)
        sql = _TIMESTAMP_COL.sub("TEXT", sql)
        sql = _REFERENCES.sub("", sql)
        sql = _CURRENT_TIMESTAMP.sub(_NOW_TEXT, sql)
        sql = re.sub(r"\bAUTOINCREMENT\b", "", sql, flags=re.I)

    return placeholders(sql)


# ── The schema ─────────────────────────────────────────────────────────────

_CREATE_TABLE = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z0-9_]+)\s*\((.*?)\n\s*\);",
    re.I | re.S,
)
_TRIGGER = re.compile(r"CREATE\s+TRIGGER.*?END;", re.I | re.S)


def _record_primary_key(table: str, body: str) -> None:
    inline = re.search(r"([A-Za-z0-9_]+)\s+[A-Za-z]+[^,]*PRIMARY\s+KEY", body, re.I)
    table_level = re.search(r"PRIMARY\s+KEY\s*\(([^)]*)\)", body, re.I)
    if table_level:
        _PRIMARY_KEYS[table.lower()] = ", ".join(
            c.strip() for c in table_level.group(1).split(",")
        )
    elif inline:
        _PRIMARY_KEYS[table.lower()] = inline.group(1)


def _add_rowid(script: str) -> str:
    """Give every table the serial column that stands in for SQLite's rowid."""

    def rewrite(m: re.Match) -> str:
        table, body = m.group(1), m.group(2)
        _record_primary_key(table, body)
        if re.search(rf"\b{ROWID}\b", body) or re.search(r"BIGSERIAL", body, re.I):
            return m.group(0)
        return f"CREATE TABLE IF NOT EXISTS {table} ({body},\n        {ROWID} BIGSERIAL\n    );"

    return _CREATE_TABLE.sub(rewrite, script)


_PG_TRIGGER = """
CREATE OR REPLACE FUNCTION trg_observations_signal_known() RETURNS trigger AS $fn$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM signal_codes WHERE code = NEW.signal_code) THEN
        RAISE EXCEPTION 'unknown signal_code: not in signal_codes vocabulary';
    END IF;
    RETURN NEW;
END;
$fn$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_observations_signal_known ON observations;
CREATE TRIGGER trg_observations_signal_known
    BEFORE INSERT ON observations
    FOR EACH ROW EXECUTE FUNCTION trg_observations_signal_known();
"""

_JULIANDAY_FN = """
CREATE OR REPLACE FUNCTION _julianday(ts anyelement) RETURNS double precision AS $fn$
    SELECT EXTRACT(EPOCH FROM ($1::text)::text::timestamp) / 86400.0 + 2440587.5;
$fn$ LANGUAGE sql IMMUTABLE;
"""


def strip_comments(sql: str) -> str:
    """The statement with its SQL comments removed."""
    return "".join(text for _, text in _split_literals(sql))


def statements(script: str) -> list[str]:
    """A multi-statement script split into statements, comments removed first,
    so an apostrophe inside a comment never looks like a string literal."""
    return [s for s in strip_comments(script).split(";") if s.strip()]


def _has_sql(statement: str) -> bool:
    """False for a fragment that is only whitespace and SQL comments."""
    body = re.sub(r"--[^\n]*", "", statement)
    return bool(body.strip())


def schema_statements() -> list[str]:
    """The SQLite migrations, as Postgres statements to run in order."""
    from sellbird.state import MIGRATIONS  # imported late: state imports storage

    out = [_JULIANDAY_FN]
    for script in MIGRATIONS:
        script = _add_rowid(script)
        has_trigger = bool(_TRIGGER.search(script))
        script = _TRIGGER.sub("", script)
        for statement in statements(script):
            out.append(translate(statement, schema=True))
        if has_trigger:
            out.append(_PG_TRIGGER)
    return out


# ── An aiosqlite-shaped connection ─────────────────────────────────────────


class _Cursor:
    """What ``execute`` hands back: awaitable, an async context manager, and iterable."""

    def __init__(self, rows: Sequence[Any], rowcount: int, lastrowid: int | None):
        self._rows = list(rows)
        self._index = 0
        self.rowcount = rowcount
        self.lastrowid = lastrowid

    async def fetchone(self):
        if self._index >= len(self._rows):
            return None
        row = self._rows[self._index]
        self._index += 1
        return row

    async def fetchall(self):
        rows = self._rows[self._index :]
        self._index = len(self._rows)
        return rows

    async def fetchmany(self, size: int = 1):
        rows = self._rows[self._index : self._index + size]
        self._index += len(rows)
        return rows

    async def close(self):
        return None

    def __aiter__(self):
        return self

    async def __anext__(self):
        row = await self.fetchone()
        if row is None:
            raise StopAsyncIteration
        return row

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __await__(self):
        async def _self():
            return self

        return _self().__await__()


class _Execute:
    """``await db.execute(...)`` and ``async with db.execute(...)`` both work."""

    def __init__(self, run):
        self._run = run
        self._cursor: _Cursor | None = None

    async def _get(self) -> _Cursor:
        if self._cursor is None:
            self._cursor = await self._run()
        return self._cursor

    def __await__(self):
        return self._get().__await__()

    async def __aenter__(self) -> _Cursor:
        return await self._get()

    async def __aexit__(self, *exc):
        return False


_RETURNING = re.compile(r"^\s*INSERT\s+INTO\s+([A-Za-z0-9_]+)", re.I)


class PgConnection:
    """An aiosqlite-shaped connection over asyncpg."""

    def __init__(self, conn):
        self._conn = conn
        self.row_factory = None  # accepted and ignored: asyncpg Records already behave

    # -- the aiosqlite surface --

    def execute(self, sql: str, parameters: Iterable[Any] = ()) -> _Execute:
        return _Execute(lambda: self._run(sql, tuple(parameters or ())))

    def executemany(self, sql: str, seq_of_parameters: Iterable[Iterable[Any]]) -> _Execute:
        rows = [tuple(p or ()) for p in seq_of_parameters]
        return _Execute(lambda: self._run_many(sql, rows))

    def executescript(self, script: str) -> _Execute:
        return _Execute(lambda: self._run_script(script))

    async def commit(self):
        return None  # asyncpg autocommits outside an explicit transaction

    async def rollback(self):
        return None

    async def close(self):
        await self._conn.close()

    # -- the work --

    async def _run(self, sql: str, params: tuple) -> _Cursor:
        query = translate(sql)
        try:
            if re.match(r"\s*(SELECT|WITH|.*RETURNING\s*$)", query, re.I | re.S):
                rows = await self._conn.fetch(query, *params)
                return _Cursor(rows, len(rows), None)
            lastrowid = None
            insert = _RETURNING.match(query)
            if insert and ROWID not in query:
                try:
                    rows = await self._conn.fetch(f"{query} RETURNING {ROWID}", *params)
                    lastrowid = rows[0][0] if rows else None
                    return _Cursor([], len(rows), lastrowid)
                except Exception:
                    pass  # no such column (a view, or a table without it)
            status = await self._conn.execute(query, *params)
            return _Cursor([], _affected(status), lastrowid)
        except Exception as exc:  # noqa: BLE001 — mapped below
            raise _mapped(exc, query) from exc

    async def _run_many(self, sql: str, rows: list[tuple]) -> _Cursor:
        query = translate(sql)
        try:
            await self._conn.executemany(query, rows)
        except Exception as exc:  # noqa: BLE001
            raise _mapped(exc, query) from exc
        return _Cursor([], len(rows), None)

    async def _run_script(self, script: str) -> _Cursor:
        for statement in statements(script):
                query = translate(statement, schema=True)
                try:
                    await self._conn.execute(query)
                except Exception as exc:  # noqa: BLE001
                    raise _mapped(exc, query) from exc
        return _Cursor([], 0, None)


def _affected(status: str) -> int:
    parts = (status or "").split()
    return int(parts[-1]) if parts and parts[-1].isdigit() else 0


def _mapped(exc: Exception, query: str) -> Exception:
    import asyncpg

    if isinstance(exc, asyncpg.exceptions.IntegrityConstraintViolationError):
        return storage.IntegrityError(str(exc))
    if isinstance(exc, asyncpg.exceptions.RaiseError):
        return storage.IntegrityError(str(exc))
    if isinstance(exc, asyncpg.PostgresError):
        return sqlite3.OperationalError(f"{exc} — in: {query}")
    return exc


# ── The backend ────────────────────────────────────────────────────────────


class PostgresBackend:
    """Routes ``pg:<name>`` locators to one Postgres database."""

    def __init__(self):
        self._schema_ready: set[str] = set()

    async def _open(self, timeout: float):
        import asyncpg

        return await asyncpg.connect(dsn(), timeout=timeout, statement_cache_size=0)

    async def connect(self, name: str, *, timeout: float = 30.0):
        conn = await self._open(timeout)
        if name not in self._schema_ready:
            await self._ensure_schema(conn)
            self._schema_ready.add(name)
        return PgConnection(conn)

    async def _ensure_schema(self, conn) -> None:
        exists = await conn.fetchval("SELECT to_regclass('public.prospects')")
        if exists:
            return
        for statement in schema_statements():
            await conn.execute(statement)

    async def check_schema(self, name: str) -> None:
        conn = await self._open(30.0)
        try:
            if not await conn.fetchval("SELECT to_regclass('public.prospects')"):
                await self._ensure_schema(conn)
            self._schema_ready.add(name)
        finally:
            await conn.close()

    def exists(self, name: str) -> bool:
        return any(os.environ.get(v, "").strip() for v in DSN_ENV)


storage.register_backend("pg", PostgresBackend())
