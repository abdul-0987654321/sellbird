# Running on Postgres (Supabase)

Sellbird keeps everything in SQLite, in one file under `data/`. That is the
right thing on your own machine. On a host with no disk — Render's free plan,
a container that is rebuilt on each deploy — the file goes away and takes every
company, person, campaign and reply with it.

This backend puts the same data in Postgres instead, so the host can restart as
often as it likes.

## Setting it up

1. Create a Postgres database. On Supabase, open your project, then
   **Connect**, and copy the **session pooler** URI — not the direct one, which
   is IPv6-only and most hosts cannot reach it.

2. Install the driver:

   ```
   pip install -e ".[postgres]"
   ```

3. Set two environment variables wherever Sellbird runs:

   ```
   SELLBIRD_DB=pg:sellbird
   SELLBIRD_PG_DSN=postgresql://postgres.xxxx:PASSWORD@aws-0-eu-west-2.pooler.supabase.com:5432/postgres
   ```

   `SELLBIRD_DB` chooses the backend; anything after `pg:` is just a name for
   the database in logs. Without `SELLBIRD_DB`, nothing changes and Sellbird
   uses SQLite exactly as before.

That is all. The tables are created on first connect, from the same migration
list the SQLite path uses.

## On Render

Add both variables under the service's **Environment**, then redeploy. The
disk block in `render.yaml` is no longer needed: nothing of value is written
to the container's filesystem any more.

## How it works

The stores are written against aiosqlite, so `sellbird/storage_pg.py` hands
back a connection shaped like aiosqlite's and rewrites each statement from
SQLite's dialect into Postgres on the way through: `?` placeholders become
`$1`, `INSERT OR IGNORE` becomes `ON CONFLICT DO NOTHING`, `json_extract`
becomes a JSON operator, `datetime('now', ?)` becomes an interval, and so on.

Two deliberate differences from a textbook Postgres schema, both to keep
behaviour identical to SQLite:

- **Timestamp columns are `TEXT`.** SQLite has no date type and the stores
  write ISO strings. Postgres would reject them.
- **Foreign keys are dropped.** SQLite never enforces them unless
  `PRAGMA foreign_keys=ON`, which Sellbird does not set, and the app relies on
  that: a prospect may carry an empty `company_id`.

Every table also gets a `_rid BIGSERIAL` column, standing in for SQLite's
implicit `rowid`, which several queries use to break ties by insertion order.

## Testing it

```
SELLBIRD_TEST_PG_DSN=postgresql://... python -m pytest tests/test_state_postgres.py
```

That re-runs the whole SQLite state suite against Postgres. It drops and
recreates every table in the database you point it at, so use a scratch one.
