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
from tracex.engine.trace import TraceConfig, make_ingester, trace_funds, trace_sources
from tracex.sources.safe import make_owner_lookup
from tracex.ingest import ingest_wallet
from tracex.sources.explorer import ExplorerClient, Provider

DB = os.getenv("TEST_DATABASE_URL")
CLIENT = {}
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
        CLIENT["client"] = client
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
    return trace_funds(conn, [s.T1, s.T2], TraceConfig(max_hops=4, top_n=5, min_usd=100), ingest=ingest,
                       owners_lookup=make_owner_lookup(conn, CLIENT["client"]))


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
    assert trace.stats["wallets_ingested_on_demand"] == 10            # H1-H4 DEP1 SVC CF_DEP L1 L2 S1
    assert n[s.SVC].terminal_reason == "high_activity" and not n[s.SVC].expanded
    assert not any(e.from_address == s.SVC for e in trace.edges)     # other users' funds not traced


def test_destinations_ranked_with_paths(trace):
    top = trace.destinations[0]
    assert top.address == s.COINBASE1
    assert top.received["ETH"] == Decimal("238.9")
    assert trace.paths_to(s.COINBASE1)[0] == [s.T1, s.H1, s.DEP1, s.COINBASE1]
    assert {d.address for d in trace.destinations} == {s.COINBASE1, s.BINANCE14, s.TORNADO100, s.BINANCE8, s.CHAINFLIP,
                                                       s.H3, s.SVC, s.KRAKEN}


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
    assert trace.stats["traced_out_of_sources"] == pytest.approx(500 * 3000 + 49 * 3000 + 299_000)   # dust is not followed
    # funds that never left are reported
    sitting = {u.address: u.traced_value_unspent for u in trace.unspent}
    assert sitting[s.H3] == Decimal(49 * 3000)
    assert sitting[s.H1] == Decimal(1 * 3000)
    assert s.H4 not in sitting                                        # its budget was fully spent


def test_funds_sent_back_are_followed(trace):
    # T1 -> L1 -> L2 -> back to L1 -> Binance 14: the returned 30 ETH is followed again
    back = [e for e in trace.edges if e.from_address == s.L2 and e.to_address == s.L1]
    assert back and back[0].traced_value == Decimal(90_000)
    onward = [e for e in trace.edges if e.from_address == s.L1 and e.to_address == s.BINANCE14]
    assert onward and onward[0].traced_value == Decimal(90_000) and onward[0].hop == 2   # L1 is 1 hop from T1
    assert trace.nodes[s.L1].traced_value_in == Decimal(180_000)     # 90k from T1, 90k back from L2
    assert trace.nodes[s.L1].traced_value_unspent == 0


def test_a_loop_does_not_use_up_the_hop_limit(env):
    # With max_hops=3 the returned funds reach L1 in the 4th round, but L1 is only
    # 1 hop from T1, so they are still followed to Binance 14.
    conn, ingest = env
    t = trace_funds(conn, [s.T1], TraceConfig(max_hops=3), ingest=ingest)
    onward = [e for e in t.edges if e.from_address == s.L1 and e.to_address == s.BINANCE14]
    assert onward and onward[0].traced_value == Decimal(90_000)
    assert t.nodes[s.L1].traced_value_unfollowed == 0


def test_swaps_are_followed_not_treated_as_exits(trace):
    assert s.UNISWAP_ROUTER not in trace.nodes and s.UNISWAP_POOL not in trace.nodes
    assert trace.nodes[s.KRAKEN].traced_value_in == Decimal(60_000)  # the USDT bought with the stolen ETH
    swap = next(sw for sw in trace.swaps if sw.wallet == s.S1)
    assert swap.sold[0]["asset_symbol"] == "ETH" and swap.bought[0]["asset_symbol"] == "USDT"
    assert trace.paths_to(s.KRAKEN)[0] == [s.T1, s.S1, s.KRAKEN]


