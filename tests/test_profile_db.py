"""Wallet profile (Arkham-style), graph analytics, contract calls, report period, scheduled refresh."""

import asyncio
import json
from decimal import Decimal

import pytest

from tests import scenario as s
from tests.test_engine_db import CLIENT, DB, env  # noqa: F401  (shared fixture)
from tracex import service

pytestmark = pytest.mark.skipif(not DB, reason="TEST_DATABASE_URL not set")


@pytest.fixture
def live(env, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", DB)
    monkeypatch.setenv("ETHERSCAN_API_KEY", "test-key")
    monkeypatch.setattr(service, "explorer_client", lambda settings: CLIENT["client"])
    monkeypatch.setattr(service, "refresh_prices", lambda conn: 0)
    return env


def _settings():
    from tracex.config import get_settings
    return get_settings()


def test_wallet_profile_like_arkham(live):
    conn, _ = live
    # make sure the scenario wallets are ingested (other test modules may run in any order)
    service.run_trace(conn, _settings(), [s.T1, s.T2], service.TraceOptions(hops=4))
    service.run_trace(conn, _settings(), [s.T3], service.TraceOptions(hops=3))
    p = service.wallet_profile(conn, _settings(), s.DEP1)
    assert [(h["asset_symbol"], h["amount"]) for h in p["holdings"]] == [("ETH", Decimal("0.1"))]
    assert p["eth_balance_check"]["matches"] is True                     # history agrees with the chain
    ents = {e["entity"]: e for e in p["entities"]}
    assert ents["Coinbase"]["is_labelled"] and ents["Coinbase"]["usd_out"] == Decimal("716700")
    assert ents[s.H1]["usd_in"] == Decimal("717000")
    assert p["balance_history"][-1]["usd"] == Decimal("300.00")          # 0.1 ETH left at $3,000
    assert {x["usd"] for x in p["balance_history"]} == {Decimal("300.00")}  # in and out on the same day
    assert p["history_complete"] and p["first_funder"]["funder"] == s.H1

    swap = service.wallet_profile(conn, _settings(), s.S1, verify=False)
    assert swap["swaps"][0]["sold"] == ["20.0000 ETH"] and swap["swaps"][0]["bought"] == ["60,000.0000 USDT"]
    assert swap["contract_calls"][0]["function_name"].startswith("swapExactETHForTokens")
    assert [(h["asset_symbol"], round(h["amount"], 4)) for h in swap["holdings"]] == [("ETH", Decimal("-0.003"))]

    w = service.wallet_profile(conn, _settings(), s.W, verify=False)
    assert w["holdings"] == []                                           # wrapped then sent: nothing left
    calls = {c["function_name"].split("(")[0]: c for c in w["contract_calls"]}
    assert calls["approve"]["value_eth"] == 0                            # a call that moved no value


def test_graph_analytics_on_trace_and_wallet(live):
    conn, _ = live
    t = service.run_trace(conn, _settings(), [s.T1, s.T2], service.TraceOptions(hops=4))
    ga = service.trace_graph_analytics(t)
    assert ga["wallets"] == len(t.nodes) and len(ga["routes"]) == len(t.destinations)
    keys = [r["address"] for r in ga["key_intermediaries"]]
    assert s.H1 in keys and s.T1 not in keys and s.COINBASE1 not in keys   # no starting wallets, no services
    coinbase = next(r for r in ga["routes"] if r["destination"] == s.COINBASE1)
    assert coinbase["paths"] == 2 and coinbase["shortest_hops"] == 3     # via T1 and via T2, both through H1
    g, wa = service.wallet_graph_analytics(conn, s.H2)
    assert wa["connected_to_start"][s.H2] >= 3 and wa["frequent_pairs"]


def test_report_has_investigation_period(live):
    from tracex.report import build_report, to_markdown
    conn, _ = live
    t = service.run_trace(conn, _settings(), [s.T1], service.TraceOptions(hops=3))
    r = build_report(t)
    assert r["scope"]["investigation_period"]["from"].startswith("2023-11-14")
    assert "| Investigation period | 2023-11-14 to 2023-11-14" in to_markdown(r)


def test_api_profile_graph_and_contract_calls(live):
    from fastapi.testclient import TestClient
    from tracex.api import app
    c = TestClient(app)
    p = c.get(f"/wallets/{s.DEP1}/profile").json()
    assert p["holdings"][0]["asset_symbol"] == "ETH" and p["entities"]
    calls = c.get(f"/wallets/{s.W}/contract-calls").json()["contract_calls"]
    assert any(x["function_name"].startswith("approve") for x in calls)
    g = c.get(f"/wallets/{s.H2}/graph").json()
    assert g["analytics"]["wallets"] >= 4 and g["edges"]
    a = c.post("/trace/analytics", json={"addresses": [s.T1, s.T2], "hops": 4}).json()
    assert a["key_intermediaries"]


def _call(name, args):
    from tracex.mcp_server import mcp
    result = asyncio.run(mcp.call_tool(name, args))
    return json.loads(result.content[0].text)


def test_mcp_profile_and_graph_tools(live):
    from mcp.server.mcpserver.exceptions import ToolError
    p = _call("get_wallet_profile", {"address": s.DEP1})
    assert p["holdings"][0]["asset_symbol"] == "ETH" and p["eth_balance_check"]["matches"]
    ga = _call("analyze_wallet_graph", {"addresses": [s.T1, s.T2], "hops": 4})
    assert ga["key_intermediaries"] and ga["routes"]
    nb = _call("analyze_wallet_graph", {"addresses": [s.H2], "mode": "neighbourhood"})
    assert nb["address"] == s.H2 and nb["hubs"]
    with pytest.raises(ToolError, match="mode must be"):
        _call("analyze_wallet_graph", {"addresses": [s.H2], "mode": "sideways"})


def test_scheduled_refresh_command(live, capsys):
    import argparse

    import tracex.__main__ as cli
    from tracex.config import get_settings
    code = cli.cmd_refresh(get_settings(), argparse.Namespace(wallets=[s.T1, s.H1], older_than_hours=20, limit=10))
    out = capsys.readouterr().out
    assert code == 0 and "Refreshing 2 wallet(s)" in out and "2 refreshed" in out


def test_dashboard_wallet_profile_view(live):
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file("../dashboard/app.py", default_timeout=120)
    at.session_state["view"] = "Wallet profile"
    at.session_state["profile_address"] = s.DEP1
    at.run()
    assert not at.exception, at.exception
    assert [t.label for t in at.tabs] == ["Top counterparties", "Transfers", "Swaps", "Contract calls", "Connections"]
    assert any("Portfolio" in m.value for m in at.markdown)
    assert any("Trace where its money went" in b.label for b in at.button)
