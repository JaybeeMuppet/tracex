"""Read-side queries over the dbt marts (fct_transfers, dim_wallets).

Everything the API, the MCP server and the tracer need about one wallet comes
through here, so the SQL lives in one place.
"""

from __future__ import annotations

from datetime import datetime

import psycopg
from psycopg.rows import dict_row

from tracex.config import normalize_address


class ModelsMissing(RuntimeError):
    """The dbt models have not been built in this database yet."""


def _rows(conn: psycopg.Connection, sql: str, params) -> list[dict]:
    try:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(sql, params)
            return cur.fetchall()
    except psycopg.errors.UndefinedTable as exc:
        conn.rollback()
        raise ModelsMissing("The dbt models are not built yet. Run: uv run python -m tracex dbt build") from exc


def ingestion_state(conn, address: str) -> dict | None:
    rows = _rows(conn, "SELECT * FROM wallet_ingestion_state WHERE address = %s", (normalize_address(address),))
    return rows[0] if rows else None


def is_ingested(conn, address: str) -> bool:
    state = ingestion_state(conn, address)
    return bool(state and state["last_status"] == "ok")


def wallet_label(conn, address: str) -> dict | None:
    rows = _rows(conn, "SELECT label, detail, category, source FROM stg_address_labels WHERE address = %s",
                 (normalize_address(address),))
    return rows[0] if rows else None


def labels_for(conn, addresses: list[str]) -> dict[str, dict]:
    if not addresses:
        return {}
    rows = _rows(conn, "SELECT address, label, detail, category FROM stg_address_labels WHERE address = ANY(%s)",
                 (list(addresses),))
    return {r["address"]: r for r in rows}


def wallet_history(conn, address: str, since: datetime | None = None, until: datetime | None = None,
                   asset: str | None = None, include_spam: bool = False, limit: int = 500) -> list[dict]:
    """A wallet's transfers in and out, newest first."""
    address = normalize_address(address)
    where = ["(from_address = %(a)s OR to_address = %(a)s)"]
    params: dict = {"a": address, "limit": limit}
    if since:
        where.append("block_time >= %(since)s"); params["since"] = since
    if until:
        where.append("block_time <= %(until)s"); params["until"] = until
    if asset:
        where.append("(lower(asset_symbol) = lower(%(asset)s) OR asset_address = lower(%(asset)s))")
        params["asset"] = asset
    if not include_spam:
        where.append("NOT is_spam_suspect")
    sql = f"""
        SELECT tx_hash, block_number, block_time,
               CASE WHEN from_address = %(a)s THEN 'out' ELSE 'in' END AS direction,
               from_address, from_label, to_address, to_label,
               asset_symbol, asset_address, amount, usd_value_approx, transfer_type, evidence_url
        FROM fct_transfers
        WHERE {' AND '.join(where)}
        ORDER BY block_time DESC, transfer_id
        LIMIT %(limit)s
    """
    return _rows(conn, sql, params)


def wallet_summary(conn, address: str) -> dict:
    address = normalize_address(address)
    rows = _rows(conn, """
        SELECT count(*) FILTER (WHERE to_address = %(a)s)                           AS transfers_in,
               count(*) FILTER (WHERE from_address = %(a)s)                         AS transfers_out,
               coalesce(sum(usd_value_approx) FILTER (WHERE to_address = %(a)s), 0)   AS usd_in_approx,
               coalesce(sum(usd_value_approx) FILTER (WHERE from_address = %(a)s), 0) AS usd_out_approx,
               min(block_time) AS first_seen, max(block_time) AS last_seen,
               count(DISTINCT CASE WHEN from_address = %(a)s THEN to_address ELSE from_address END) AS counterparties
        FROM fct_transfers
        WHERE (from_address = %(a)s OR to_address = %(a)s) AND NOT is_spam_suspect
    """, {"a": address})
    out = rows[0]
    out["address"] = address
    out["label"] = wallet_label(conn, address)
    out["ingestion"] = ingestion_state(conn, address)
    return out


def counterparties(conn, address: str, direction: str = "both", limit: int = 20) -> list[dict]:
    """Wallets this one deals with most, ranked by approximate USD volume then transfer count."""
    address = normalize_address(address)
    if direction not in ("in", "out", "both"):
        raise ValueError("direction must be 'in', 'out' or 'both'")
    dir_filter = {"in": "to_address = %(a)s", "out": "from_address = %(a)s",
                  "both": "(from_address = %(a)s OR to_address = %(a)s)"}[direction]
    return _rows(conn, f"""
        WITH t AS (
            SELECT CASE WHEN from_address = %(a)s THEN to_address ELSE from_address END AS counterparty,
                   CASE WHEN from_address = %(a)s THEN 'out' ELSE 'in' END            AS direction,
                   asset_symbol, amount, usd_value_approx, block_time
            FROM fct_transfers
            WHERE {dir_filter} AND NOT is_spam_suspect
        )
        SELECT t.counterparty,
               l.label, l.category,
               count(*)                                           AS transfers,
               count(*) FILTER (WHERE t.direction = 'in')         AS transfers_in,
               count(*) FILTER (WHERE t.direction = 'out')        AS transfers_out,
               round(coalesce(sum(t.usd_value_approx), 0), 2)     AS usd_volume_approx,
               array_agg(DISTINCT t.asset_symbol)                 AS assets,
               min(t.block_time)                                  AS first_seen,
               max(t.block_time)                                  AS last_seen
        FROM t
        LEFT JOIN stg_address_labels l ON l.address = t.counterparty
        GROUP BY t.counterparty, l.label, l.category
        ORDER BY usd_volume_approx DESC, transfers DESC
        LIMIT %(limit)s
    """, {"a": address, "limit": limit})


def outgoing_after(conn, address: str, after: datetime | None, asset: str | None = None) -> list[dict]:
    """Outgoing transfers of a wallet from a point in time, for the tracer."""
    params: dict = {"a": address}
    where = ["from_address = %(a)s", "to_address <> %(a)s", "NOT is_spam_suspect"]
    if after is not None:
        where.append("block_time >= %(after)s"); params["after"] = after
    if asset:
        where.append("(lower(asset_symbol) = lower(%(asset)s) OR asset_address = lower(%(asset)s))")
        params["asset"] = asset
    else:
        where.append("is_priced")
    return _rows(conn, f"""
        SELECT tx_hash, block_time, to_address, to_label, to_category, asset_symbol, asset_address,
               amount, usd_value_approx, evidence_url
        FROM fct_transfers WHERE {' AND '.join(where)}
        ORDER BY block_time, transfer_id
    """, params)


def unpriced_outgoing_count(conn, address: str, after: datetime | None) -> int:
    params: dict = {"a": address}
    extra = ""
    if after is not None:
        extra = " AND block_time >= %(after)s"; params["after"] = after
    rows = _rows(conn, f"SELECT count(*) AS n FROM fct_transfers WHERE from_address = %(a)s"
                       f" AND NOT is_priced AND NOT is_spam_suspect{extra}", params)
    return rows[0]["n"]
