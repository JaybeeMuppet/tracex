"""One place for what the CLI, the REST API and the MCP server all do.

Each entry point opens a connection and calls these functions, so a trace run
from Claude Desktop, the dashboard or the terminal gives the same result.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import psycopg

from tracex.config import Settings, normalize_address
from tracex.engine import queries
from tracex.engine.trace import TraceConfig, TraceResult, make_ingester, trace_funds, trace_sources

log = logging.getLogger(__name__)

MAX_ADDRESSES = 10
INGEST_ROWS = 5_000


class TraceXError(Exception):
    """A problem the caller can fix (bad address, bad option). The message is safe to show."""


@dataclass
class TraceOptions:
    direction: str = "forward"            # forward: where the money went; backward: where it came from
    hops: int = 5
    top: int = 5
    min_usd: float = 100.0
    asset: str | None = None
    stop_at: tuple = ()
    value_date: date | None = None
    refresh_prices: bool = True


def addresses_from(values) -> list[str]:
    """Validate and normalise one or more addresses, with a message a person can act on."""
    if isinstance(values, str):
        values = [v for v in values.replace(",", " ").split() if v]
    values = list(values or [])
    if not values:
        raise TraceXError("Give at least one Ethereum address (0x followed by 40 hex characters).")
    if len(values) > MAX_ADDRESSES:
        raise TraceXError(f"At most {MAX_ADDRESSES} addresses per request.")
    out = []
    for v in values:
        try:
            out.append(normalize_address(v))
        except ValueError:
            raise TraceXError(f"'{v}' is not an Ethereum address (expected 0x followed by 40 hex characters).")
    return list(dict.fromkeys(out))


def explorer_client(settings: Settings):
    from tracex.ingest import make_call_logger
    from tracex.sources.explorer import ExplorerClient, default_providers
    return ExplorerClient(default_providers(settings.etherscan_api_key, settings.chain_id),
                          call_logger=make_call_logger(settings.database_url))


def refresh_prices(conn: psycopg.Connection) -> int:
    """Fetch missing daily prices. Never fatal: without them, reference prices are used."""
    from tracex.sources.prices import update_prices
    try:
        return update_prices(conn)
    except Exception as exc:
        log.warning("Daily prices not updated (%s). Using reference prices.", exc)
        conn.rollback()
        return 0


def ensure_ingested(conn: psycopg.Connection, settings: Settings, address: str, ingest: bool = True) -> None:
    """Make sure a wallet's history is in the database, fetching it if allowed."""
    if queries.is_ingested(conn, address):
        return
    if not ingest:
        raise TraceXError(f"{address} has not been ingested yet. Run: python -m tracex ingest {address}")
    from tracex.ingest import ingest_wallet
    ingest_wallet(conn, explorer_client(settings), settings, address, max_rows=INGEST_ROWS)


def run_trace(conn: psycopg.Connection, settings: Settings, addresses, options: TraceOptions | None = None,
              ingest: bool = True) -> TraceResult:
    """Forward or backward multi-hop trace, ingesting wallets on demand."""
    from tracex.sources.safe import make_owner_lookup
    options = options or TraceOptions()
    starts = addresses_from(addresses)
    if options.direction not in ("forward", "backward"):
        raise TraceXError("direction must be 'forward' (where the money went) or 'backward' (where it came from).")
    try:
        stop_at = tuple(addresses_from(options.stop_at)) if options.stop_at else ()
        config = TraceConfig(max_hops=options.hops, top_n=options.top, min_usd=options.min_usd,
                             asset=options.asset, stop_at=stop_at, value_date=options.value_date)
    except ValueError as exc:
        raise TraceXError(str(exc))
    client = explorer_client(settings)
    if options.refresh_prices:
        refresh_prices(conn)
    run = trace_funds if options.direction == "forward" else trace_sources
    ingester = make_ingester(conn, client, settings, max_rows=INGEST_ROWS) if ingest else None
    owners = make_owner_lookup(conn, client) if settings.etherscan_api_key else None
    try:
        t = run(conn, starts, config, ingest=ingester, owners_lookup=owners)
        # Wallets ingested during the trace may cover new days: price them and re-run once.
        if options.refresh_prices and t.stats["reference_priced_transfers"] and refresh_prices(conn):
            t = run(conn, starts, config, ingest=None, owners_lookup=owners)
    except ValueError as exc:
        raise TraceXError(str(exc))
    return t


