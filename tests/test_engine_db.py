"""End-to-end engine tests: ingest -> dbt build -> trace, on a real Postgres.

Needs TEST_DATABASE_URL (a throwaway database: the public schema is wiped).
"""

import os
from decimal import Decimal

import httpx
import psycopg
import pytest

from tests import scenario as s
from tracex.config import Settings
from tracex.db import migrate
from tracex.engine import graph, queries
from tracex.engine.trace import TraceConfig, make_ingester, trace_funds
from tracex.ingest import ingest_wallet
from tracex.sources.explorer import ExplorerClient, Provider

DB = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB, reason="TEST_DATABASE_URL not set")


def make_client(fake):
    return ExplorerClient([Provider("etherscan", "https://api.etherscan.io/v2/api", 0, api_key="x", chain_id=1)],
                          http=httpx.Client(transport=fake.transport()), page_size=5,
                          base_delay=0, sleep=lambda x: None)


@pytest.fixture(scope="module")
def env():
    """Fresh schema, the two theft wallets ingested, dbt models built and tested."""
    from tracex.dbt_runner import run_dbt

    os.environ["DATABASE_URL"] = DB
    with psycopg.connect(DB) as c:
        c.execute("DROP SCHEMA public CASCADE")
        c.execute("CREATE SCHEMA public")
        c.commit()
        migrate(c)
        fake = s.build()
        client = make_client(fake)
        settings = Settings(database_url=DB, etherscan_api_key="x", chain_id=1, confirmations=64)
        for wallet in (s.T1, s.T2):
            ingest_wallet(c, client, settings, wallet)
        assert run_dbt(["build"]) == 0, "dbt build failed: models or data tests"
        yield c, make_ingester(c, client, settings, max_rows=10)   # SVC (30 rows) is "too busy"


def test_staging_scales_amounts_and_drops_failed_and_spam(env):
    conn, _ = env
    hist = queries.wallet_history(conn, s.T1)
    by_to = {(h["to_address"], h["asset_symbol"]): h for h in hist if h["direction"] == "out"}
    assert by_to[(s.H1, "ETH")]["amount"] == Decimal(200)
    assert by_to[(s.H1, "ETH")]["usd_value_approx"] == Decimal("600000.00")
    assert all(h["asset_symbol"] != "visit-claim.com" for h in hist)          # spam hidden by default
    spam = queries.wallet_history(conn, s.T1, include_spam=True)
    assert any(h["asset_symbol"] == "visit-claim.com" for h in spam)
    assert all(h["evidence_url"].startswith("https://etherscan.io/tx/0x") for h in hist)


def test_counterparties_ranked_by_value_with_labels(env):
    conn, _ = env
    cps = queries.counterparties(conn, s.T1)
    assert cps[0]["counterparty"] == s.V1                           # 500 ETH in: the biggest counterparty
    labelled = {c["counterparty"]: c for c in cps}
    assert labelled[s.BINANCE14]["label"] == "Binance" and labelled[s.BINANCE14]["category"] == "exchange"
    assert [c["counterparty"] for c in queries.counterparties(conn, s.T1, direction="in")] == [s.V1]


@pytest.fixture(scope="module")
def trace(env):
    conn, ingest = env
    return trace_funds(conn, [s.T1, s.T2], TraceConfig(max_hops=3, top_n=5, min_usd=100), ingest=ingest)


def test_trace_follows_value_and_stops_at_services(trace):
    n = trace.nodes
    # labelled services are destinations, never expanded
    for svc in (s.BINANCE14, s.BINANCE8, s.COINBASE1, s.TORNADO100):
        assert n[svc].role == "destination" and n[svc].terminal_reason == "labelled_service"
        assert not n[svc].expanded
    assert n[s.H3].terminal_reason == "dormant"                      # funds sit
    assert s.DUST not in n                                            # $30 below the $100 threshold
    assert s.PRE not in n                                             # sent before the funds arrived
    assert s.V1 not in n and s.V2 not in n                            # we trace forward, not back
    assert n[s.DEP1].hop == 2 and n[s.COINBASE1].hop == 3
    assert trace.stats["wallets_ingested_on_demand"] == 7             # H1 H2 H3 H4 DEP1 SVC CF_DEP
    assert n[s.SVC].terminal_reason == "high_activity" and not n[s.SVC].expanded
    assert not any(e.from_address == s.SVC for e in trace.edges)     # other users' funds not traced