def test_relations_safe_owners_and_gas_funding(trace):
    rel = {(r.kind, r.subject, r.other): r for r in trace.relations}
    owner = rel[("safe_owner", s.L2, s.L1)]
    assert owner.in_trace and "shared control" in owner.statement and "1 of 2" in owner.statement
    assert not rel[("safe_owner", s.L2, s.SAFE_COSIGNER)].in_trace   # a lead outside the trace
    assert trace.nodes[s.L2].safe == {"owners": [s.L1, s.SAFE_COSIGNER], "threshold": 1}
    assert {r.subject for r in trace.relations if r.kind == "safe_owner"} == {s.L2}   # plain wallets are not Safes
    assert rel[("first_funder", s.H4, s.BINANCE14)].evidence == "observed"
    kinds = {(i.kind, i.subject) for i in trace.inferences}
    assert ("funded_by_trace_wallet", s.L2) in kinds                  # T2 paid L2's gas before the theft
    assert ("funded_by_trace_wallet", s.H1) not in kinds              # its first ETH was the traced transfer
    assert ("exchange_funded", s.H4) in kinds
    notable = {(r.kind, r.subject) for r in trace.relations if r.notable}
    assert notable == {("safe_owner", s.L2), ("first_funder", s.L2), ("first_funder", s.H4)}


def test_backward_trace_finds_where_funds_came_from(env):
    conn, ingest = env
    t = trace_sources(conn, s.DEP1, TraceConfig(max_hops=4), ingest=ingest)
    origins = {d.address: d for d in t.destinations}
    assert set(origins) == {s.V1, s.V2}
    # DEP1 got 239 ETH from H1. H1's most recent inflows explain it first (last in, first out):
    # 40 ETH from T2 (paid for by V2's ETH), then 199 of T1's 200 ETH (paid for by V1).
    assert origins[s.V2].traced_value_in == Decimal(120_000)
    assert origins[s.V1].traced_value_in == Decimal(597_000)
    assert origins[s.V1].received == {"ETH": Decimal(500)}              # observed: the whole transfer
    assert t.paths_to(s.V1)[0] == [s.V1, s.T1, s.H1, s.DEP1]
    assert origins[s.V1].terminal_reason == "dormant"
    assert t.explain("dormant").startswith("No earlier incoming transfers")
    # going backward, upstream wallets funding the next one is the flow itself: no "same operator" claim
    assert not [i for i in t.inferences if i.kind == "funded_by_trace_wallet"]


def test_backward_trace_stops_at_known_case_wallets(env):
    conn, ingest = env
    t = trace_sources(conn, s.DEP1, TraceConfig(max_hops=4, stop_at=(s.T1,)), ingest=ingest)
    assert t.nodes[s.T1].terminal_reason == "case_wallet"
    assert s.V1 not in t.nodes                                          # not followed past the case wallet
    assert {d.address for d in t.destinations} == {s.T1, s.V2}


def test_per_asset_tracing_follows_the_coins(env):
    conn, ingest = env
    t = trace_funds(conn, [s.T3], TraceConfig(max_hops=3), ingest=ingest)
    n = t.nodes
    assert s.BYBIT1 not in n                                            # M's own USDT is not stolen
    assert n[s.BYBIT2].traced_received == {"ETH": Decimal(10), "WBTC": Decimal("0.5")}
    assert n[s.BYBIT3].traced_received == {"USDT": Decimal(17_500)}     # what the swap actually gave
    assert n[s.BYBIT3].received == {"USDT": Decimal(35_000)}            # observed: the whole transfer
    assert n[s.BYBIT4].traced_received == {"USDT": Decimal(20_000)}     # 10 of the 15 ETH swapped were stolen
    assert n[s.COINBASE1].traced_received == {"WETH": Decimal(5)}       # wrapped ETH is the same asset
    assert s.WETH not in n and s.UNISWAP_ROUTER not in n
    assert s.Z1 not in n and s.Z2 not in n                               # unpriced tokens are not followed
    assert {u["asset_symbol"] for u in t.unpriced} == {"LINK", "MOON"}  # ... but listed (look-alike fakes are not)
    spam = dict(conn.execute("SELECT asset_address, bool_and(is_spam_suspect) FROM fct_transfers "
                             "WHERE asset_address IN (%s, %s, %s) GROUP BY 1", (s.FAKE_ETH, s.FAKE_UNI, s.MOON)).fetchall())
    assert spam == {s.FAKE_ETH: True, s.FAKE_UNI: True, s.MOON: False}
    assert n[s.BYBIT3].traced_value_in == Decimal(17_500)               # USD only for display: 17,500 x $1