def wallet_history(conn, settings, address: str, limit: int = 50, asset: str | None = None,
                   ingest: bool = True) -> dict:
    address = addresses_from([address])[0]
    ensure_ingested(conn, settings, address, ingest)
    limit = max(1, min(int(limit), 500))
    rows = queries.wallet_history(conn, address, asset=asset, limit=limit)
    return {"address": address, "label": queries.wallet_label(conn, address),
            "summary": queries.wallet_summary(conn, address), "transfers": rows,
            "note": "Newest first. Spam tokens are excluded. Each transfer links to Etherscan."}


def wallet_counterparties(conn, settings, address: str, direction: str = "both", limit: int = 20,
                          ingest: bool = True) -> dict:
    address = addresses_from([address])[0]
    if direction not in ("in", "out", "both"):
        raise TraceXError("direction must be 'in', 'out' or 'both'.")
    ensure_ingested(conn, settings, address, ingest)
    limit = max(1, min(int(limit), 100))
    return {"address": address, "direction": direction,
            "counterparties": queries.counterparties(conn, address, direction=direction, limit=limit)}


def wallet_timeline(conn, settings, address: str, limit: int = 200, ingest: bool = True) -> dict:
    """A wallet's transfers oldest first: the order an investigator reads events in."""
    address = addresses_from([address])[0]
    ensure_ingested(conn, settings, address, ingest)
    limit = max(1, min(int(limit), 1000))
    rows = list(reversed(queries.wallet_history(conn, address, limit=limit)))
    return {"address": address, "events": rows,
            "note": f"Oldest first, the most recent {limit} transfers at most."}


def find_paths(t: TraceResult, target: str, k: int = 3) -> list[dict]:
    """Paths in a trace that reach a wallet, with the evidence for each step."""
    by_pair = {}
    for e in t.edges:
        by_pair.setdefault((e.from_address, e.to_address), []).append(e)
    out = []
    for path in t.paths_to(target)[:k]:
        steps = []
        for a, b in zip(path, path[1:]):
            for e in by_pair.get((a, b), []):
                steps.append({"from": a, "to": b, "asset": e.asset_symbol, "traced_amount": e.traced_amount,
                              "observed_amount": e.amount, "transfers": e.transfer_count,
                              "evidence": [tr.evidence_url for tr in e.transfers[:5]]})
        out.append({"wallets": path, "steps": steps})
    return out


def loops(t: TraceResult) -> list[dict]:
    """Pairs of wallets that sent traced funds to each other: money that went out and came back."""
    pairs = {(e.from_address, e.to_address) for e in t.edges}
    out = []
    for a, b in sorted(pairs):
        if (b, a) in pairs and a < b:
            out.append({"wallets": [a, b], "statement": (
                f"Funds went from {a} to {b} and back again. Observed totals count those transfers each "
                "time they arrived, so a wallet in a loop can show more observed than traced. The traced "
                "amount counts the coins once.")})
    return out


def value_notes(t: TraceResult) -> list[str]:
    """Plain explanations for totals that look inconsistent but are not."""
    notes = []
    total = Decimal(str(t.stats["traced_out_of_sources"]))
    if total and any(n.traced_value_in > total for n in t.destinations) or \
            (total and sum(n.traced_value_in for n in t.destinations) > total * Decimal("1.01")):
        notes.append("Some end points show more USD than left the starting wallets. That is not double counting: "
                     "traced tokens were swapped later at higher prices, and the trace converts at the rate "
                     "actually received. Token amounts are exact; USD is for comparison.")
    if loops(t):
        notes.append("Some funds went out and came back between the same wallets (see 'loops'). Observed totals "
                     "include each arrival; traced amounts count the coins once.")
    return notes


