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
from tracex.viz import COLORS, graph_html, neighbourhood_html, node_kind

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


VIEWS = ["Investigate funds", "Wallet profile"]


def open_profile(address: str):
    """Callback: show a wallet's profile (runs before widgets are drawn)."""
    st.session_state["view"] = VIEWS[1]
    st.session_state["profile_address"] = address


def trace_from(address: str, direction: str):
    """Callback: start a trace from a wallet's profile."""
    st.session_state["view"] = VIEWS[0]
    st.session_state["addresses"] = address
    st.session_state["direction"] = "Where did the money go?" if direction == "forward" else "Where did it come from?"
    st.session_state["run"] = {"addresses": (address,), "direction": direction, "hops": st.session_state.get("hops", 5),
                               "top": 5, "min_usd": 100.0, "value_date": None, "stop_at": (), "refresh": True}


@st.cache_data(ttl=600, show_spinner=False)
def load_profile(address: str):
    settings = get_settings()
    with connect(settings.database_url) as conn:
        migrate(conn)
        profile = service.wallet_profile(conn, settings, address, ingest=_ingest_allowed())
        g, analytics = service.wallet_graph_analytics(conn, profile["address"], depth=2)
    return profile, g, analytics


def load_demo():
    st.session_state["addresses"] = DEMO["addresses"]
    st.session_state["hops"] = DEMO["hops"]
    st.session_state["use_date"] = True
    st.session_state["value_date"] = DEMO["value_date"]
    st.session_state["direction"] = "Where did the money go?"
    st.session_state["title"] = DEMO["title"]
    st.session_state["view"] = VIEWS[0]


# Shareable links: ?wallets=0x..,0x..&hops=6&direction=backward&value_date=2024-06-17&stop_at=0x..&run=1
qp = st.query_params
if "view" not in st.session_state and qp.get("wallet"):
    st.session_state["view"] = VIEWS[1]
    st.session_state["profile_address"] = qp["wallet"]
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
    st.radio("View", VIEWS, key="view", horizontal=True, label_visibility="collapsed")
    st.button("Load the demo case", on_click=load_demo, use_container_width=True,
              help="A public June 2024 home-invasion theft (about $4.4M)")
    submitted = False
    if st.session_state.get("view", VIEWS[0]) == VIEWS[1]:
        with st.form("profile"):
            st.text_input("Wallet address", key="profile_address", placeholder="0x...")
            st.form_submit_button("Open profile", type="primary", use_container_width=True)
    else:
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


# ----------------------------------------------------------------------------- wallet profile view

def _fmt_day(v) -> str:
    return str(v)[:10] if v else "-"


