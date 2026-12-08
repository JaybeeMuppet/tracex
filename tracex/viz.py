"""Turn a trace into an interactive, TRM-style flow graph (vis-network, rendered in the browser).

Money flows left to right: the starting wallets on the left, each hop one column
further right, end points on the right. Colours say what a wallet is (theft
wallet, exchange, bridge, mixer, likely deposit address, unlabelled), edge width
says how much traced value moved, and edge labels give the coins and the date.
"""

from __future__ import annotations

import html
import json
import math
from collections import defaultdict

from pathlib import Path

from tracex.engine.trace import TraceResult

# vis-network 9.1.9 (Apache-2.0 OR MIT) is bundled so the graph also draws offline or behind a
# network that blocks CDNs, which matters for a live demo.
VIS_JS = Path(__file__).with_name("static") / "vis-network.min.js"
VIS_CDN = "https://cdn.jsdelivr.net/npm/vis-network@9.1.9/standalone/umd/vis-network.min.js"


def _vis_script() -> str:
    if VIS_JS.exists():
        return "<script>" + VIS_JS.read_text(encoding="utf-8").replace("</script", "<\\/script") + "</script>"
    return f'<script src="{VIS_CDN}"></script>'

COLORS = {
    "source": "#e5484d",      # starting (theft) wallets
    "exchange": "#3e63dd",
    "bridge": "#8e4ec6",
    "mixer": "#f76b15",
    "dex": "#6e6e6e",
    "service": "#6e6e6e",
    "deposit": "#12a594",     # likely deposit address (inferred)
    "likely_service": "#a18072",
    "holding": "#ffc53d",     # traced funds still sitting here
    "wallet": "#4a4f57",      # unlabelled intermediate wallet
}
LEGEND = [
    ("source", "Starting wallet"), ("exchange", "Exchange"), ("bridge", "Bridge"), ("mixer", "Mixer"),
    ("deposit", "Likely deposit address (inferred)"), ("holding", "Funds still sitting"),
    ("likely_service", "Likely service (very busy)"), ("wallet", "Unlabelled wallet"),
]


def _short(a: str) -> str:
    return f"{a[:6]}…{a[-4:]}"


def _coins(d: dict, places: int = 2) -> str:
    return ", ".join(f"{float(v):,.{places}f} {k}" for k, v in d.items() if v)


def node_kind(t: TraceResult, n) -> str:
    if n.role == "source":
        return "source"
    if n.category in COLORS:
        return n.category
    if n.inferred_label and "deposit" in n.inferred_label:
        return "deposit"
    if n.terminal_reason == "high_activity":
        return "likely_service"
    # "Holding" only when most of what it received stayed: a pass-through wallet that kept
    # 1 ETH of 240 is not where the funds are.
    if n.traced_value_unspent and n.traced_value_in and n.traced_value_unspent > n.traced_value_in / 2:
        return "holding"
    if n.role == "destination" and n.terminal_reason == "dormant":
        return "holding"
    return "wallet"


def graph_data(t: TraceResult) -> dict:
    """Nodes and edges for vis-network, with levels so the flow reads left to right."""
    forward = t.direction == "forward"
    max_hop = max((n.hop for n in t.nodes.values()), default=0)
    nodes = []
    for n in t.nodes.values():
        kind = node_kind(t, n)
        name = n.label or n.inferred_label or ""
        tooltip = [n.address, name or "unlabelled", f"hop {n.hop}"]
        if n.traced_received:
            tooltip.append("traced in: " + _coins(n.traced_received, 4))
        if n.traced_unspent:
            tooltip.append("still sitting: " + _coins(n.traced_unspent, 4))
        if n.terminal_reason:
            tooltip.append(t.explain(n.terminal_reason) or "")
        if n.safe:
            tooltip.append(f"Safe multisig, {len(n.safe['owners'])} owners")
        label = _short(n.address) if not name else f"{name}\n{_short(n.address)}"
        if n.role == "source":
            label = f"Starting wallet\n{_short(n.address)}"
        nodes.append({
            "id": n.address, "label": label, "title": "\n".join(tooltip),
            "level": n.hop if forward else max_hop - n.hop, "kind": kind,
            "color": {"background": COLORS[kind], "border": "#ffffff" if n.role == "destination" else COLORS[kind],
                      "highlight": {"background": COLORS[kind], "border": "#ffffff"}},
            "borderWidth": 3 if n.role == "destination" else 1,
            "shapeProperties": {"borderDashes": [6, 4] if kind == "deposit" else False},
            "size": 16 + min(22, 4 * math.log10(1 + float(n.traced_value_in or 0) / 1_000)),
            "address": n.address, "name": name, "hop": n.hop,
        })
    by_pair: dict[tuple, list] = defaultdict(list)
    for e in t.edges:
        by_pair[(e.from_address, e.to_address)].append(e)
    edges = []
    for (a, b), es in by_pair.items():
        traced = defaultdict(float)
        for e in es:
            traced[e.asset_symbol] += float(e.traced_amount)
        usd = sum(float(e.traced_value) for e in es)
        first = min(e.first_time for e in es if e.first_time)
        count = sum(e.transfer_count for e in es)
        coins = ", ".join(f"{v:,.2f} {k}" for k, v in traced.items() if v)
        edges.append({
            "from": a, "to": b, "arrows": "to",
            "label": f"{coins}\n{first:%d %b %Y}",
            "title": f"{coins} traced (~${usd:,.0f})\n{count} transfer(s), first {first:%Y-%m-%d %H:%M} UTC",
            "width": 1 + min(9, 1.6 * math.log10(1 + usd / 1_000)),
            "usd": usd,
        })
    return {"nodes": nodes, "edges": edges}


