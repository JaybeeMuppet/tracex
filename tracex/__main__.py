"""TraceX command line.

    uv run python -m tracex migrate                 create / update the database tables
    uv run python -m tracex ingest 0xADDRESS        ingest a wallet's full history
    uv run python -m tracex status [0xADDRESS]      show what has been ingested
    uv run python -m tracex dbt build               build and test the dbt models
    uv run python -m tracex history 0xADDRESS       a wallet's transfers
    uv run python -m tracex counterparties 0xADDRESS
    uv run python -m tracex trace 0xADDR [0xADDR..] forward trace: where the money went (--json FILE)
    uv run python -m tracex origins 0xADDRESS       backward trace: where the money came from
    uv run python -m tracex prices                  fetch daily USD prices for the days in the data
    uv run python -m tracex report 0xADDR [0xADDR..] investigation report: report.md (--json report.json)
    uv run python -m tracex refresh                 update every ingested wallet and prices (daily job)

    uv run uvicorn tracex.api:app                   REST API, docs at http://127.0.0.1:8000/docs
    uv run python -m tracex.mcp_server              MCP server for Claude Desktop (stdio)
"""

import argparse
import logging
from datetime import date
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
    with connect(settings.database_url) as conn:
        migrate(conn)          # dbt reads the raw tables, so they must exist first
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


def _options(args, direction: str):
    from tracex.service import TraceOptions
    return TraceOptions(direction=direction, hops=args.hops, top=args.top, min_usd=args.min_usd, asset=args.asset,
                        stop_at=tuple(args.stop_at or ()), refresh_prices=not args.no_prices,
                        value_date=date.fromisoformat(args.value_date) if args.value_date else None)


def _run_trace(settings, args, direction: str):
    import json
    from tracex import service
    with connect(settings.database_url) as conn:
        migrate(conn)
        try:
            t = service.run_trace(conn, settings, args.addresses, _options(args, direction))
        except service.TraceXError as exc:
            print(f"Error: {exc}")
            return 2
    _print_trace(t, args)
    if args.json:
        with open(args.json, "w") as f:
            json.dump(t.to_dict(), f, indent=2)
        print(f"\nFull trace saved to {args.json}")


def _short(a: str) -> str:
    return a[:10] + "..."


def _print_trace(t, args):
    st, forward = t.stats, t.direction == "forward"

    def amounts(d):
        return ", ".join(f"{float(v):,.4f} {k}" for k, v in d.items() if v) or "-"
    if forward:
        print(f"\nTraced {st['wallets']} wallets ({st['wallets_ingested_on_demand']} ingested on demand), "
              f"{st['transfers']} transfers, ~{_usd(st['traced_out_of_sources'])} out of the starting wallets.\n")
        print("MAJOR DESTINATIONS")
        print("traced   = the traced coins that reached it (first in, first out, converted only at swaps),")
    else:
        print(f"\nTraced back {st['wallets']} wallets ({st['wallets_ingested_on_demand']} ingested on demand), "
              f"{st['transfers']} transfers, ~{_usd(st['traced_out_of_sources'])} into the wallet(s).\n")
        print("ORIGINS (where the funds came from)")
        print("traced   = the coins explained by this origin (most recent inflows first, converted only at swaps),")
    if t.value_date:
        print(f"           in USD at {t.value_date} prices" + (", the day the funds first moved" if forward else ""))
    print("observed = all transfers on the traced paths into it, each at its own day's price\n")
    for i, d in enumerate(t.destinations[:args.top_destinations], 1):
        name = d.label or d.inferred_label or "unlabelled"
        print(f"{i}. {d.address}  {name}  hop {d.hop}")
        print(f"   traced   {amounts(d.traced_received)}  (~{_usd(d.traced_value_in)})")
        print(f"   observed {amounts(d.received)}  (~{_usd(d.received_usd_approx)})")
        print(f"   {t.explain(d.terminal_reason)}")
        for path in t.paths_to(d.address)[:2]:
            print("   path: " + " -> ".join(_short(p) for p in path))
    if t.unspent:
        print("\nFUNDS STILL SITTING (traced coins that never left)")
        for n in t.unspent[:args.top_destinations]:
            print(f"- {n.address}  hop {n.hop}  {amounts(n.traced_unspent)}  (~{_usd(n.traced_value_unspent)})")
    if t.swaps:
        print("\nSWAPS (the value stayed with the wallet in another asset)")
        for sw in t.swaps[:10]:
            sold = ", ".join(f"{float(x['amount']):,.4f} {x['asset_symbol']}" for x in sw.sold)
            bought = ", ".join(f"{float(x['amount']):,.4f} {x['asset_symbol']}" for x in sw.bought)
            print(f"- {sw.wallet}  {sw.block_time:%Y-%m-%d}  {sold} -> {bought}  {sw.evidence_url}")
    key = [r for r in t.relations if r.notable]
    if key:
        print("\nRELATIONS (observed on-chain)")
        for r in key:
            print(f"- {r.statement}")
    if t.inferences:
        print("\nINFERENCES (not proof)")
        for inf in t.inferences:
            print(f"- [{inf.confidence}] {inf.statement}")
    if t.unpriced:
        print("\nUNPRICED TOKENS MOVED BY THE STARTING WALLETS (not followed: no confident price)")
        for u in t.unpriced[:10]:
            print(f"- {float(u['amount']):,.4f} {u['asset_symbol']}  ({u['transfers']} transfers)  {u['asset_address']}")
        print("  Follow one with --asset <symbol or token address>.")
    for note in t.notes:
        print(f"note: {note}")


