"""TraceX REST API (FastAPI).

    uv run uvicorn tracex.api:app --reload          then open http://127.0.0.1:8000/docs

Every endpoint reads from the same Postgres database as the CLI and the MCP
server. Wallets that are not in the database yet are ingested on demand (set
TRACEX_API_INGEST=0 to turn that off, for example on a public demo).
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import date
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from tracex import service
from tracex.config import get_settings
from tracex.db import connect, migrate
from tracex.engine.queries import ModelsMissing
from tracex.engine.graph import trace_to_graph
from tracex.report import build_report, to_markdown
from tracex.sources.explorer import AllProvidersFailed

app = FastAPI(
    title="TraceX API",
    version="0.1.0",
    description=("Blockchain forensics for Ethereum: wallet histories, counterparties, multi-hop fund traces "
                 "(forward and backward) and evidence-backed investigation reports. Observed facts link to "
                 "transactions; inferences are labelled as such."),
)


def _ingest_allowed() -> bool:
    return os.getenv("TRACEX_API_INGEST", "1") != "0"


@contextmanager
def _db():
    settings = get_settings()
    with connect(settings.database_url) as conn:
        yield conn, settings


@app.exception_handler(service.TraceXError)
async def _bad_request(request: Request, exc: service.TraceXError):
    return JSONResponse(status_code=400, content={"error": str(exc)})


@app.exception_handler(ModelsMissing)
async def _not_built(request: Request, exc: ModelsMissing):
    return JSONResponse(status_code=503, content={"error": str(exc)})


@app.exception_handler(AllProvidersFailed)
async def _upstream(request: Request, exc: AllProvidersFailed):
    return JSONResponse(status_code=502, content={
        "error": "The blockchain data providers did not answer. Try again in a minute.", "detail": str(exc)})


class TraceRequest(BaseModel):
    addresses: list[str] = Field(..., min_length=1, max_length=service.MAX_ADDRESSES,
                                 description="Starting wallets (0x addresses).")
    direction: Literal["forward", "backward"] = Field("forward", description="forward: where the money went; "
                                                                             "backward: where it came from")
    hops: int = Field(5, ge=1, le=6)
    top: int = Field(5, ge=1, le=20, description="Counterparties followed per wallet")
    min_usd: float = Field(100.0, ge=0)
    asset: str | None = Field(None, description="Trace one asset only (symbol or token address)")
    stop_at: list[str] = Field(default_factory=list, description="Wallets already known to be part of the case")
    value_date: date | None = Field(None, description="Show USD at this day's prices")

    def options(self) -> service.TraceOptions:
        return service.TraceOptions(direction=self.direction, hops=self.hops, top=self.top, min_usd=self.min_usd,
                                    asset=self.asset, stop_at=tuple(self.stop_at), value_date=self.value_date)


class ReportRequest(TraceRequest):
    title: str | None = None


@app.get("/health")
def health():
    """Liveness and database check."""
    try:
        with _db() as (conn, _):
            migrate(conn)
            conn.execute("SELECT 1 FROM fct_transfers LIMIT 1")
        return {"status": "ok", "database": "ok"}
    except ModelsMissing as exc:
        raise HTTPException(503, str(exc))
    except Exception as exc:
        raise HTTPException(503, f"database unavailable: {type(exc).__name__}")


@app.get("/wallets/{address}/history")
def history(address: str, limit: int = Query(50, ge=1, le=500), asset: str | None = None):
    """A wallet's transfers, newest first, each with its Etherscan link."""
    with _db() as (conn, settings):
        return service.jsonable(service.wallet_history(conn, settings, address, limit, asset, _ingest_allowed()))


@app.get("/wallets/{address}/counterparties")
def counterparties(address: str, direction: Literal["in", "out", "both"] = "both",
                   limit: int = Query(20, ge=1, le=100)):
    """Who a wallet transacts with, by value."""
    with _db() as (conn, settings):
        return service.jsonable(service.wallet_counterparties(conn, settings, address, direction, limit,
                                                              _ingest_allowed()))


@app.get("/wallets/{address}/timeline")
def timeline(address: str, limit: int = Query(200, ge=1, le=1000)):
    """A wallet's transfers oldest first."""
    with _db() as (conn, settings):
        return service.jsonable(service.wallet_timeline(conn, settings, address, limit, _ingest_allowed()))


@app.get("/wallets/{address}/profile")
def profile(address: str):
    """Arkham-style wallet profile: label, holdings (ETH checked on-chain), balance history, counterparties
    by entity, transfers, swaps and contract calls."""
    with _db() as (conn, settings):
        p = service.wallet_profile(conn, settings, address, ingest=_ingest_allowed())
    p["transfers"] = p["transfers"][:500]
    return service.jsonable(p)


@app.get("/wallets/{address}/contract-calls")
def contract_calls(address: str, limit: int = Query(100, ge=1, le=500)):
    """Contract functions this wallet called, including calls that moved no value."""
    with _db() as (conn, settings):
        a = service.addresses_from([address])[0]
        service.ensure_ingested(conn, settings, a, _ingest_allowed())
        from tracex.engine.queries import contract_calls as q
        return service.jsonable({"address": a, "contract_calls": q(conn, a, limit)})


@app.get("/wallets/{address}/graph")
def wallet_graph(address: str, depth: int = Query(2, ge=1, le=3)):
    """Graph analytics on a wallet's neighbourhood: connected wallets, key intermediaries, hubs, frequent pairs."""
    with _db() as (conn, settings):
        a = service.addresses_from([address])[0]
        service.ensure_ingested(conn, settings, a, _ingest_allowed())
        g, analytics = service.wallet_graph_analytics(conn, a, depth=depth)
    return service.jsonable({"address": a, "analytics": analytics,
                             "edges": [{"source": u, "target": v, **d} for u, v, d in g.edges(data=True)]})


@app.post("/trace/analytics")
def trace_analytics(req: TraceRequest):
    """Graph analytics on a trace: key intermediaries, shared routes, routes per end point, hubs, frequent pairs."""
    with _db() as (conn, settings):
        t = service.run_trace(conn, settings, req.addresses, req.options(), ingest=_ingest_allowed())
    return service.jsonable(service.trace_graph_analytics(t))


@app.post("/trace")
def trace(req: TraceRequest, full: bool = Query(False, description="Include every node and edge")):
    """Multi-hop trace. Returns a summary, plus the full graph with full=true."""
    with _db() as (conn, settings):
        t = service.run_trace(conn, settings, req.addresses, req.options(), ingest=_ingest_allowed())
    out = {"summary": service.summarize(t)}
    if full:
        out["trace"] = t.to_dict()
    return service.jsonable(out)


@app.post("/trace/graph")
def trace_graph(req: TraceRequest):
    """The trace as a graph (nodes and edges) for visualisation."""
    with _db() as (conn, settings):
        t = service.run_trace(conn, settings, req.addresses, req.options(), ingest=_ingest_allowed())
    g = trace_to_graph(t)
    return service.jsonable({
        "nodes": [{"id": n, **d} for n, d in g.nodes(data=True)],
        "edges": [{"source": a, "target": b, **d} for a, b, d in g.edges(data=True)],
    })


@app.post("/report")
def report(req: ReportRequest, format: Literal["json", "markdown"] = "json"):
    """Evidence-backed investigation report: observed facts, inferences and limits kept apart."""
    with _db() as (conn, settings):
        t = service.run_trace(conn, settings, req.addresses, req.options(), ingest=_ingest_allowed())
    r = build_report(t, req.title)
    if format == "markdown":
        return PlainTextResponse(to_markdown(r), media_type="text/markdown")
    return r
