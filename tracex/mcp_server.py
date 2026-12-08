"""TraceX MCP server: blockchain forensics tools for AI agents such as Claude Desktop.

    uv run python -m tracex.mcp_server          (stdio transport, as Claude Desktop launches it)

Tools (8):
    get_wallet_profile               a wallet at a glance: holdings, counterparties, swaps, contract calls
    get_wallet_transaction_history   a wallet's transfers, newest first
    get_wallet_counterparties        who a wallet transacts with, by value
    get_transaction_timeline         a wallet's transfers, oldest first
    trace_fund_movements             where the money went (forward) or came from (backward)
    trace_multi_hop_transactions     how funds got from one wallet to another, step by step
    generate_investigation_report    a full evidence-backed report in Markdown
    analyze_wallet_graph             graph analytics: key intermediaries, hubs, shared routes

Resources: tracex://methodology, tracex://limits, tracex://wallet/{address}
Prompts:   investigate_theft, explain_wallet, source_of_funds

Every tool answers with observed facts (each with an Etherscan link) kept apart
from inferences (labelled "not proof"). Errors come back as clear messages the
agent can relay or act on, never as stack traces. Logs go to stderr: stdout is
the MCP channel.
"""

from __future__ import annotations

import functools
import logging
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from tracex import service
from tracex.config import get_settings
from tracex.db import connect
from tracex.engine import queries
from tracex.engine.queries import ModelsMissing
from tracex.report import build_report, to_markdown
from tracex.sources.explorer import AllProvidersFailed

log = logging.getLogger("tracex.mcp")
DOCS = Path(__file__).resolve().parents[1] / "docs"

INSTRUCTIONS = """TraceX traces funds across Ethereum wallets and returns evidence.

How to use it well:
- Start with trace_fund_movements on the wallet(s) the user names. direction="forward" answers
  "where did the money go?", direction="backward" answers "where did it come from?".
- Use trace_multi_hop_transactions to show HOW money got from one wallet to another, with
  transaction links for every step.
- Use get_wallet_profile first to understand one wallet (holdings, counterparties, swaps, contract
  calls), then get_wallet_transaction_history, get_wallet_counterparties and get_transaction_timeline
  for detail.
- Use analyze_wallet_graph to find the wallets funds had to pass through (key intermediaries) and
  wallets shared by several routes.
- Use generate_investigation_report when the user wants a write-up to keep or share.

How to report results:
- Keep OBSERVED facts (transfers, swaps, Safe owners: each has a transaction link) apart from
  INFERENCES (likely deposit addresses, shared operators: leads, not proof). Say which is which.
- 'traced' is the amount of the traced coins that arrived; 'observed' is every transfer on the
  path, as evidence. Quote 'traced' for "where did the money go".
- Tracing stops at exchanges, bridges and mixers. Say that the service's records, not the
  blockchain, could identify the account holder.
- TraceX traces addresses, not people. Never name or guess an individual behind a wallet.
- The first trace of new wallets fetches their history and can take a minute or two.
"""

mcp = MCPServer("TraceX", instructions=INSTRUCTIONS)


@contextmanager
def _db():
    settings = get_settings()
    with connect(settings.database_url) as conn:
        yield conn, settings