def test_tokens_priced_with_high_confidence_are_followed(env):
    from datetime import datetime, timezone

    from tracex.sources import prices
    conn, ingest = env
    day = int(datetime(2023, 11, 14, 1, tzinfo=timezone.utc).timestamp())

    def handler(request):
        path = request.url.path
        if path.startswith("/prices/current/"):
            confidence = {f"ethereum:{s.LINK}": 0.99, f"ethereum:{s.MOON}": 0.2}
            return httpx.Response(200, json={"coins": {c: {"price": 15.0, "symbol": "X", "confidence": confidence[c]}
                                                       for c in path.split("/")[3].split(",") if c in confidence}})
        coin = path.split("/chart/")[1]
        price = {"coingecko:ethereum": 3000.0, f"ethereum:{s.LINK}": 15.0}.get(coin, 1.0)
        return httpx.Response(200, json={"coins": {coin: {"prices": [{"timestamp": day, "price": price}]}}})
    try:
        prices.update_prices(conn, httpx.Client(transport=httpx.MockTransport(handler)))
        checks = dict(conn.execute("SELECT token_address, priced FROM token_price_checks").fetchall())
        assert checks[s.LINK] is True and checks[s.MOON] is False
        assert not {s.SPAM, s.FAKE_ETH, s.FAKE_UNI} & set(checks)          # spam is never even asked about
        t = trace_funds(conn, [s.T3], TraceConfig(max_hops=3), ingest=ingest)
        # 6 (wallet, asset) pairs but 5 counterparties: with top 5 per counterparty, LINK is still followed
        assert t.nodes[s.BINANCE8].traced_received == {"LINK": Decimal(500)}
        assert t.nodes[s.BINANCE8].traced_value_in == Decimal(7_500)     # 500 LINK x $15
        assert [u["asset_symbol"] for u in t.unpriced] == ["MOON"]
    finally:
        conn.execute("DELETE FROM asset_prices_daily")
        conn.execute("DELETE FROM token_price_checks")
        conn.commit()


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
    assert graph.hubs(g, 1)[0]["address"] == s.T1                    # 5 counterparties: the busiest hub
    ng = graph.neighbourhood_graph(conn, s.H1, depth=2)
    assert ng.has_edge(s.T1, s.H1) and ng.has_edge(s.DEP1, s.COINBASE1)


def test_bad_input_is_rejected(env):
    conn, ingest = env
    with pytest.raises(ValueError):
        trace_funds(conn, "0x123", ingest=ingest)
    with pytest.raises(ValueError):
        trace_funds(conn, s.T1, TraceConfig(max_hops=10), ingest=ingest)


def test_daily_prices_value_transfers_at_their_own_day(env):
    """Runs last: it adds daily prices, checks them, then removes them."""
    from datetime import datetime, timezone

    from tracex.sources import prices
    conn, _ = env
    day_start = int(datetime(2023, 11, 14, tzinfo=timezone.utc).timestamp())   # the scenario's day
    requests = []

    def handler(request):
        if request.url.path.startswith("/prices/current/"):
            return httpx.Response(200, json={"coins": {}})           # no extra tokens priced here
        requests.append(request)
        coin = request.url.path.split("/chart/")[1]
        return httpx.Response(200, json={"coins": {
            coin: {"prices": [{"timestamp": day_start + 3600, "price": 2000.0 if coin == "coingecko:ethereum" else 1.0}]}}})
    http = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        assert prices.update_prices(conn, http) == 4                  # ETH, WETH, WBTC and USDT: the assets with transfers
        assert prices.update_prices(conn, http) == 0                  # nothing missing: no new request
        assert len(requests) == 4
        row = conn.execute("SELECT usd_value_approx, price_source FROM fct_transfers "
                           "WHERE from_address = %s AND to_address = %s", (s.V1, s.T1)).fetchone()
        assert row == (Decimal("1000000.00"), "daily")                 # 500 ETH at that day's $2,000

        # A trace values its traced funds at one day's prices, observed values at each day's own.
        from datetime import date
        conn.execute("INSERT INTO asset_prices_daily VALUES ('eth', '2023-11-20', 4000, 'test', now())")
        t = trace_funds(conn, [s.T1], TraceConfig(max_hops=2))
        assert t.stats["value_date"] == "2023-11-14"
        assert t.nodes[s.L1].traced_value_in == Decimal(60_000)        # 30 ETH x $2,000
        later = trace_funds(conn, [s.T1], TraceConfig(max_hops=2, value_date=date(2023, 11, 20)))
        assert later.nodes[s.L1].traced_value_in == Decimal(120_000)   # 30 ETH x $4,000
        assert later.nodes[s.L1].received_usd_approx == Decimal(60_000)   # observed: that day's $2,000
    finally:
        conn.execute("DELETE FROM asset_prices_daily")
        conn.commit()