def profile_view(address: str):
    st.title("Wallet profile")
    if not address:
        st.markdown('<div class="tx-sub">Paste any Ethereum address in the sidebar to see its holdings, balance '
                    'history, top counterparties, transfers, swaps and contract calls, like a wallet page on Arkham '
                    'or Etherscan, and start a trace from it.</div>', unsafe_allow_html=True)
        st.info("Try the Safe from the demo case: 0xd4c6f5d9e3eaaa58f9fb4d8e4b3c2d17fcf718a0")
        st.stop()
    try:
        with st.spinner("Loading the wallet. A wallet seen for the first time is fetched from Etherscan first..."):
            p, g, analytics = load_profile(address.strip())
    except service.TraceXError as exc:
        st.error(str(exc))
        st.stop()
    except Exception as exc:
        log.exception("Profile failed")
        st.error(f"Could not load this wallet ({type(exc).__name__}). Try again in a minute.")
        st.stop()

    a = p["address"]
    label = p["label"]
    pills = []
    if label:
        pills.append(_pill(label.get("category") or "wallet", label["label"]))
    if p["safe"]:
        k, n = p["safe"].get("threshold"), len(p["safe"]["owners"])
        pills.append(_pill("bridge", f"Safe multisig {k} of {n}" if k else f"Safe multisig, {n} owners"))
    pills.append(_pill("deposit" if p["history_complete"] else "holding",
                       "full history" if p["history_complete"] else "partial history (very busy wallet)"))
    st.markdown(f"### {label['label'] if label else 'Unlabelled wallet'}")
    st.markdown(f'<span class="tx-addr">{a}</span> &nbsp; ' + " ".join(pills), unsafe_allow_html=True)
    st.markdown(_addr_link(a, "Open on Etherscan"))

    s_ = p["summary"] or {}
    holdings_usd = sum(float(h["usd_value"]) for h in p["holdings"] if h["usd_value"] and h["usd_value"] > 0)
    m = st.columns(6)
    m[0].metric("Holdings now", _usd(holdings_usd))
    m[1].metric("Received", _usd(s_.get("usd_in_approx")))
    m[2].metric("Sent", _usd(s_.get("usd_out_approx")))
    m[3].metric("Transfers in / out", f"{s_.get('transfers_in', 0):,} / {s_.get('transfers_out', 0):,}")
    m[4].metric("First seen", _fmt_day(s_.get("first_seen")))
    m[5].metric("Last seen", _fmt_day(s_.get("last_seen")))

    b1, b2, _ = st.columns([1, 1, 2])
    b1.button("Trace where its money went", on_click=trace_from, args=(a, "forward"), use_container_width=True)
    b2.button("Trace where its money came from", on_click=trace_from, args=(a, "backward"),
              use_container_width=True)

    left, right = st.columns([2, 3])
    with left:
        st.markdown("**Portfolio**")
        if p["holdings"]:
            st.dataframe(pd.DataFrame([{
                "asset": h["asset_symbol"], "amount": float(h["amount"]),
                "price": float(h["usd_price"]) if h["usd_price"] is not None else None,
                "value": float(h["usd_value"]) if h["usd_value"] is not None else None} for h in p["holdings"]]),
                hide_index=True, use_container_width=True, column_config={
                    "amount": st.column_config.NumberColumn(format="%.4f"),
                    "price": st.column_config.NumberColumn(format="dollar"),
                    "value": st.column_config.NumberColumn(format="dollar")})
        else:
            st.write("Empty: everything it received has moved on.")
        if any(h["amount"] < 0 for h in p["holdings"]):
            st.caption("⚠️ A negative amount means part of this wallet's history is missing from the data "
                       "(for example a very busy wallet, or funds from a source TraceX does not ingest).")
        chk = p["eth_balance_check"]
        if chk:
            if chk["matches"]:
                st.caption(f"✅ ETH matches the live on-chain balance ({float(chk['eth_onchain']):,.6f} ETH).")
            else:
                st.caption(f"⚠️ ETH from history {float(chk['eth_from_history']):,.6f} vs on-chain "
                           f"{float(chk['eth_onchain']):,.6f}: some history may be missing.")
        st.caption(p["holdings_note"])
    with right:
        st.markdown("**Balance history (USD)**")
        if p["balance_history"]:
            df = pd.DataFrame(p["balance_history"]).astype({"usd": float})
            df["day"] = pd.to_datetime(df["day"])
            st.area_chart(df, x="day", y="usd", height=280, color="#12a594")
        else:
            st.write("No activity.")

    rels = []
    if p["first_funder"]:
        f = p["first_funder"]
        rels.append(f"First ETH came from {_addr_link(f['funder'], f['funder'])} "
                    f"({f['funder_label'] or 'unlabelled'}) on {str(f['block_time'])[:10]}, "
                    f"{float(f['amount']):,.4f} ETH. [tx]({f['evidence_url']})")
    if p["safe"]:
        rels.append("Safe owners: " + ", ".join(_addr_link(o, o) for o in p["safe"]["owners"]))
    for r in rels:
        st.markdown(f"- {r}")

    t_cp, t_tr, t_sw, t_cc, t_net = st.tabs(["Top counterparties", "Transfers", "Swaps", "Contract calls",
                                             "Connections"])
    with t_cp:
        mode = st.radio("Show", ["By entity", "By wallet"], horizontal=True, key="cp_mode")
        flow = st.radio("Flow", ["All", "In", "Out", "Net"], horizontal=True, key="cp_flow")
        if mode == "By entity":
            df = pd.DataFrame([{"entity": e["entity"], "type": e["category"] or "", "wallets": e["wallets"],
                                "transfers": e["transfers"], "in": float(e["usd_in"]), "out": float(e["usd_out"]),
                                "net": float(e["usd_net"])} for e in p["entities"]])
        else:
            df = pd.DataFrame([{"wallet": c["counterparty"], "label": c["label"] or "", "type": c["category"] or "",
                                "transfers": c["transfers"], "in": float(c["usd_in_approx"]),
                                "out": float(c["usd_out_approx"]),
                                "net": float(c["usd_in_approx"] - c["usd_out_approx"]),
                                "assets": ", ".join(c["assets"] or [])} for c in p["counterparties"]])
        if not df.empty:
            sort_col = {"All": None, "In": "in", "Out": "out", "Net": "net"}[flow]
            if sort_col:
                df = df.sort_values(sort_col, ascending=False, key=abs if flow == "Net" else None)
                if flow in ("In", "Out"):
                    df = df[df[sort_col] > 0]
            money = {c: st.column_config.NumberColumn(format="dollar") for c in ("in", "out", "net")}
            st.dataframe(df, hide_index=True, use_container_width=True, height=420, column_config=money)
    with t_tr:
        rows = p["transfers"]
        if rows:
            df = pd.DataFrame([{"time (UTC)": r["block_time"], "direction": r["direction"],
                                "counterparty": r["to_address"] if r["direction"] == "out" else r["from_address"],
                                "label": (r["to_label"] if r["direction"] == "out" else r["from_label"]) or "",
                                "amount": float(r["amount"]), "asset": r["asset_symbol"],
                                "usd that day": float(r["usd_value_approx"]) if r["usd_value_approx"] is not None else None,
                                "evidence": r["evidence_url"]} for r in rows])
            f1, f2, f3 = st.columns(3)
            d = f1.selectbox("Direction", ["All", "in", "out"], key="tr_dir")
            assets = f2.multiselect("Token", sorted(df["asset"].unique()), key="tr_asset")
            min_usd = f3.number_input("Minimum USD", 0, 100_000_000, 0, step=100, key="tr_min")
            view = df
            if d != "All":
                view = view[view["direction"] == d]
            if assets:
                view = view[view["asset"].isin(assets)]
            if min_usd:
                view = view[view["usd that day"].fillna(0) >= min_usd]
            st.caption(f"{len(view):,} of {len(df):,} transfers (spam tokens excluded).")
            st.dataframe(view, hide_index=True, use_container_width=True, height=460, column_config={
                "evidence": st.column_config.LinkColumn("evidence", display_text="tx"),
                "amount": st.column_config.NumberColumn(format="%.4f"),
                "usd that day": st.column_config.NumberColumn(format="dollar")})
            st.download_button("Download transfers (CSV)", view.to_csv(index=False), f"{a}_transfers.csv", "text/csv")
    with t_sw:
        if p["swaps"]:
            st.dataframe(pd.DataFrame([{"time (UTC)": x["block_time"], "sold": ", ".join(x["sold"]),
                                        "bought": ", ".join(x["bought"]), "evidence": x["evidence_url"]}
                                       for x in p["swaps"]]),
                         hide_index=True, use_container_width=True,
                         column_config={"evidence": st.column_config.LinkColumn("evidence", display_text="tx")})
        else:
            st.write("No swaps found.")
    with t_cc:
        st.caption("Transactions this wallet sent that called a contract function or deployed a contract, "
                   "including calls that moved no value (approvals, Safe confirmations, deployments).")
        if p["contract_calls"]:
            st.dataframe(pd.DataFrame([{
                "time (UTC)": c["block_time"], "function": c["function_name"] or c["method_id"] or "",
                "contract": c["created_contract"] or c["contract"],
                "contract label": c["contract_label"] or ("contract created" if c["created_contract"] else ""),
                "ETH sent": float(c["value_eth"] or 0), "failed": c["is_failed"],
                "gas (ETH)": float(c["gas_fee_eth"] or 0), "evidence": c["evidence_url"]}
                for c in p["contract_calls"]]), hide_index=True, use_container_width=True, height=420,
                column_config={"evidence": st.column_config.LinkColumn("evidence", display_text="tx"),
                               "ETH sent": st.column_config.NumberColumn(format="%.4f"),
                               "gas (ETH)": st.column_config.NumberColumn(format="%.6f")})
        else:
            st.write("No contract calls sent by this wallet.")
    with t_net:
        st.caption("This wallet and the wallets around it, two steps out, from data already ingested. "
                   "Each wallet keeps its 15 biggest counterparties; known services are not expanded.")
        components.html(neighbourhood_html(g, a), height=600, scrolling=False)
        c1, c2 = st.columns(2)
        with c1:
            st.markdown("**Key intermediaries** (on the most paths between wallets)")
            if analytics["key_intermediaries"]:
                st.dataframe(pd.DataFrame(analytics["key_intermediaries"]), hide_index=True, use_container_width=True)
            else:
                st.write("None.")
        with c2:
            st.markdown("**Most frequent pairs**")
            st.dataframe(pd.DataFrame(analytics["frequent_pairs"]), hide_index=True, use_container_width=True)
    st.divider()
    st.caption("TraceX traces addresses, not people. Holdings and balances are computed from on-chain transfers; "
               "labels come from public lists and are not proof of identity.")


