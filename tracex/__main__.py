"""TraceX command line.

    uv run python -m tracex migrate                 create / update the database tables
    uv run python -m tracex ingest 0xADDRESS        ingest a wallet's full history
    uv run python -m tracex status [0xADDRESS]      show what has been ingested
    uv run python -m tracex dbt build               build and test the dbt models
    uv run python -m tracex history 0xADDRESS       a wallet's transfers
    uv run python -m tracex counterparties 0xADDRESS
    uv run python -m tracex trace 0xADDR [0xADDR..] multi-hop fund trace (--json FILE to save it)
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
    client = _client(settings)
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


def cmd_dbt(settings, args):
    from tracex.dbt_runner import run_dbt
    return run_dbt(args.dbt_args or ["build"])


def _client(settings):
    return ExplorerClient(default_providers(settings.etherscan_api_key, settings.chain_id),
                          call_logger=make_call_logger(settings.database_url))


def _usd(v):
    return f"${float(v or 0):,.0f}"


def cmd_history(settings, args):
    from tracex.engine import queries
    with connect(settings.database_url) as conn:
        rows = queries.wallet_history(conn, args.address, asset=args.asset, limit=args.limit)
    for r in rows:
        other = r["to_address"] if r["direction"] == "out" else r["from_address"]
        label = (r["to_label"] if r["direction"] == "out" else r["from_label"]) or ""
        print(f"{r['block_time']:%Y-%m-%d %H:%M}  {r['direction']:<3} {r['amount']:>18,.4f} {r['asset_symbol']:<8}"
              f" {_usd(r['usd_value_approx']):>12}  {other} {label}")
    print(f"\n{len(rows)} transfers")


def cmd_counterparties(settings, args):
    from tracex.engine import queries
    with connect(settings.database_url) as conn:
        rows = queries.counterparties(conn, args.address, direction=args.direction, limit=args.limit)
    for r in rows:
        print(f"{r['counterparty']}  {r['transfers']:>5} transfers  {_usd(r['usd_volume_approx']):>14}  "
              f"{','.join(r['assets'])[:30]:<30} {r['label'] or ''}")


def _amount(value, unit: str) -> str:
    return f"~{_usd(value)}" if unit == "USD (approx)" else f"{float(value):,.4f} {unit}"


def cmd_trace(settings, args):
    import json
    from tracex.engine.trace import REASONS, TraceConfig, make_ingester, trace_funds
    config = TraceConfig(max_hops=args.hops, top_n=args.top, min_usd=args.min_usd, asset=args.asset)
    with connect(settings.database_url) as conn:
        migrate(conn)
        t = trace_funds(conn, args.addresses, config, ingest=make_ingester(conn, _client(settings), settings))
    st = t.stats
    print(f"\nTraced {st['wallets']} wallets ({st['wallets_ingested_on_demand']} ingested on demand), "
          f"{st['transfers']} transfers, {_amount(st['traced_out_of_sources'], t.value_unit)} out of the source wallets.\n")
    print("MAJOR DESTINATIONS")
    print("traced = share of the stolen funds attributed here (first in, first out)")
    print("observed = total of the transfers on the traced paths into it\n")
    for i, d in enumerate(t.destinations[:args.top_destinations], 1):
        name = d.label or d.inferred_label or "unlabelled"
        amounts = ", ".join(f"{v:,.4f} {k}" for k, v in d.received.items())
        print(f"{i}. {d.address}  {name}  hop {d.hop}")
        print(f"   traced {_amount(d.traced_value_in, t.value_unit)}   observed ~{_usd(d.received_usd_approx)} ({amounts})")
        print(f"   {REASONS[d.terminal_reason]}")
        for path in t.paths_to(d.address)[:2]:
            print("   path: " + " -> ".join(p[:10] + "..." for p in path))
    if t.unspent:
        print("\nFUNDS STILL SITTING (traced funds that never left)")
        for n in t.unspent[:args.top_destinations]:
            print(f"- {n.address}  hop {n.hop}  {_amount(n.traced_value_unspent, t.value_unit)}")
    if t.inferences:
        print("\nINFERENCES (not proof)")
        for inf in t.inferences:
            print(f"- [{inf.confidence}] {inf.statement}")
    for note in t.notes:
        print(f"note: {note}")
    if args.json:
        with open(args.json, "w") as f:
            json.dump(t.to_dict(), f, indent=2)
        print(f"\nFull trace saved to {args.json}")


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
    p = sub.add_parser("history", help="a wallet's transfers, newest first")
    p.add_argument("address"); p.add_argument("--asset"); p.add_argument("--limit", type=int, default=50)
    p = sub.add_parser("counterparties", help="a wallet's top counterparties")
    p.add_argument("address"); p.add_argument("--direction", default="both", choices=["in", "out", "both"])
    p.add_argument("--limit", type=int, default=20)
    p = sub.add_parser("trace", help="multi-hop fund trace from one or more wallets")
    p.add_argument("addresses", nargs="+")
    p.add_argument("--hops", type=int, default=3); p.add_argument("--top", type=int, default=5)
    p.add_argument("--min-usd", type=float, default=100.0); p.add_argument("--asset")
    p.add_argument("--top-destinations", type=int, default=5); p.add_argument("--json")
    p = sub.add_parser("dbt", help="run dbt (default: build) with the connection from DATABASE_URL")
    p.add_argument("dbt_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its request lines would print the API key
    settings = get_settings()
    from tracex.engine.queries import ModelsMissing
    commands = {"migrate": cmd_migrate, "ingest": cmd_ingest, "status": cmd_status, "dbt": cmd_dbt,
                "history": cmd_history, "counterparties": cmd_counterparties, "trace": cmd_trace}
    try:
        return commands[args.command](settings, args)
    except ModelsMissing as exc:
        print(exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