def summarize(t: TraceResult, top: int = 10) -> dict:
    """A compact, evidence-linked summary of a trace: what an AI agent or a person needs first."""
    def money(d):
        return {k: float(v) for k, v in d.items() if v}

    def name(n):
        return n.label or n.inferred_label

    forward = t.direction == "forward"
    return {
        "direction": t.direction,
        "question": "Where did the money go?" if forward else "Where did the money come from?",
        "starting_wallets": t.sources,
        "value_date": t.value_date,
        "totals": {"usd_traced": float(t.stats["traced_out_of_sources"]), "wallets": t.stats["wallets"],
                   "transfers": t.stats["transfers"], "swaps": t.stats["swaps"]},
        ("destinations" if forward else "origins"): [{
            "address": n.address, "name": name(n), "category": n.category, "hop": n.hop,
            "traced": money(n.traced_received), "traced_usd": float(n.traced_value_in),
            "observed": money(n.received), "observed_usd": float(n.received_usd_approx),
            "why_it_stops": t.explain(n.terminal_reason),
            "path": t.paths_to(n.address)[:1][0] if t.paths_to(n.address) else [],
        } for n in t.destinations[:top]],
        "funds_still_sitting": [{"address": n.address, "hop": n.hop, "traced": money(n.traced_unspent),
                                 "traced_usd": float(n.traced_value_unspent or 0)} for n in t.unspent[:top]],
        "swaps": [{"wallet": s.wallet, "date": s.block_time.date().isoformat(),
                   "sold": [f"{float(x['amount']):,.4f} {x['asset_symbol']}" for x in s.sold],
                   "bought": [f"{float(x['amount']):,.4f} {x['asset_symbol']}" for x in s.bought],
                   "evidence": s.evidence_url} for s in t.swaps[:top]],
        "relations_observed": [r.statement for r in t.relations if r.notable],
        "inferences_not_proof": [{"confidence": i.confidence, "statement": i.statement,
                                  "basis": [f"https://etherscan.io/tx/{h}" if h.startswith("0x") else h
                                            for h in i.basis[:3]]} for i in t.inferences],
        "unpriced_tokens_not_followed": [{"symbol": u["asset_symbol"], "address": u["asset_address"],
                                          "amount": float(u["amount"])} for u in t.unpriced[:top]],
        "loops": loops(t),
        "reading_the_numbers": value_notes(t),
        "notes": t.notes,
        "method": ("Coins are followed asset by asset, first in, first out, and converted only at swaps "
                   "(at the swap's own rate). Tracing stops at known services. 'traced' is the stolen "
                   "coins that arrived; 'observed' is every transfer on the traced paths, as evidence."),
    }