def graph_html(t: TraceResult, height: int = 640) -> str:
    """A self-contained HTML page with the interactive graph (vis-network from a CDN)."""
    data = json.dumps(graph_data(t)).replace("</", "<\\/")
    legend = "".join(
        f'<span class="item"><span class="dot" style="background:{COLORS[k]}"></span>{html.escape(v)}</span>'
        for k, v in LEGEND)
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8">
{_vis_script()}
<style>
  body {{ margin:0; background:#111214; font-family: Inter, system-ui, sans-serif; color:#d6d7da; }}
  #graph {{ width:100%; height:{height}px; border:1px solid #26282c; border-radius:10px; background:#111214; }}
  .legend {{ display:flex; flex-wrap:wrap; gap:14px; padding:8px 4px 0; font-size:12px; color:#a0a3a8; }}
  .item {{ display:flex; align-items:center; gap:6px; }}
  .dot {{ width:11px; height:11px; border-radius:50%; display:inline-block; }}
  .hint {{ font-size:12px; color:#7c7f85; padding:4px; }}
</style></head>
<body>
<div id="graph"></div>
<div class="legend">{legend}</div>
<div class="hint">Drag to pan, scroll to zoom, hover a wallet or an arrow for details. Arrow width shows how much traced value moved.</div>
<script>
const data = {data};
const nodes = new vis.DataSet(data.nodes.map(n => ({{...n, shape: "dot",
  font: {{color: "#e8e9eb", size: 15, face: "Inter, system-ui", multi: false, strokeWidth: 3, strokeColor: "#111214"}}}})));
const edges = new vis.DataSet(data.edges.map(e => ({{...e,
  color: {{color: "#5b6170", highlight: "#e8e9eb", opacity: 0.9}},
  font: {{color: "#b4b7bd", size: 12, face: "Inter, system-ui", strokeWidth: 3, strokeColor: "#111214", align: "middle"}},
  smooth: {{type: "cubicBezier", forceDirection: "horizontal", roundness: 0.45}}}})));
new vis.Network(document.getElementById("graph"), {{nodes, edges}}, {{
  layout: {{hierarchical: {{direction: "LR", sortMethod: "directed", levelSeparation: 320, nodeSpacing: 125,
                             treeSpacing: 140, shakeTowards: "roots"}}}},
  physics: false,
  interaction: {{hover: true, tooltipDelay: 120, navigationButtons: true, keyboard: true}},
  edges: {{arrows: {{to: {{scaleFactor: 0.6}}}}}},
}});
</script></body></html>"""


def neighbourhood_html(g, seed: str, height: int = 560) -> str:
    """A wallet and the wallets around it, as a force-directed graph (like Arkham's visualizer)."""
    nodes = []
    for n, d in g.nodes(data=True):
        kind = "source" if n == seed else (d.get("category") if d.get("category") in COLORS else "wallet")
        usd = sum(x["usd"] for _, _, x in g.in_edges(n, data=True)) + \
            sum(x["usd"] for _, _, x in g.out_edges(n, data=True))
        name = d.get("label") or ""
        nodes.append({"id": n, "label": (f"{name}\n" if name else "") + _short(n),
                      "title": f"{n}\n{name or 'unlabelled'}\n~${usd:,.0f} moved with its neighbours",
                      "color": {"background": COLORS[kind], "border": "#ffffff" if n == seed else COLORS[kind]},
                      "borderWidth": 3 if n == seed else 1,
                      "size": 14 + min(22, 4 * math.log10(1 + usd / 1_000))})
    edges = [{"from": u, "to": v, "arrows": "to",
              "title": f"{d['transfers']} transfer(s), ~${d['usd']:,.0f}",
              "width": 1 + min(8, 1.5 * math.log10(1 + d["usd"] / 1_000))} for u, v, d in g.edges(data=True)]
    data = json.dumps({"nodes": nodes, "edges": edges}).replace("</", "<\\/")
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8">{_vis_script()}
<style>body{{margin:0;background:#111214}} #g{{width:100%;height:{height}px;border:1px solid #26282c;border-radius:10px}}</style>
</head><body><div id="g"></div><script>
const data = {data};
new vis.Network(document.getElementById("g"), {{
  nodes: new vis.DataSet(data.nodes.map(n => ({{...n, shape: "dot",
    font: {{color: "#e8e9eb", size: 14, strokeWidth: 3, strokeColor: "#111214"}}}}))),
  edges: new vis.DataSet(data.edges.map(e => ({{...e, color: {{color: "#5b6170", highlight: "#e8e9eb"}},
    smooth: {{type: "continuous"}}}})))}}, {{
  physics: {{barnesHut: {{gravitationalConstant: -9000, springLength: 170}}, stabilization: {{iterations: 300}}}},
  interaction: {{hover: true, tooltipDelay: 120, navigationButtons: true}},
  edges: {{arrows: {{to: {{scaleFactor: 0.6}}}}}}
}});
</script></body></html>"""