def _tool_errors(fn):
    """Turn failures into messages an agent can understand and act on."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except service.TraceXError as exc:
            raise ToolError(str(exc)) from exc
        except ModelsMissing as exc:
            raise ToolError(f"The TraceX database is not ready: {exc}") from exc
        except AllProvidersFailed as exc:
            raise ToolError("The blockchain data providers (Etherscan, Blockscout) did not answer. "
                            "Try again in a minute.") from exc
        except ToolError:
            raise
        except Exception as exc:
            log.exception("Tool %s failed", fn.__name__)
            raise ToolError(f"TraceX hit an unexpected error ({type(exc).__name__}). "
                            "Check the server log for details.") from exc
    return wrapper


def _date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise service.TraceXError(f"value_date must look like 2024-06-17, not '{value}'.")


def _compact_transfer(r: dict) -> dict:
    return {"time": r["block_time"], "direction": r["direction"], "from": r["from_address"],
            "from_label": r.get("from_label"), "to": r["to_address"], "to_label": r.get("to_label"),
            "amount": r["amount"], "asset": r["asset_symbol"], "usd": r["usd_value_approx"],
            "evidence": r["evidence_url"]}


# ----------------------------------------------------------------------------- tools

@mcp.tool()
@_tool_errors
def get_wallet_transaction_history(address: str, limit: int = 25, asset: str | None = None) -> dict:
    """A wallet's transfers in and out (ETH, internal ETH and tokens), newest first, with Etherscan links.

    Args:
        address: Ethereum address (0x...).
        limit: how many transfers to return (1-200).
        asset: only this asset, by symbol (e.g. USDT) or token address.
    """
    with _db() as (conn, settings):
        h = service.wallet_history(conn, settings, address, min(limit, 200), asset)
    return service.jsonable({"address": h["address"], "label": h["label"], "summary": h["summary"],
                             "transfers": [_compact_transfer(r) for r in h["transfers"]], "note": h["note"]})


@mcp.tool()
@_tool_errors
def get_wallet_counterparties(address: str, direction: str = "both", limit: int = 15) -> dict:
    """Who a wallet sends to and receives from, ranked by value, with labels for known services.

    Args:
        address: Ethereum address (0x...).
        direction: "in" (who sent to it), "out" (who it sent to) or "both".
        limit: how many counterparties (1-50).
    """
    with _db() as (conn, settings):
        return service.jsonable(service.wallet_counterparties(conn, settings, address, direction, min(limit, 50)))


@mcp.tool()
@_tool_errors
def get_transaction_timeline(address: str, limit: int = 100) -> dict:
    """A wallet's transfers oldest first: the order of events, for building a timeline.

    Args:
        address: Ethereum address (0x...).
        limit: how many of the most recent transfers to include (1-500).
    """
    with _db() as (conn, settings):
        t = service.wallet_timeline(conn, settings, address, min(limit, 500))
    return service.jsonable({"address": t["address"], "events": [_compact_transfer(r) for r in t["events"]],
                             "note": t["note"]})


@mcp.tool()
@_tool_errors
def trace_fund_movements(addresses: list[str], direction: str = "forward", hops: int = 5, top: int = 5,
                         min_usd: float = 100.0, asset: str | None = None, stop_at: list[str] | None = None,
                         value_date: str | None = None) -> dict:
    """Multi-hop fund trace. Forward: where did the money from these wallets go? Backward: where did it come from?

    Follows the coins asset by asset (first in, first out, converted only at swaps), stops at exchanges,
    bridges and mixers, and returns the end points with their paths, swaps, on-chain relations and
    clearly labelled inferences (for example likely exchange deposit addresses).

    Args:
        addresses: one or more starting wallets (0x...).
        direction: "forward" or "backward".
        hops: how far to follow (1-6). 5 is a good default; 6 for long laundering chains.
        top: counterparties followed per wallet (1-20).
        min_usd: ignore flows smaller than this.
        asset: follow one asset only (symbol or token address).
        stop_at: wallets already known to be part of the case (reached, not followed further).
        value_date: show USD at this day's prices, e.g. "2024-06-17" (default: when the funds first moved).
    """
    options = service.TraceOptions(direction=direction, hops=hops, top=top, min_usd=min_usd, asset=asset,
                                   stop_at=tuple(stop_at or ()), value_date=_date(value_date))
    with _db() as (conn, settings):
        t = service.run_trace(conn, settings, addresses, options)
    return service.jsonable(service.summarize(t))


@mcp.tool()
@_tool_errors
def trace_multi_hop_transactions(from_address: str, to_address: str, max_hops: int = 5) -> dict:
    """How funds got from one wallet to another: every path found, step by step, with transaction links.

    Runs a forward trace from from_address and returns the paths that reach to_address. If to_address is
    not reached, says so and lists where the funds did go instead.

    Args:
        from_address: where the funds start (0x...).
        to_address: the wallet to connect to (0x...).
        max_hops: how far to search (1-6).
    """
    target = service.addresses_from([to_address])[0]
    with _db() as (conn, settings):
        t = service.run_trace(conn, settings, [from_address], service.TraceOptions(hops=max_hops))
    paths = service.find_paths(t, target, k=5)
    out = {"from": t.sources[0], "to": target, "reached": bool(paths), "paths": paths}
    if target in t.nodes:
        n = t.nodes[target]
        out["traced_arrived"] = {k: float(v) for k, v in n.traced_received.items() if v}
        out["label"] = n.label or n.inferred_label
    if not paths:
        out["note"] = (f"{target} was not reached within {max_hops} hops of {t.sources[0]}. "
                       "The funds went to the destinations listed instead; try more hops or a backward trace "
                       "from the target.")
        out["destinations_instead"] = service.summarize(t, top=5)["destinations"]
    return service.jsonable(out)


@mcp.tool()
@_tool_errors
def generate_investigation_report(addresses: list[str], direction: str = "forward", hops: int = 5,
                                  stop_at: list[str] | None = None, value_date: str | None = None,
                                  title: str | None = None) -> str:
    """A complete investigation report in Markdown: key findings, where the funds went, paths with
    evidence, swaps, on-chain relations, inferences (labelled not proof), timeline, and limits.

    Args:
        addresses: starting wallets (0x...).
        direction: "forward" (where the money went) or "backward" (where it came from).
        hops: how far to follow (1-6).
        stop_at: wallets already known to be part of the case.
        value_date: USD at this day's prices, e.g. "2024-06-17".
        title: report title.
    """
    options = service.TraceOptions(direction=direction, hops=hops, stop_at=tuple(stop_at or ()),
                                   value_date=_date(value_date))
    with _db() as (conn, settings):
        t = service.run_trace(conn, settings, addresses, options)
    return to_markdown(build_report(t, title))


@mcp.tool()
@_tool_errors
def get_wallet_profile(address: str) -> dict:
    """A wallet at a glance: label, Safe owners, first funder, current holdings (worked out from its full
    history, ETH checked against the live balance), top counterparties grouped by entity, recent swaps and
    contract calls (including calls that moved no value).

    Args:
        address: Ethereum address (0x...).
    """
    with _db() as (conn, settings):
        p = service.wallet_profile(conn, settings, address)
    return service.jsonable({
        "address": p["address"], "label": p["label"], "history_complete": p["history_complete"],
        "safe": p["safe"], "first_funder": p["first_funder"], "summary": p["summary"],
        "holdings": p["holdings"], "eth_balance_check": p["eth_balance_check"],
        "top_entities": p["entities"][:10],
        "recent_swaps": p["swaps"][:10],
        "recent_contract_calls": [{k: c[k] for k in ("block_time", "function_name", "method_id", "contract",
                                                     "contract_label", "value_eth", "is_failed", "evidence_url")}
                                  for c in p["contract_calls"][:15]],
        "note": p["holdings_note"],
    })


@mcp.tool()
@_tool_errors
def analyze_wallet_graph(addresses: list[str], mode: str = "trace", hops: int = 5) -> dict:
    """Graph analytics with wallets as nodes and transfers as links.

    mode="trace": run a forward trace from the wallets and analyse it: key intermediaries (wallets on
    the most fund paths), wallets shared by several routes, routes to each end point, hubs and the
    address pairs that transact most often.
    mode="neighbourhood": analyse the wallets around the first address (two steps out, data already
    ingested): connected wallets, key intermediaries, hubs, frequent pairs.

    Args:
        addresses: one or more wallets (0x...). Neighbourhood mode uses the first.
        mode: "trace" or "neighbourhood".
        hops: trace depth for mode="trace" (1-6).
    """
    if mode not in ("trace", "neighbourhood"):
        raise service.TraceXError("mode must be 'trace' or 'neighbourhood'.")
    with _db() as (conn, settings):
        if mode == "trace":
            t = service.run_trace(conn, settings, addresses, service.TraceOptions(hops=hops))
            return service.jsonable(service.trace_graph_analytics(t))
        a = service.addresses_from(addresses)[0]
        service.ensure_ingested(conn, settings, a)
        _, analytics = service.wallet_graph_analytics(conn, a)
        return service.jsonable({"address": a, **analytics})


# ----------------------------------------------------------------------------- resources

@mcp.resource("tracex://methodology", name="methodology", mime_type="text/markdown",
              description="How TraceX follows funds: rules, stop reasons, swaps, prices, inferences.")
def methodology() -> str:
    return (DOCS / "investigation-engine.md").read_text(encoding="utf-8")


@mcp.resource("tracex://limits", name="limits", mime_type="text/markdown",
              description="What TraceX does not do yet, and what could be built next.")
def limits() -> str:
    return (DOCS / "known-limits.md").read_text(encoding="utf-8")


@mcp.resource("tracex://wallet/{address}", name="wallet", mime_type="application/json",
              description="What TraceX already knows about a wallet: label, ingestion status and activity summary.")
def wallet(address: str) -> str:
    import json
    try:
        a = service.addresses_from([address])[0]
    except service.TraceXError as exc:
        return json.dumps({"error": str(exc)})
    with _db() as (conn, _):
        state = queries.ingestion_state(conn, a)
        data = {"address": a, "label": queries.wallet_label(conn, a),
                "ingested": bool(state and state["complete"]),
                "summary": queries.wallet_summary(conn, a) if state else None}
    return json.dumps(service.jsonable(data), indent=2)


# ----------------------------------------------------------------------------- prompts

@mcp.prompt()
def investigate_theft(addresses: str, context: str = "") -> str:
    """Investigate stolen funds: trace where they went and write up the findings."""
    return f"""Investigate the funds that left these wallets: {addresses}
{('Context from the user: ' + context) if context else ''}