def cmd_trace(settings, args):
    return _run_trace(settings, args, "forward")


def cmd_origins(settings, args):
    return _run_trace(settings, args, "backward")


def cmd_prices(settings, args):
    from tracex.service import refresh_prices
    with connect(settings.database_url) as conn:
        migrate(conn)
        added = refresh_prices(conn)
    print(f"Daily prices: {added} rows added." if added else "Daily prices already up to date.")


def cmd_refresh(settings, args):
    """Bring already-ingested wallets up to date (each resumes from its own checkpoint), then prices.
    Meant to run on a schedule (see .github/workflows/refresh.yml)."""
    from tracex import service
    from tracex.engine import queries
    with connect(settings.database_url) as conn:
        migrate(conn)
        wallets = [normalize_address(a) for a in args.wallets] if args.wallets else \
            queries.stale_wallets(conn, args.older_than_hours, args.limit)
        print(f"Refreshing {len(wallets)} wallet(s)")
        client, ok, failed, new_rows = service.explorer_client(settings), 0, 0, 0
        from tracex import ingest as _ingest
        ingest_wallet = _ingest.ingest_wallet            # looked up at call time (patchable in tests)
        for a in wallets:
            try:
                summary = ingest_wallet(conn, client, settings, a, max_rows=service.INGEST_ROWS)
                new_rows += sum(r.inserted for r in summary.endpoints.values())
                ok += 1
            except Exception as exc:          # one wallet failing must not stop the rest
                failed += 1
                logging.getLogger(__name__).warning("Refresh of %s failed: %s", a, exc)
        prices = service.refresh_prices(conn)
    print(f"Done: {ok} refreshed ({new_rows} new rows), {failed} failed, {prices} daily prices added.")
    return 1 if failed and not ok else 0


def cmd_report(settings, args):
    import json
    from tracex import service
    from tracex.report import build_report, to_markdown
    with connect(settings.database_url) as conn:
        migrate(conn)
        try:
            t = service.run_trace(conn, settings, args.addresses,
                                  _options(args, "backward" if args.backward else "forward"))
        except service.TraceXError as exc:
            print(f"Error: {exc}")
            return 2
    r = build_report(t, args.title)
    md = to_markdown(r)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(md)
    print(f"Report saved to {args.out}")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(r, f, indent=2)
        print(f"Report data saved to {args.json}")
    print("\nKey findings:")
    for k in r["key_findings"]:
        print(f"- {k}")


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
    for name, text in (("trace", "forward trace: where did the money from these wallets go"),
                       ("origins", "backward trace: where did the money in these wallets come from"),
                       ("report", "investigation report (Markdown, and JSON with --json)")):
        p = sub.add_parser(name, help=text)
        p.add_argument("addresses", nargs="+")
        p.add_argument("--hops", type=int, default=5); p.add_argument("--top", type=int, default=5)
        p.add_argument("--min-usd", type=float, default=100.0); p.add_argument("--asset")
        p.add_argument("--top-destinations", type=int, default=6); p.add_argument("--json")
        p.add_argument("--no-prices", action="store_true", help="skip fetching daily prices")
        p.add_argument("--value-date", metavar="YYYY-MM-DD",
                       help="show traced USD at this day's prices (default: when the funds first moved)")
        p.add_argument("--stop-at", nargs="*", metavar="0xADDR",
                       help="wallets already known to be part of the case: reached, not followed")
        if name == "report":
            p.add_argument("--out", default="report.md", help="Markdown file to write (default report.md)")
            p.add_argument("--title")
            p.add_argument("--backward", action="store_true", help="report where the funds came from")
    sub.add_parser("prices", help="fetch daily USD prices (DefiLlama) for the days in the data")
    p = sub.add_parser("refresh", help="bring ingested wallets up to date, then prices (for a daily schedule)")
    p.add_argument("wallets", nargs="*", help="only these wallets (default: every wallet due a refresh)")
    p.add_argument("--older-than-hours", type=int, default=20)
    p.add_argument("--limit", type=int, default=200)
    p = sub.add_parser("dbt", help="run dbt (default: build) with the connection from DATABASE_URL")
    p.add_argument("dbt_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its request lines would print the API key
    settings = get_settings()
    from tracex.engine.queries import ModelsMissing
    commands = {"migrate": cmd_migrate, "ingest": cmd_ingest, "status": cmd_status, "dbt": cmd_dbt,
                "history": cmd_history, "counterparties": cmd_counterparties, "trace": cmd_trace,
                "origins": cmd_origins, "prices": cmd_prices, "report": cmd_report, "refresh": cmd_refresh}
    try:
        return commands[args.command](settings, args)
    except ModelsMissing as exc:
        print(exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
