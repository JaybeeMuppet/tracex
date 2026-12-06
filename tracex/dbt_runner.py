"""Run dbt with the connection taken from DATABASE_URL.

dbt's profiles.yml wants host, user, password and so on as separate values.
Rather than duplicating the secret in .env, this splits DATABASE_URL into
TRACEX_DB_* environment variables that transform/profiles.yml reads.
"""

from __future__ import annotations

import os
from urllib.parse import parse_qs, unquote, urlparse

from tracex.config import PROJECT_ROOT, get_settings

TRANSFORM_DIR = PROJECT_ROOT / "transform"


def export_db_env(database_url: str) -> None:
    url = urlparse(database_url)
    if url.scheme not in ("postgres", "postgresql"):
        raise SystemExit("DATABASE_URL must start with postgresql://")
    query = parse_qs(url.query)
    os.environ.update({
        "TRACEX_DB_HOST": url.hostname or "localhost",
        "TRACEX_DB_PORT": str(url.port or 5432),
        "TRACEX_DB_USER": unquote(url.username or ""),
        "TRACEX_DB_PASSWORD": unquote(url.password or ""),
        "TRACEX_DB_NAME": (url.path or "/postgres").lstrip("/"),
        "TRACEX_DB_SSLMODE": query.get("sslmode", ["prefer"])[0],
    })


def run_dbt(args: list[str]) -> int:
    """Run a dbt command (e.g. ['build']) against the TraceX dbt project. Returns 0 on success."""
    from dbt.cli.main import dbtRunner

    export_db_env(get_settings().database_url)
    os.environ.setdefault("DBT_SEND_ANONYMOUS_USAGE_STATS", "false")
    full = [*args, "--project-dir", str(TRANSFORM_DIR), "--profiles-dir", str(TRANSFORM_DIR)]
    result = dbtRunner().invoke(full)
    return 0 if result.success else 1