1. Run trace_fund_movements (direction "forward", hops 5) on the wallets.
2. For the largest destinations, use trace_multi_hop_transactions to show the path with evidence.
3. Summarise: where the funds ended up (traced amounts and share of the total), which services
   (exchanges, bridges) were reached and could identify account holders, any swaps, and any
   on-chain relations such as shared Safe ownership.
4. Keep observed facts (with transaction links) separate from inferences (leads, not proof).
5. Offer to generate_investigation_report for a write-up to keep.
Trace addresses, not people: do not name or guess individuals."""


@mcp.prompt()
def explain_wallet(address: str) -> str:
    """Explain what a wallet does: activity, counterparties and notable transfers."""
    return f"""Explain what wallet {address} does.

1. Read get_wallet_transaction_history and get_wallet_counterparties.
2. Describe its activity in plain words: when it was active, how much moved, in which assets,
   and who it mostly deals with (name known services by their label).
3. Point out anything notable (large transfers, exchange deposits or withdrawals, swaps), each
   with its transaction link.
Describe the wallet, not a person behind it."""


@mcp.prompt()
def source_of_funds(address: str, known_case_wallets: str = "") -> str:
    """Trace where a wallet's money came from (for example an exchange deposit address)."""
    stop = f', stop_at [{known_case_wallets}]' if known_case_wallets else ""
    return f"""Find where the money in wallet {address} came from.

1. Run trace_fund_movements with direction "backward", hops 5{stop}.
2. Report the origins: their traced amounts, and whether they are known services (an exchange
   origin means the funds were withdrawn there) or wallets where the funds first appear.
3. Show the path from each main origin with its evidence, and keep inferences separate."""


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)   # its request lines would show the API key
    mcp.run("stdio")


if __name__ == "__main__":
    main()
