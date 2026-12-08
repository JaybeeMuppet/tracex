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
               round(coalesce(sum(t.usd_value_approx) FILTER (WHERE t.direction = 'in'), 0), 2)  AS usd_in_approx,
               round(coalesce(sum(t.usd_value_approx) FILTER (WHERE t.direction = 'out'), 0), 2) AS usd_out_approx,
               array_agg(DISTINCT t.asset_symbol)                 AS assets,
               min(t.block_time)                                  AS first_seen,
               max(t.block_time)                                  AS last_seen
        FROM t
        LEFT JOIN stg_address_labels l ON l.address = t.counterparty
        GROUP BY t.counterparty, l.label, l.category
        ORDER BY usd_volume_approx DESC, transfers DESC
        LIMIT %(limit)s
    """, {"a": address, "limit": limit})


def wallet_transfers(conn, address: str) -> list[dict]:
    """Every non-spam transfer in and out of a wallet, oldest first, for the tracer.

    Both directions come back together because the tracer needs them together:
    a swap is a transfer out and a transfer in of another asset in the same
    transaction, and backward tracing walks the incoming side.
    """
    return _rows(conn, """
        SELECT transfer_id, tx_hash, block_time,
               CASE WHEN from_address = %(a)s THEN 'out' ELSE 'in' END AS direction,
               from_address, from_label, from_category, to_address, to_label, to_category,
               asset_symbol, asset_address, amount, usd_value_approx, is_priced, price_source, evidence_url
        FROM fct_transfers
        WHERE (from_address = %(a)s OR to_address = %(a)s) AND from_address <> to_address
          AND NOT is_spam_suspect
        ORDER BY block_time, transfer_id
    """, {"a": normalize_address(address)})


def first_native_inflows(conn, addresses: list[str]) -> dict[str, dict]:
    """The first ETH each wallet ever received: who funded it (typically its first gas money)."""
    if not addresses:
        return {}
    rows = _rows(conn, """
        SELECT DISTINCT ON (to_address)
               to_address AS address, from_address AS funder, from_label AS funder_label,
               from_category AS funder_category, amount, block_time, tx_hash, evidence_url
        FROM fct_transfers
        WHERE to_address = ANY(%(a)s) AND asset_address = 'eth' AND amount > 0
        ORDER BY to_address, block_time, transfer_id
    """, {"a": list(addresses)})
    return {r["address"]: r for r in rows}


def value_day(conn, addresses: list[str], forward: bool, since=None, until=None):
    """The day a trace values its funds at: the first priced transfer out of the starting
    wallets (forward), or the last priced transfer into them (backward)."""
    if forward:
        row = conn.execute("""SELECT min(block_time AT TIME ZONE 'UTC')::date FROM fct_transfers
                              WHERE from_address = ANY(%s) AND is_priced AND (%s::timestamptz IS NULL OR block_time >= %s)""",
                           (addresses, since, since)).fetchone()
    else:
        row = conn.execute("""SELECT max(block_time AT TIME ZONE 'UTC')::date FROM fct_transfers
                              WHERE to_address = ANY(%s) AND is_priced AND (%s::timestamptz IS NULL OR block_time <= %s)""",
                           (addresses, until, until)).fetchone()
    return row[0] if row else None


def prices_on(conn, day) -> dict:
    """USD price per priced asset on a day: that day's price (or the nearest day that has
    one, for tokens not moved that day), else the reference price."""
    rows = conn.execute("""
        WITH nearest AS (
            SELECT DISTINCT ON (asset_address) asset_address, usd_price
            FROM stg_asset_prices_daily
            ORDER BY asset_address, abs(day - %s::date)
        )
        SELECT coalesce(n.asset_address, p.asset_address), coalesce(n.usd_price, p.usd_price)
        FROM nearest n FULL OUTER JOIN stg_asset_prices p ON p.asset_address = n.asset_address
    """, (day,)).fetchall()
    return {a: price for a, price in rows}


def gas_by_day(conn, address: str) -> dict:
    """ETH paid in gas per UTC day by transactions this wallet sent."""
    rows = conn.execute("""
        SELECT (block_time AT TIME ZONE 'UTC')::date, sum(gas_fee_eth)
        FROM stg_transactions WHERE from_address = %s GROUP BY 1
    """, (normalize_address(address),)).fetchall()
    return {d: g for d, g in rows}


def contract_calls(conn, address: str, limit: int = 200) -> list[dict]:
    """Transactions this wallet sent that called a contract function or deployed a contract,
    whether or not value moved (approvals, Safe confirmations, swaps, deployments)."""
    return _rows(conn, """
        SELECT t.tx_hash, t.block_time, t.to_address AS contract, l.label AS contract_label,
               l.category AS contract_category, t.function_name, t.method_id, t.value_eth,
               t.is_failed, t.created_contract, t.gas_fee_eth,
               'https://etherscan.io/tx/' || t.tx_hash AS evidence_url
        FROM stg_transactions t
        LEFT JOIN stg_address_labels l ON l.address = t.to_address
        WHERE t.from_address = %(a)s
          AND (coalesce(t.method_id, '0x') <> '0x' OR t.created_contract IS NOT NULL)
        ORDER BY t.block_time DESC
        LIMIT %(limit)s
    """, {"a": normalize_address(address), "limit": limit})


def daily_prices(conn, assets: list[str]) -> dict:
    """{asset: [(day, price), ...]} sorted by day, for valuing balances over time."""
    if not assets:
        return {}
    out: dict = {}
    for a, d, p in conn.execute("""
        SELECT asset_address, day, usd_price FROM stg_asset_prices_daily
        WHERE asset_address = ANY(%s) ORDER BY asset_address, day
    """, (list(assets),)).fetchall():
        out.setdefault(a, []).append((d, p))
    return out


def reference_prices(conn) -> dict:
    return {a: p for a, p in conn.execute("SELECT asset_address, usd_price FROM stg_asset_prices").fetchall()}


def stale_wallets(conn, older_than_hours: int = 20, limit: int = 200) -> list[str]:
    """Wallets ingested in full whose last run is older than the given age: due a refresh."""
    return [r[0] for r in conn.execute("""
        SELECT address FROM wallet_ingestion_state
        WHERE complete AND (last_run_at IS NULL OR last_run_at < now() - make_interval(hours => %s))
        ORDER BY last_run_at NULLS FIRST LIMIT %s
    """, (older_than_hours, limit)).fetchall()]