def test_destinations_ranked_with_paths(trace):
    top = trace.destinations[0]
    assert top.address == s.COINBASE1
    assert top.received["ETH"] == Decimal("238.9")
    assert trace.paths_to(s.COINBASE1)[0] == [s.T1, s.H1, s.DEP1, s.COINBASE1]
    assert {d.address for d in trace.destinations} == {s.COINBASE1, s.BINANCE14, s.TORNADO100, s.BINANCE8, s.CHAINFLIP,
                                                       s.H3, s.SVC}


def test_a_wallet_cannot_pass_on_more_than_it_received(trace):
    n = trace.nodes
    # H4 received 299k traced USDT, then 5M of unrelated USDT went through it to Binance 8.
    # Observed flow into Binance 8 is 5.298M, but only 299k of it is attributable.
    assert n[s.BINANCE8].received["USDT"] == Decimal("5298000")
    assert n[s.BINANCE8].traced_value_in == Decimal("299000")
    # no wallet passes on more traced value than it took in
    out = {}
    for e in trace.edges:
        out[e.from_address] = out.get(e.from_address, Decimal(0)) + e.traced_value
    for addr, sent in out.items():
        if n[addr].role != "source":
            assert sent <= n[addr].traced_value_in, addr
    # sources are unlimited: everything they send counts
    assert trace.stats["traced_out_of_sources"] == pytest.approx(450 * 3000 + 49 * 3000 + 299_000)   # dust is not followed
    # funds that never left are reported
    sitting = {u.address: u.traced_value_unspent for u in trace.unspent}
    assert sitting[s.H3] == Decimal(49 * 3000)
    assert sitting[s.H1] == Decimal(1 * 3000)
    assert s.H4 not in sitting                                        # its budget was fully spent


def test_inferences_are_separate_and_explained(trace):
    kinds = {(i.kind, i.subject) for i in trace.inferences}
    assert ("likely_exchange_deposit", s.DEP1) in kinds
    assert ("flows_converge", s.H1) in kinds
    assert ("flows_converge", s.DEP1) not in kinds                     # downstream of the meeting point
    assert ("likely_service", s.SVC) in kinds
    assert ("likely_bridge_deposit", s.CF_DEP) in kinds
    assert trace.nodes[s.CF_DEP].inferred_label == "likely Chainflip deposit address (cross-chain)"
    assert trace.nodes[s.CHAINFLIP].terminal_reason == "labelled_service"
    assert trace.nodes[s.DEP1].inferred_label == "likely Coinbase deposit address"
    assert trace.nodes[s.DEP1].label is None                          # an inference never becomes a label
    assert all(e.evidence == "observed" for e in trace.edges)
    assert all(i.evidence == "inferred" and i.basis for i in trace.inferences)


def test_timeline_is_chronological_with_evidence(trace):
    tl = trace.timeline
    assert [r["block_time"] for r in tl] == sorted(r["block_time"] for r in tl)
    assert all(r["tx_hash"].startswith("0x") and r["evidence"] == "observed" for r in tl)
    assert len(tl) == trace.stats["transfers"]


def test_trace_is_json_ready(trace):
    import json
    d = trace.to_dict()
    json.dumps(d)
    assert d["destinations"][0]["explanation"].startswith("Funds reached a known service")


def test_hop_limit_and_single_asset(env):
    conn, ingest = env
    t = trace_funds(conn, s.T1, TraceConfig(max_hops=1), ingest=ingest)
    assert t.nodes[s.H1].terminal_reason == "max_hops"
    usdt = trace_funds(conn, s.T2, TraceConfig(max_hops=3, asset="USDT"), ingest=ingest)
    assert {e.asset_symbol for e in usdt.edges} == {"USDT"}
    assert usdt.destinations[0].address == s.BINANCE8


def test_graph_analytics(env, trace):
    conn, _ = env
    g = graph.trace_to_graph(trace)
    assert graph.find_path(g, s.T1, s.COINBASE1) == [s.T1, s.H1, s.DEP1, s.COINBASE1]
    assert graph.find_path(g, s.COINBASE1, s.T1) is None              # money flow is directed
    assert s.H3 in graph.connected_wallets(g, s.T1)
    assert graph.hubs(g, 1)[0]["address"] == s.H2                    # 4 counterparties: the busiest hub
    ng = graph.neighbourhood_graph(conn, s.H1, depth=2)
    assert ng.has_edge(s.T1, s.H1) and ng.has_edge(s.DEP1, s.COINBASE1)


def test_bad_input_is_rejected(env):
    conn, ingest = env
    with pytest.raises(ValueError):
        trace_funds(conn, "0x123", ingest=ingest)
    with pytest.raises(ValueError):
        trace_funds(conn, s.T1, TraceConfig(max_hops=10), ingest=ingest)
