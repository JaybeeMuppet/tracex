"""TraceX investigation dashboard (Streamlit).

    uv run streamlit run dashboard/app.py

Enter one or more wallets, choose forward (where did the money go?) or backward
(where did it come from?), and TraceX shows the flow as an interactive graph,
the end points with their evidence, the timeline and a downloadable report.
It uses the same service layer as the CLI, the REST API and the MCP server.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # run from anywhere

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

from tracex import service
from tracex.config import get_settings
from tracex.db import connect, migrate
from tracex.engine.queries import ModelsMissing
from tracex.report import build_report, to_markdown
from tracex.viz import COLORS, graph_html, node_kind

log = logging.getLogger("tracex.dashboard")

DEMO = {
    "addresses": "0x8c6525dba109111b47b8264540e23f1f04e5581d\n0xe925c31d47d1abc41bd8a407e027302ac8c4dcef",
    "title": "June 2024 home-invasion theft",
    "hops": 6,
    "value_date": date(2024, 6, 17),
}
ETHERSCAN = "https://etherscan.io"

st.set_page_config(page_title="TraceX: follow the money", page_icon="🔎", layout="wide")
st.markdown("""<style>
  .block-container {padding-top: 2rem; padding-bottom: 3rem;}
  div[data-testid="stMetricValue"] {font-size: 1.6rem;}
  .tx-sub {color:#9a9da3; margin-top:-0.6rem; margin-bottom:1rem;}
  .tx-pill {display:inline-block; padding:1px 8px; border-radius:999px; font-size:0.78rem; margin-right:6px;}
  .tx-addr {font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size:0.85rem; color:#b4b7bd;}
  .tx-why {color:#8b8e94; font-size:0.85rem;}
</style>""", unsafe_allow_html=True)


def _ingest_allowed() -> bool:
    return os.getenv("TRACEX_DASHBOARD_INGEST", "1") != "0"


def _short(a: str) -> str:
    return f"{a[:6]}…{a[-4:]}"


def _usd(v) -> str:
    return f"${float(v or 0):,.0f}"


def _coins(d: dict, places: int = 4) -> str:
    return ", ".join(f"{float(v):,.{places}f} {k}" for k, v in d.items() if v) or "-"


def _addr_link(a: str, text: str | None = None) -> str:
    return f"[{text or _short(a)}]({ETHERSCAN}/address/{a})"


def _pill(kind: str, text: str) -> str:
    return f'<span class="tx-pill" style="background:{COLORS.get(kind, "#4a4f57")}33;color:{COLORS.get(kind, "#cfd1d4")};' \
           f'border:1px solid {COLORS.get(kind, "#4a4f57")}">{text}</span>'


@st.cache_data(ttl=3600, show_spinner=False)
def run_trace(addresses: tuple, direction: str, hops: int, top: int, min_usd: float,
              value_date: date | None, stop_at: tuple, refresh: bool):
    settings = get_settings()
    options = service.TraceOptions(direction=direction, hops=hops, top=top, min_usd=min_usd,
                                   value_date=value_date, stop_at=stop_at, refresh_prices=refresh)
    with connect(settings.database_url) as conn:
        migrate(conn)
        return service.run_trace(conn, settings, list(addresses), options, ingest=_ingest_allowed())


def load_demo():
    st.session_state["addresses"] = DEMO["addresses"]
    st.session_state["hops"] = DEMO["hops"]
    st.session_state["use_date"] = True
    st.session_state["value_date"] = DEMO["value_date"]
    st.session_state["direction"] = "Where did the money go?"
    st.session_state["title"] = DEMO["title"]


# Shareable links: ?wallets=0x..,0x..&hops=6&direction=backward&value_date=2024-06-17&stop_at=0x..&run=1
qp = st.query_params
if "run" not in st.session_state and qp.get("wallets"):
    st.session_state["run"] = {
        "addresses": tuple(a for a in qp.get("wallets", "").replace(",", " ").split() if a),
        "direction": "backward" if qp.get("direction") == "backward" else "forward",
        "hops": max(1, min(6, int(qp.get("hops", 5)))), "top": max(1, min(10, int(qp.get("top", 5)))),
        "min_usd": float(qp.get("min_usd", 100)),
        "value_date": date.fromisoformat(qp["value_date"]) if qp.get("value_date") else None,
        "stop_at": tuple(a for a in qp.get("stop_at", "").replace(",", " ").split() if a),
        "refresh": qp.get("prices", "1") != "0",
    }
    st.session_state["addresses"] = "\n".join(st.session_state["run"]["addresses"])
    st.session_state["hops"] = st.session_state["run"]["hops"]
    if qp.get("title"):
        st.session_state["title"] = qp["title"]


# ----------------------------------------------------------------------------- sidebar

with st.sidebar:
    st.markdown("### 🔎 TraceX")
    st.caption("Follow funds across Ethereum wallets, with evidence for every step.")
    st.button("Load the demo case", on_click=load_demo, use_container_width=True,
              help="A public June 2024 home-invasion theft (about $4.4M)")
    with st.form("trace"):
        st.text_area("Wallets (one per line)", key="addresses", height=110,
                     placeholder="0x...")
        st.radio("Question", ["Where did the money go?", "Where did it come from?"], key="direction")
        st.slider("Hops", 1, 6, 5, key="hops", help="How far to follow the funds. 6 for long laundering chains.")
        with st.expander("More options"):
            st.slider("Counterparties followed per wallet", 1, 10, 5, key="top")
            st.number_input("Ignore flows below (USD)", 0, 1_000_000, 100, step=50, key="min_usd")
            st.checkbox("Value at a fixed date", key="use_date",
                        help="USD at this day's prices. Default: the day the funds first moved.")
            st.date_input("Value date", value=DEMO["value_date"], key="value_date")
            st.text_area("Known case wallets (stop there)", key="stop_at", height=70,
                         help="Wallets already known to be part of the case: reached, not followed further.")
            st.text_input("Report title", key="title")
            st.checkbox("Update daily prices", value=True, key="refresh",
                        help="Fetch missing daily prices from DefiLlama before tracing.")
        submitted = st.form_submit_button("Run trace", type="primary", use_container_width=True)
    st.caption("TraceX traces addresses, not people.")

if submitted:
    st.session_state["run"] = {
        "addresses": tuple(a for a in st.session_state["addresses"].replace(",", " ").split() if a),
        "direction": "forward" if st.session_state["direction"].startswith("Where did the money go") else "backward",
        "hops": st.session_state["hops"], "top": st.session_state.get("top", 5),
        "min_usd": float(st.session_state.get("min_usd", 100)),
        "value_date": st.session_state["value_date"] if st.session_state.get("use_date") else None,
        "stop_at": tuple(a for a in st.session_state.get("stop_at", "").replace(",", " ").split() if a),
        "refresh": st.session_state.get("refresh", True),
    }

# ----------------------------------------------------------------------------- header

st.title("TraceX")
st.markdown('<div class="tx-sub">Blockchain forensics for Ethereum: where stolen funds went, step by step, '
            'with an Etherscan link for every transfer.</div>', unsafe_allow_html=True)

params = st.session_state.get("run")
if not params:
    c1, c2, c3 = st.columns(3)
    c1.markdown("**1. Enter wallets**  \nThe wallets that received the stolen funds, or any wallet you want to study.")
    c2.markdown("**2. Run the trace**  \nTraceX fetches each wallet's history and follows the coins hop by hop, "
                "converting at swaps and stopping at exchanges, bridges and mixers.")
    c3.markdown("**3. Read the evidence**  \nAn interactive flow graph, the end points, a timeline and a report "
                "that keeps observed facts apart from inferences.")
    st.info("New here? Click **Load the demo case** in the sidebar, then **Run trace**.")
    st.stop()

try:
    with st.spinner("Tracing. New wallets are fetched from Etherscan first, which can take a minute..."):
        t = run_trace(**params)
except service.TraceXError as exc:
    st.error(str(exc))
    st.stop()
except ModelsMissing as exc:
    st.error(f"The database is not ready: {exc}")
    st.stop()
except Exception as exc:
    log.exception("Trace failed")
    st.error(f"Something went wrong while tracing ({type(exc).__name__}). Try again, or check the server log.")
    st.stop()

forward = t.direction == "forward"
report = build_report(t, st.session_state.get("title") or None)
summary = service.summarize(t, top=20)

m = st.columns(5)
m[0].metric("Traced out of the starting wallets" if forward else "Traced into the wallet(s)",
            _usd(t.stats["traced_out_of_sources"]), help=f"USD at {t.value_date} prices")
m[1].metric("End points" if forward else "Origins", len(t.destinations))
m[2].metric("Wallets", t.stats["wallets"])
m[3].metric("Transfers", t.stats["transfers"])
m[4].metric("Swaps", t.stats["swaps"])

share = {"wallets": ",".join(params["addresses"]), "hops": params["hops"], "run": 1}
if params["direction"] == "backward":
    share["direction"] = "backward"
if params["value_date"]:
    share["value_date"] = params["value_date"].isoformat()
if params["stop_at"]:
    share["stop_at"] = ",".join(params["stop_at"])
from urllib.parse import urlencode
st.caption(f"Share this trace: add `?{urlencode(share)}` to the dashboard address.")

with st.container(border=True):
    st.markdown("**Key findings**")
    for k in report["key_findings"]:
        st.markdown(f"- {k}")

tab_graph, tab_ends, tab_time, tab_report, tab_wallet = st.tabs(
    ["Flow graph", "End points and evidence" if forward else "Origins and evidence", "Timeline", "Report",
     "Wallet lookup"])

# ----------------------------------------------------------------------------- graph

with tab_graph:
    components.html(graph_html(t, height=700), height=780, scrolling=False)
    names = {n.address: f"{n.label or n.inferred_label or 'unlabelled'} · {_short(n.address)} · hop {n.hop}"
             for n in sorted(t.nodes.values(), key=lambda n: (n.hop, -float(n.traced_value_in)))}
    pick = st.selectbox("Inspect a wallet", list(names), format_func=names.get, index=None,
                        placeholder="Choose a wallet from the graph")
    if pick:
        n = t.nodes[pick]
        kind = node_kind(t, n)
        st.markdown(_pill(kind, kind.replace("_", " ")) + f'<span class="tx-addr">{n.address}</span>',
                    unsafe_allow_html=True)
        c1, c2, c3 = st.columns(3)
        c1.markdown(f"**Traced in**  \n{_coins(n.traced_received)}  \n~{_usd(n.traced_value_in)}")
        c2.markdown(f"**Observed in**  \n{_coins(n.received)}  \n~{_usd(n.received_usd_approx)}")
        c3.markdown(f"**Still sitting**  \n{_coins(n.traced_unspent) if n.traced_unspent else '-'}")
        if n.terminal_reason:
            st.caption(t.explain(n.terminal_reason))
        rel = [r.statement for r in t.relations if pick in (r.subject, r.other) and r.notable]
        inf = [i.statement for i in t.inferences if i.subject == pick]
        for r in rel:
            st.markdown(f"🔗 {r}")
        for i in inf:
            st.markdown(f"💡 *Inference, not proof:* {i}")
        st.markdown(_addr_link(pick, "Open on Etherscan"))

# ----------------------------------------------------------------------------- end points

with tab_ends:
    total = float(t.stats["traced_out_of_sources"]) or 0
    st.caption("**Traced** is the amount of the traced coins that arrived (followed asset by asset, first in, first "
               "out, converted only at swaps). **Observed** is every transfer on the traced paths, as evidence.")
    for i, n in enumerate(t.destinations, 1):
        kind = node_kind(t, n)
        name = n.label or n.inferred_label or "Unlabelled wallet"
        with st.container(border=True):
            top_row = st.columns([3, 2, 2, 1])
            top_row[0].markdown(f"**{i}. {name}**  " + _pill(kind, kind.replace("_", " ")), unsafe_allow_html=True)
            top_row[0].markdown(f'<span class="tx-addr">{n.address}</span>', unsafe_allow_html=True)
            top_row[1].markdown(f"**Traced**  \n{_coins(n.traced_received, 2)}  \n~{_usd(n.traced_value_in)}")
            top_row[2].markdown(f"**Observed**  \n{_coins(n.received, 2)}  \n~{_usd(n.received_usd_approx)}")
            share = float(n.traced_value_in) / total if total else 0
            top_row[3].metric("Share", "<1%" if 0 < share < 0.005 else f"{share:.0%}", label_visibility="visible")
            st.markdown(f'<span class="tx-why">Hop {n.hop}. {t.explain(n.terminal_reason)}</span>',
                        unsafe_allow_html=True)
            paths = service.find_paths(t, n.address, k=2)
            if paths:
                with st.expander("Path and evidence"):
                    for p in paths:
                        st.markdown(" → ".join(_addr_link(w) for w in p["wallets"]))
                        for stp in p["steps"]:
                            ev = " ".join(f"[tx]({u})" for u in stp["evidence"][:3])
                            st.markdown(f"- {_short(stp['from'])} → {_short(stp['to'])}: "
                                        f"{float(stp['traced_amount']):,.4f} {stp['asset']} traced "
                                        f"({stp['transfers']} transfer{'s' if stp['transfers'] != 1 else ''}) {ev}")
    for note in summary["reading_the_numbers"]:
        st.info(note)

    if t.unspent:
        st.subheader("Funds still sitting")
        for n in t.unspent:
            st.markdown(f"- {_addr_link(n.address, n.address)} (hop {n.hop}): {_coins(n.traced_unspent)} "
                        f"(~{_usd(n.traced_value_unspent)})")
    if t.swaps:
        st.subheader("Swaps")
        st.dataframe(pd.DataFrame([{
            "wallet": s.wallet, "date": s.block_time.date(),
            "sold": ", ".join(f"{float(x['amount']):,.4f} {x['asset_symbol']}" for x in s.sold),
            "bought": ", ".join(f"{float(x['amount']):,.4f} {x['asset_symbol']}" for x in s.bought),
            "evidence": s.evidence_url} for s in t.swaps]),
            hide_index=True, use_container_width=True,
            column_config={"evidence": st.column_config.LinkColumn("evidence", display_text="tx")})
    notable = [r for r in t.relations if r.notable]
    if notable:
        st.subheader("On-chain relations (observed)")
        for r in notable:
            st.markdown(f"- {r.statement}")
    st.subheader("Inferences (not proof)")
    st.caption("Judgements drawn from the observed facts. Each is a lead to verify, not a conclusion.")
    if t.inferences:
        for inf in t.inferences:
            color = "orange" if inf.confidence == "medium" else "gray"
            basis = " ".join(f"[tx]({ETHERSCAN}/tx/{h})" for h in inf.basis[:2] if h.startswith("0x"))
            st.markdown(f"- :{color}[**{inf.confidence}**] {inf.statement} {basis}")
    else:
        st.markdown("None.")
    if t.unpriced:
        st.subheader("Not followed: unpriced tokens")
        for u in t.unpriced:
            st.markdown(f"- {float(u['amount']):,.4f} {u['asset_symbol']} ({u['asset_address']})")

# ----------------------------------------------------------------------------- timeline

with tab_time:
    rows = t.timeline
    if rows:
        df = pd.DataFrame([{"time (UTC)": r["block_time"], "hop": r["hop"], "from": r["from_address"],
                            "to": r["to_address"], "amount": float(r["amount"]), "asset": r["asset_symbol"],
                            "usd that day": float(r["usd_value_approx"] or 0), "evidence": r["evidence_url"]}
                           for r in rows])
        st.dataframe(df, hide_index=True, use_container_width=True, height=560, column_config={
            "evidence": st.column_config.LinkColumn("evidence", display_text="tx"),
            "amount": st.column_config.NumberColumn(format="%.4f"),
            "usd that day": st.column_config.NumberColumn(format="$%.0f")})
        st.download_button("Download timeline (CSV)", df.to_csv(index=False), "tracex_timeline.csv", "text/csv")
    else:
        st.write("No transfers in this trace.")

# ----------------------------------------------------------------------------- report

with tab_report:
    md = to_markdown(report)
    c1, c2 = st.columns(2)
    c1.download_button("Download report (Markdown)", md, "tracex_report.md", "text/markdown",
                       use_container_width=True)
    c2.download_button("Download report data (JSON)", json.dumps(report, indent=2), "tracex_report.json",
                       "application/json", use_container_width=True)
    with st.container(border=True):
        st.markdown(md)

# ----------------------------------------------------------------------------- wallet lookup

with tab_wallet:
    addr = st.text_input("Wallet address", placeholder="0x...", key="lookup")
    if addr:
        try:
            settings = get_settings()
            with connect(settings.database_url) as conn:
                h = service.wallet_history(conn, settings, addr, 100, None, _ingest_allowed())
                c = service.wallet_counterparties(conn, settings, addr, "both", 15, _ingest_allowed())
        except service.TraceXError as exc:
            st.error(str(exc))
        else:
            label = h["label"]
            st.markdown(f"**{label['label'] if label else 'Unlabelled wallet'}** · " + _addr_link(h["address"], h["address"]))
            s = h["summary"] or {}
            cols = st.columns(4)
            cols[0].metric("Transfers in / out", f"{s.get('transfers_in', 0):,} / {s.get('transfers_out', 0):,}")
            cols[1].metric("First seen", str(s.get("first_seen") or "-")[:10])
            cols[2].metric("Last seen", str(s.get("last_seen") or "-")[:10])
            cols[3].metric("Counterparties", f"{s.get('counterparties', 0):,}")
            st.markdown("**Top counterparties**")
            st.dataframe(pd.DataFrame(service.jsonable(c["counterparties"])), hide_index=True,
                         use_container_width=True)
            st.markdown("**Recent transfers**")
            st.dataframe(pd.DataFrame([{
                "time": r["block_time"], "direction": r["direction"],
                "counterparty": r["to_address"] if r["direction"] == "out" else r["from_address"],
                "label": (r["to_label"] if r["direction"] == "out" else r["from_label"]) or "",
                "amount": float(r["amount"]), "asset": r["asset_symbol"],
                "usd": float(r["usd_value_approx"] or 0), "evidence": r["evidence_url"]} for r in h["transfers"]]),
                hide_index=True, use_container_width=True,
                column_config={"evidence": st.column_config.LinkColumn("evidence", display_text="tx")})

st.divider()
st.caption("TraceX traces addresses, not people. Observed facts link to on-chain transactions; inferences are "
           "investigative leads, not proof. Data: Etherscan and Blockscout. Labels: Dune Spellbook and a "
           "hand-checked list. Prices: DefiLlama.")