def jsonable(value):
    """Decimals, dates and sets to JSON-friendly values."""
    from datetime import datetime
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (set, frozenset, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [jsonable(v) for v in value]
    return value


# ----------------------------------------------------------------------------- graph analytics

def trace_graph_analytics(t: TraceResult, k: int = 10) -> dict:
    """Graph analytics on a trace: who the funds had to pass through, and how each end point
    was reached."""
    from tracex.engine.graph import analyze, trace_to_graph
    g = trace_to_graph(t)
    out = analyze(g, t.sources, k)
    on_paths: dict[str, set] = {}
    routes = []
    for n in t.destinations:
        paths = t.paths_to(n.address)
        for p in paths:
            for w in p[1:-1]:
                on_paths.setdefault(w, set()).add(n.address)
        routes.append({"destination": n.address, "name": n.label or n.inferred_label, "paths": len(paths),
                       "shortest_hops": (len(paths[0]) - 1) if paths else None})
    out["routes"] = routes
    # Wallets on the way to two or more end points: where separate flows share a route.
    out["shared_route_wallets"] = sorted(
        ({"address": w, "label": (t.nodes[w].label or t.nodes[w].inferred_label) if w in t.nodes else None,
          "end_points": len(d)} for w, d in on_paths.items() if len(d) >= 2),
        key=lambda r: r["end_points"], reverse=True)[:k]
    return out


def wallet_graph_analytics(conn, address: str, depth: int = 2, k: int = 10) -> tuple:
    """Graph analytics on a wallet's neighbourhood (data already ingested). Returns (graph, analytics)."""
    from tracex.engine.graph import analyze, neighbourhood_graph
    address = addresses_from([address])[0]
    g = neighbourhood_graph(conn, address, depth=depth)
    return g, analyze(g, [address], k)


# ----------------------------------------------------------------------------- wallet profile

def _swaps_from(rows: list[dict]) -> list[dict]:
    by_tx: dict[str, list] = {}
    for r in rows:
        by_tx.setdefault(r["tx_hash"], []).append(r)
    out = []
    for tx, legs in by_tx.items():
        sold = [r for r in legs if r["direction"] == "out"]
        bought = [r for r in legs if r["direction"] == "in"]
        if sold and bought and {r["asset_address"] for r in sold} != {r["asset_address"] for r in bought}:
            out.append({"tx_hash": tx, "block_time": legs[0]["block_time"],
                        "sold": [f"{float(r['amount']):,.4f} {r['asset_symbol']}" for r in sold],
                        "bought": [f"{float(r['amount']):,.4f} {r['asset_symbol']}" for r in bought],
                        "evidence_url": legs[0]["evidence_url"]})
    return sorted(out, key=lambda s: s["block_time"], reverse=True)


def wallet_profile(conn, settings, address: str, ingest: bool = True, verify: bool = True) -> dict:
    """Everything about one wallet, Arkham-style: label, holdings worked out from its full history
    (ETH checked against the chain), balance over time, counterparties by entity, transfers,
    swaps and contract calls."""
    from collections import defaultdict
    from datetime import datetime, timedelta, timezone
    address = addresses_from([address])[0]
    ensure_ingested(conn, settings, address, ingest)
    state = queries.ingestion_state(conn, address)
    rows = queries.wallet_transfers(conn, address)
    gas = queries.gas_by_day(conn, address)

    # Holdings: what came in minus what went out, per asset; ETH also minus gas paid.
    bal: dict[str, Decimal] = defaultdict(Decimal)
    symbol: dict[str, str] = {}
    daily: dict[str, dict] = defaultdict(lambda: defaultdict(Decimal))
    for r in rows:
        sign = 1 if r["direction"] == "in" else -1
        bal[r["asset_address"]] += sign * r["amount"]
        symbol[r["asset_address"]] = r["asset_symbol"]
        daily[r["asset_address"]][r["block_time"].astimezone(timezone.utc).date()] += sign * r["amount"]
    # WETH's wrap and unwrap emit no Transfer event: ETH sent to the WETH contract is WETH received,
    # ETH received back from it is WETH given up.
    weth = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
    for r in rows:
        if r["asset_address"] == "eth" and weth in (r["to_address"], r["from_address"]):
            sign = 1 if r["to_address"] == weth else -1
            day = r["block_time"].astimezone(timezone.utc).date()
            bal[weth] += sign * r["amount"]
            daily[weth][day] += sign * r["amount"]
            symbol.setdefault(weth, "WETH")
    for d, g in gas.items():
        bal["eth"] -= g
        daily["eth"][d] -= g
        symbol.setdefault("eth", "ETH")

    assets = list(bal)
    series = queries.daily_prices(conn, assets)
    ref = queries.reference_prices(conn)

    def latest_price(a):
        return series[a][-1][1] if a in series else ref.get(a)
    holdings = []
    for a, amount in bal.items():
        if abs(amount) < Decimal("0.000001"):
            continue
        price = latest_price(a)
        holdings.append({"asset_symbol": symbol[a], "asset_address": a, "amount": amount,
                         "usd_price": price, "usd_value": (amount * Decimal(str(price))) if price is not None else None})
    holdings.sort(key=lambda h: h["usd_value"] if h["usd_value"] is not None else Decimal(-1), reverse=True)

    # Balance history in USD: each day's running balance per asset at that day's price.
    history = []
    days = sorted({d for per in daily.values() for d in per})
    if days:
        start, end = days[0], datetime.now(timezone.utc).date()
        running: dict[str, Decimal] = defaultdict(Decimal)
        price_idx = {a: 0 for a in series}
        last_price = {a: (Decimal(str(ref[a])) if a in ref else None) for a in assets}
        day, step = start, max(1, (end - start).days // 600 + 1)      # at most ~600 points
        while day <= end:
            for a in assets:
                running[a] += daily[a].get(day, Decimal(0))
                s = series.get(a)
                while s and price_idx[a] < len(s) and s[price_idx[a]][0] <= day:
                    last_price[a] = Decimal(str(s[price_idx[a]][1]))
                    price_idx[a] += 1
            if (day - start).days % step == 0 or day == end or day in daily.get("eth", {}):
                usd = sum((running[a] * last_price[a]) for a in assets
                          if last_price.get(a) is not None and running[a] > 0)
                history.append({"day": day, "usd": round(usd, 2)})
            day += timedelta(days=1)

    # Is our ETH balance right? Compare with the chain.
    verification = None
    if verify and settings.etherscan_api_key:
        try:
            onchain = Decimal(explorer_client(settings).eth_balance(address)) / Decimal(10 ** 18)
            computed = bal.get("eth", Decimal(0))
            verification = {"eth_onchain": onchain, "eth_from_history": computed,
                            "matches": abs(onchain - computed) <= Decimal("0.0001")}
        except Exception as exc:
            log.info("ETH balance check failed for %s: %s", address, exc)

    cps = queries.counterparties(conn, address, direction="both", limit=100)
    entities: dict[str, dict] = {}
    for c in cps:
        key = c["label"] or c["counterparty"]
        e = entities.setdefault(key, {"entity": c["label"] or c["counterparty"], "category": c["category"],
                                      "is_labelled": bool(c["label"]), "wallets": 0, "transfers": 0,
                                      "usd_in": Decimal(0), "usd_out": Decimal(0)})
        e["wallets"] += 1
        e["transfers"] += c["transfers"]
        e["usd_in"] += c["usd_in_approx"]
        e["usd_out"] += c["usd_out_approx"]
    for e in entities.values():
        e["usd_net"] = e["usd_in"] - e["usd_out"]
    first = queries.first_native_inflows(conn, [address]).get(address)
    safe = None
    row = conn.execute("SELECT is_safe, owners, threshold FROM contract_owners WHERE address = %s",
                       (address,)).fetchone()
    if row and row[0]:
        safe = {"owners": row[1], "threshold": row[2]}
    elif settings.etherscan_api_key:
        from tracex.sources.safe import make_owner_lookup
        try:
            safe = make_owner_lookup(conn, explorer_client(settings))(address)
        except Exception:
            safe = None
    return {
        "address": address,
        "label": queries.wallet_label(conn, address),
        "summary": queries.wallet_summary(conn, address),
        "history_complete": bool(state and state["complete"]),
        "safe": safe,
        "first_funder": first,
        "holdings": holdings,
        "holdings_note": ("Worked out from the wallet's full transfer history (ETH also minus gas). "
                          "Rebasing tokens such as stETH can drift from the live balance."),
        "eth_balance_check": verification,
        "balance_history": history,
        "counterparties": cps,
        "entities": sorted(entities.values(), key=lambda e: e["usd_in"] + e["usd_out"], reverse=True),
        "transfers": sorted(rows, key=lambda r: r["block_time"], reverse=True),
        "swaps": _swaps_from(rows),
        "contract_calls": queries.contract_calls(conn, address),
    }
