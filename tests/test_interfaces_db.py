"""Report, REST API and MCP server, against the synthetic scenario in a throwaway database.

Run with TEST_DATABASE_URL set (see test_engine_db.py). Network calls are replaced by the
fake explorer, and daily price updates are switched off.
"""

import asyncio
import json
import os

import pytest

from tests import scenario as s
from tests.test_engine_db import CLIENT, DB, env  # noqa: F401  (shared fixture)
from tracex import service

pytestmark = pytest.mark.skipif(not DB, reason="TEST_DATABASE_URL not set")


@pytest.fixture
def live(env, monkeypatch):
    """Point the service layer at the test database and the fake explorer."""
    monkeypatch.setenv("DATABASE_URL", DB)
    monkeypatch.setenv("ETHERSCAN_API_KEY", "test-key")
    monkeypatch.setenv("TRACEX_API_INGEST", "1")
    monkeypatch.setattr(service, "explorer_client", lambda settings: CLIENT["client"])
    monkeypatch.setattr(service, "refresh_prices", lambda conn: 0)
    return env


# ----------------------------------------------------------------------------- report

def test_report_keeps_observed_and_inferred_apart(live):
    from tracex.config import get_settings
    from tracex.report import build_report, to_markdown
    conn, _ = live
    t = service.run_trace(conn, get_settings(), [s.T1, s.T2], service.TraceOptions(hops=4))
    r = build_report(t, "Test case")
    json.dumps(r)                                                       # fully serialisable
    assert r["observed"]["destinations"][0]["name"] == "Coinbase"
    assert any("Coinbase" in k for k in r["key_findings"])
    assert all(i["evidence"] == "inferred" for i in r["inferred"])
    md = to_markdown(r)
    observed, inferred = md.split("## 6. Inferences (not proof)")
    assert "likely Coinbase deposit address" not in observed.split("## 3.")[0].split("| # |")[0]
    assert "typical of a Coinbase deposit address" in inferred           # the judgement lives in section 6
    assert "## 9. Method and limits" in md and "TraceX traces addresses, not people." in md
    assert "https://etherscan.io/tx/0x" in observed                       # observed facts carry evidence


def test_backward_report(live):
    from tracex.config import get_settings
    from tracex.report import build_report, to_markdown
    conn, _ = live
    t = service.run_trace(conn, get_settings(), [s.DEP1], service.TraceOptions(direction="backward", hops=4))
    md = to_markdown(build_report(t))
    assert "Where the funds came from" in md and s.V1 in md


# ----------------------------------------------------------------------------- REST API

@pytest.fixture
def client(live):
    from fastapi.testclient import TestClient
    from tracex.api import app
    return TestClient(app)


def test_api_health_and_wallet_endpoints(client):
    assert client.get("/health").json() == {"status": "ok", "database": "ok"}
    h = client.get(f"/wallets/{s.T1}/history", params={"limit": 5}).json()
    assert h["address"] == s.T1 and len(h["transfers"]) == 5
    assert all(t["evidence_url"].startswith("https://etherscan.io/tx/") for t in h["transfers"])
    c = client.get(f"/wallets/{s.T1}/counterparties", params={"direction": "out"}).json()
    assert c["counterparties"][0]["counterparty"] == s.H1
    tl = client.get(f"/wallets/{s.T1}/timeline").json()["events"]
    assert [e["block_time"] for e in tl] == sorted(e["block_time"] for e in tl)


def test_api_trace_report_and_graph(client):
    body = {"addresses": [s.T3], "hops": 3}
    summary = client.post("/trace", json=body).json()["summary"]
    assert {d["address"] for d in summary["destinations"]} >= {s.BYBIT2, s.BYBIT3, s.BYBIT4, s.COINBASE1}
    md = client.post("/report", params={"format": "markdown"}, json={**body, "title": "T3"}).text
    assert md.startswith("# T3")
    g = client.post("/trace/graph", json=body).json()
    assert {n["id"] for n in g["nodes"]} >= {s.T3, s.M, s.BYBIT2}
    assert any(e["source"] == s.P and e["target"] == s.BYBIT3 for e in g["edges"])


def test_api_errors_are_clear(client):
    r = client.get("/wallets/0x123/history")
    assert r.status_code == 400 and "not an Ethereum address" in r.json()["error"]
    r = client.post("/trace", json={"addresses": [s.T1], "hops": 9})
    assert r.status_code == 422                                        # validated before running
    r = client.post("/trace", json={"addresses": [s.T1], "direction": "sideways"})
    assert r.status_code == 422


# ----------------------------------------------------------------------------- MCP server

def _call(name, args):
    from tracex.mcp_server import mcp
    result = asyncio.run(mcp.call_tool(name, args))
    return json.loads(result.content[0].text) if result.content[0].text.startswith("{") else result.content[0].text


def test_mcp_exposes_six_tools_resources_and_prompts(live):
    from tracex.mcp_server import mcp
    tools = {t.name for t in asyncio.run(mcp.list_tools())}
    assert tools == {"get_wallet_transaction_history", "get_wallet_counterparties", "get_transaction_timeline",
                     "trace_fund_movements", "trace_multi_hop_transactions", "generate_investigation_report",
                     "get_wallet_profile", "analyze_wallet_graph"}
    assert "first in, first out" in asyncio.run(mcp.read_resource("tracex://methodology"))[0].content
    wallet = json.loads(asyncio.run(mcp.read_resource(f"tracex://wallet/{s.T1}"))[0].content)
    assert wallet["ingested"] is True
    prompt = asyncio.run(mcp.get_prompt("investigate_theft", {"addresses": s.T1}))
    assert "trace_fund_movements" in prompt.messages[0].content.text


def test_mcp_tools_answer_with_evidence(live):
    summary = _call("trace_fund_movements", {"addresses": [s.T1, s.T2], "hops": 4})
    assert summary["destinations"][0]["name"] == "Coinbase"
    assert summary["inferences_not_proof"] and summary["relations_observed"]
    path = _call("trace_multi_hop_transactions", {"from_address": s.T1, "to_address": s.COINBASE1})
    assert path["reached"] and path["paths"][0]["wallets"] == [s.T1, s.H1, s.DEP1, s.COINBASE1]
    assert path["paths"][0]["steps"][0]["evidence"][0].startswith("https://etherscan.io/tx/")
    miss = _call("trace_multi_hop_transactions", {"from_address": s.T3, "to_address": s.KRAKEN, "max_hops": 2})
    assert miss["reached"] is False and miss["destinations_instead"]
    history = _call("get_wallet_transaction_history", {"address": s.T1, "limit": 3})
    assert len(history["transfers"]) == 3
    report = _call("generate_investigation_report", {"addresses": [s.T3], "hops": 3, "title": "T3 report"})
    assert report.startswith("# T3 report") and "## 6. Inferences (not proof)" in report


def test_mcp_errors_are_messages_not_stack_traces(live):
    from mcp.server.mcpserver.exceptions import ToolError
    with pytest.raises(ToolError, match="not an Ethereum address"):
        _call("get_wallet_counterparties", {"address": "hello"})
    with pytest.raises(ToolError, match="direction must be"):
        _call("trace_fund_movements", {"addresses": [s.T1], "direction": "sideways"})
    with pytest.raises(ToolError, match="value_date must look like"):
        _call("trace_fund_movements", {"addresses": [s.T1], "value_date": "June"})
