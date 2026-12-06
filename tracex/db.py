"""Database connection and migrations."""

import logging

import psycopg

from tracex.config import PROJECT_ROOT

log = logging.getLogger(__name__)
SQL_DIR = PROJECT_ROOT / "sql"


def connect(database_url: str) -> psycopg.Connection:
    return psycopg.connect(database_url, connect_timeout=15)


def migrate(conn: psycopg.Connection) -> list[str]:
    """Apply every sql/NNN_*.sql file not applied yet, in order. Returns the files applied."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " filename TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
    )
    done = {r[0] for r in conn.execute("SELECT filename FROM schema_migrations")}
    applied = []
    for path in sorted(SQL_DIR.glob("[0-9][0-9][0-9]_*.sql")):
        if path.name in done:
            continue
        log.info("Applying %s", path.name)
        conn.execute(path.read_text())
        conn.execute("INSERT INTO schema_migrations (filename) VALUES (%s)", (path.name,))
        applied.append(path.name)
    conn.commit()
    return applied
