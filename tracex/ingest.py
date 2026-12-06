"""Ingest a wallet's full history into the raw tables, idempotently and resumably.

For each endpoint (ETH transactions, internal transfers, token transfers):

1. Start at the wallet's checkpoint + 1 (block 0 on the first run).
2. Stop at the latest *final* block: latest block minus CONFIRMATIONS, so a
   chain reorganisation cannot leave rows that were later dropped.
3. Upsert rows on their natural key: a re-run adds 0 duplicates.
4. Save the rows and the new checkpoint in ONE transaction, so a crash can
   never record progress without the rows, or rows without progress.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field

import psycopg

from tracex.config import Settings, normalize_address
from tracex.rows import BUILDERS
from tracex.sources.explorer import AllProvidersFailed, ExplorerClient

log = logging.getLogger(__name__)

# endpoint -> (raw table, checkpoint column, columns in insert order)
TARGETS = {
    "txlist": ("raw_transactions", "last_block_txlist",
               ["tx_hash", "block_number", "from_address", "to_address", "source_provider", "payload"]),
    "txlistinternal": ("raw_internal_transfers", "last_block_internal",
                       ["transfer_key", "tx_hash", "block_number", "from_address", "to_address",
                        "source_provider", "payload"]),
    "tokentx": ("raw_token_transfers", "last_block_tokentx",
                ["transfer_key", "tx_hash", "block_number", "token_address", "from_address", "to_address",
                 "source_provider", "payload"]),
}
PG_TYPES = {"block_number": "bigint", "payload": "jsonb"}
BATCH = 1000


@dataclass
class EndpointResult:
    fetched: int = 0
    inserted: int = 0
    from_block: int = 0
    to_block: int = 0
    truncated: bool = False


@dataclass
class IngestSummary:
    address: str
    final_block: int
    endpoints: dict[str, EndpointResult] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return not any(r.truncated for r in self.endpoints.values())


def upsert(conn: psycopg.Connection, table: str, columns: list[str], rows: list[dict]) -> int:
    """Insert rows, skipping existing keys. Returns how many rows were new.

    One statement per batch (INSERT ... SELECT FROM unnest), so loading
    thousands of rows over the network to Neon takes a few round trips.
    """
    key = columns[0]
    inserted = 0
    for i in range(0, len(rows), BATCH):
        batch = rows[i:i + BATCH]
        arrays = [[r[c] for r in batch] for c in columns]
        select = ", ".join(
            f"u.{c}::{PG_TYPES.get(c, 'text')}" for c in columns
        )
        unnest = ", ".join(f"%s::text[]" for _ in columns)
        sql = (
            f"INSERT INTO {table} ({', '.join(columns)}) "
            f"SELECT {select} FROM unnest({unnest}) AS u({', '.join(columns)}) "
            f"ON CONFLICT ({key}) DO UPDATE SET last_seen_at = now() "
            f"RETURNING (xmax = 0) AS inserted"
        )
        params = [[None if v is None else str(v) for v in arr] for arr in arrays]
        inserted += sum(1 for (new,) in conn.execute(sql, params).fetchall() if new)
    return inserted


def make_call_logger(database_url: str):
    """API call logger with its own connection, so log rows survive a rolled-back load."""
    conn = psycopg.connect(database_url, autocommit=True, connect_timeout=15)

    def write(entry: dict) -> None:
        conn.execute(
            "INSERT INTO api_call_log (provider, action, address, params, attempt, outcome, rows, duration_ms, error)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (entry["provider"], entry["action"], entry["address"], json.dumps(entry["params"]),
             entry["attempt"], entry["outcome"], entry["rows"], entry["duration_ms"], entry["error"]),
        )
    return write


def ingest_wallet(conn: psycopg.Connection, client: ExplorerClient, settings: Settings,
                  address: str, max_rows: int = 20_000) -> IngestSummary:
    address = normalize_address(address)
    conn.execute(
        "INSERT INTO wallet_ingestion_state (address, chain_id) VALUES (%s, %s) ON CONFLICT (address) DO NOTHING",
        (address, settings.chain_id),
    )
    conn.commit()

    try:
        final_block = client.block_number() - settings.confirmations
        summary = IngestSummary(address=address, final_block=final_block)
        for action, (table, checkpoint, columns) in TARGETS.items():
            last_done = conn.execute(
                f"SELECT {checkpoint} FROM wallet_ingestion_state WHERE address = %s", (address,)
            ).fetchone()[0]
            start = last_done + 1
            if start > final_block:
                summary.endpoints[action] = EndpointResult(from_block=start, to_block=last_done)
                continue

            fetched = client.fetch_account_rows(action, address, start, final_block, max_rows=max_rows)
            rows = BUILDERS[action](fetched.items)
            with conn.transaction():
                inserted = upsert(conn, table, columns, rows)
                conn.execute(
                    f"UPDATE wallet_ingestion_state SET {checkpoint} = %s WHERE address = %s",
                    (fetched.last_complete_block, address),
                )
            conn.commit()
            summary.endpoints[action] = EndpointResult(
                fetched=len(rows), inserted=inserted, from_block=start,
                to_block=fetched.last_complete_block, truncated=fetched.truncated,
            )
            log.info("%s %s: %d rows fetched, %d new, blocks %d to %d%s", address, action, len(rows),
                     inserted, start, fetched.last_complete_block, " (row cap hit, resume later)" if fetched.truncated else "")
    except (AllProvidersFailed, psycopg.Error) as exc:
        conn.rollback()
        conn.execute(
            "UPDATE wallet_ingestion_state SET last_run_at = now(), last_status = 'error', last_error = %s"
            " WHERE address = %s", (str(exc)[:1000], address),
        )
        conn.commit()
        raise

    conn.execute(
        "UPDATE wallet_ingestion_state SET last_run_at = now(), last_status = 'ok', last_error = NULL,"
        " complete = %s WHERE address = %s", (summary.complete, address),
    )
    conn.commit()
    return summary
