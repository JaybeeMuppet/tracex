"""TraceX command line.

    uv run python -m tracex migrate                 create / update the database tables
    uv run python -m tracex ingest 0xADDRESS        ingest a wallet's full history
    uv run python -m tracex status [0xADDRESS]      show what has been ingested
"""

import argparse
import logging
import sys

from tracex.config import get_settings, normalize_address
from tracex.db import connect, migrate
from tracex.ingest import ingest_wallet, make_call_logger
from tracex.sources.explorer import AllProvidersFailed, ExplorerClient, default_providers


def cmd_migrate(settings, args):
    with connect(settings.database_url) as conn:
        applied = migrate(conn)
    print("Applied: " + ", ".join(applied) if applied else "Database already up to date.")


def cmd_ingest(settings, args):
    client = ExplorerClient(
        default_providers(settings.etherscan_api_key, settings.chain_id),
        call_logger=make_call_logger(settings.database_url),
    )
    with connect(settings.database_url) as conn:
        migrate(conn)
        for address in args.addresses:
            try:
                s = ingest_wallet(conn, client, settings, address, max_rows=args.max_rows)
            except ValueError as exc:
                print(f"Skipped: {exc}")
                continue
            except AllProvidersFailed as exc:
                print(f"{address}: every provider failed ({exc}). Progress so far is saved; run again to resume.")
                continue
            print(f"\n{s.address}  (final block {s.final_block:,})")
            for action, r in s.endpoints.items():
                note = "  row cap hit, run again to continue" if r.truncated else ""
                print(f"  {action:<15} {r.fetched:>7,} fetched  {r.inserted:>7,} new{note}")
            print("  complete" if s.complete else "  partial: run the same command again to resume")


def cmd_status(settings, args):
    with connect(settings.database_url) as conn:
        migrate(conn)
        if args.address:
            where, params = "WHERE address = %s", (normalize_address(args.address),)
        else:
            where, params = "", ()
        rows = conn.execute(
            "SELECT address, last_block_txlist, last_block_internal, last_block_tokentx, complete,"
            f" last_status, last_run_at FROM wallet_ingestion_state {where} ORDER BY last_run_at DESC NULLS LAST",
            params,
        ).fetchall()
        counts = {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                  for t in ("raw_transactions", "raw_internal_transfers", "raw_token_transfers")}
    print(f"{'wallet':<44} {'txlist':>11} {'internal':>11} {'tokentx':>11}  status")
    for a, b1, b2, b3, complete, status, _ in rows:
        print(f"{a:<44} {b1:>11,} {b2:>11,} {b3:>11,}  {status or '-'}{'' if complete else ' (partial)'}")
    print("\nRows: " + ", ".join(f"{t} {n:,}" for t, n in counts.items()))


def main():
    parser = argparse.ArgumentParser(prog="tracex", description="TraceX blockchain forensics")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate", help="create or update the database tables")
    p = sub.add_parser("ingest", help="ingest one or more wallets")
    p.add_argument("addresses", nargs="+")
    p.add_argument("--max-rows", type=int, default=20_000,
                   help="max rows per endpoint per run (big wallets resume on the next run)")
    p = sub.add_parser("status", help="show ingested wallets")
    p.add_argument("address", nargs="?")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its request lines would print the API key
    settings = get_settings()
    {"migrate": cmd_migrate, "ingest": cmd_ingest, "status": cmd_status}[args.command](settings, args)


if __name__ == "__main__":
    sys.exit(main())