if st.session_state.get("view", VIEWS[0]) == VIEWS[1]:
    profile_view(st.session_state.get("profile_address", ""))
    st.stop()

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

tab_graph, tab_ends, tab_analytics, tab_time, tab_report = st.tabs(
    ["Flow graph", "End points and evidence" if forward else "Origins and evidence", "Graph analytics",
     "Timeline", "Report"])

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
        c1, c2 = st.columns([1, 3])
        c1.button("Open wallet profile", on_click=open_profile, args=(pick,), use_container_width=True)
        c2.markdown(_addr_link(pick, "Open on Etherscan"))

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
            "usd that day": st.column_config.NumberColumn(format="dollar")})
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

# ----------------------------------------------------------------------------- graph analytics

with tab_analytics:
    ga = service.trace_graph_analytics(t)
    st.caption("Wallets are nodes and transfers are links. These measures show how the funds moved through "
               "the network, which wallets they had to pass through, and which wallets keep dealing with each other.")
    c = st.columns(4)
    c[0].metric("Wallets", ga["wallets"])
    c[1].metric("Links", ga["links"])
    c[2].metric("Connected groups", ga["connected_groups"])
    c[3].metric("Largest group", ga["largest_group"])

    def _named(rows, key="address"):
        return [{**r, key: r[key], "label": r.get("label") or ""} for r in rows]
    left, right = st.columns(2)
    with left:
        st.markdown("**Key intermediaries**  \nWallets on the most fund paths: the choke points.")
        if ga["key_intermediaries"]:
            st.dataframe(pd.DataFrame(_named(ga["key_intermediaries"])), hide_index=True, use_container_width=True)
        else:
            st.write("None.")
        st.markdown("**Wallets shared by several routes**  \nOn the way to two or more end points.")
        if ga["shared_route_wallets"]:
            st.dataframe(pd.DataFrame(_named(ga["shared_route_wallets"])), hide_index=True, use_container_width=True)
        else:
            st.write("None: each end point was reached by its own route.")
    with right:
        st.markdown("**Routes to each end point**")
        st.dataframe(pd.DataFrame([{"end point": r["name"] or r["destination"], "paths": r["paths"],
                                    "shortest hops": r["shortest_hops"]} for r in ga["routes"]]),
                     hide_index=True, use_container_width=True)
        st.markdown("**Hubs**  \nMost counterparties within this trace.")
        st.dataframe(pd.DataFrame(_named(ga["hubs"])), hide_index=True, use_container_width=True)
    st.markdown("**Most frequent pairs**  \nAddress pairs with the most transfers between them.")
    st.dataframe(pd.DataFrame(ga["frequent_pairs"]), hide_index=True, use_container_width=True,
                 column_config={"usd_approx": st.column_config.NumberColumn(format="dollar")})

st.divider()
st.caption("TraceX traces addresses, not people. Observed facts link to on-chain transactions; inferences are "
           "investigative leads, not proof. Data: Etherscan and Blockscout. Labels: Dune Spellbook and a "
           "hand-checked list. Prices: DefiLlama.")
