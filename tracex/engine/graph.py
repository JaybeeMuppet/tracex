"""Graph analytics over wallets (nodes) and transfers (edges), with NetworkX.

Two graphs:
* the trace graph: exactly the edges a trace followed (trace_to_graph)
* a neighbourhood graph: every transfer around one or more wallets, built
  from fct_transfers (neighbourhood_graph), for "who is connected to whom"

Why NetworkX instead of a graph database: investigations here are bounded (a
few hops, a few hundred wallets), so an in-memory graph built on demand from
Postgres is fast and avoids running and syncing a second database.
"""

from __future__ import annotations

from decimal import Decimal

import networkx as nx
import psycopg

from tracex.config import normalize_address
from tracex.engine.trace import TraceResult


def trace_to_graph(trace: TraceResult) -> nx.DiGraph:
    g = nx.DiGraph()
    for n in trace.nodes.values():
        g.add_node(n.address, hop=n.hop, label=n.label, category=n.category, role=n.role,
                   inferred_label=n.inferred_label, received_usd=float(n.received_usd_approx),
                   traced_value=float(n.traced_value_in))
    for e in trace.edges:
        if g.has_edge(e.from_address, e.to_address):
            d = g[e.from_address][e.to_address]
            d["usd"] += float(e.usd_value_approx)
            d["traced"] += float(e.traced_value)
            d["transfers"] += e.transfer_count
            d["assets"].append(e.asset_symbol)
        else:
            g.add_edge(e.from_address, e.to_address, usd=float(e.usd_value_approx),
                       traced=float(e.traced_value), transfers=e.transfer_count, assets=[e.asset_symbol], hop=e.hop)
    return g


def neighbourhood_graph(conn: psycopg.Connection, addresses: list[str] | str, depth: int = 1,
                        per_node: int = 15) -> nx.DiGraph:
    """Transfers around the given wallets, up to `depth` steps in either direction.

    Each wallet keeps only its `per_node` biggest counterparties, so exchange-sized
    wallets cannot blow the graph up. Only data already ingested is used.
    """
    if isinstance(addresses, str):
        addresses = [addresses]
    seeds = [normalize_address(a) for a in addresses]
    g = nx.DiGraph()
    frontier, seen = list(seeds), set(seeds)
    for _ in range(max(1, min(depth, 3))):
        nxt = []
        for addr in frontier:
            rows = conn.execute("""
                SELECT from_address, to_address, coalesce(sum(usd_value_approx), 0) AS usd, count(*) AS n,
                       max(from_label) AS from_label, max(to_label) AS to_label,
                       max(from_category) AS from_category, max(to_category) AS to_category
                FROM fct_transfers
                WHERE (from_address = %(a)s OR to_address = %(a)s) AND NOT is_spam_suspect
                GROUP BY from_address, to_address
                ORDER BY usd DESC, n DESC
                LIMIT %(k)s
            """, {"a": addr, "k": per_node}).fetchall()
            for frm, to, usd, n, fl, tl, fc, tc in rows:
                g.add_node(frm, label=fl, category=fc)
                g.add_node(to, label=tl, category=tc)
                g.add_edge(frm, to, usd=float(usd or Decimal(0)), transfers=n)
                other = to if frm == addr else frm
                if other not in seen and not (fc if other == frm else tc):
                    seen.add(other)
                    nxt.append(other)
        frontier = nxt
    for s in seeds:
        if s in g:
            g.nodes[s]["seed"] = True
    return g


def find_path(g: nx.DiGraph, source: str, target: str) -> list[str] | None:
    """Shortest directed fund path between two wallets in a graph, or None."""
    try:
        return nx.shortest_path(g, normalize_address(source), normalize_address(target))
    except (nx.NetworkXNoPath, nx.NodeNotFound):
        return None


def connected_wallets(g: nx.DiGraph, address: str) -> list[str]:
    """Every wallet linked to this one by any chain of transfers in the graph (either direction)."""
    address = normalize_address(address)
    if address not in g:
        return []
    return sorted(nx.node_connected_component(g.to_undirected(), address) - {address})


def hubs(g: nx.DiGraph, k: int = 10) -> list[dict]:
    """Most connected wallets: many distinct counterparties and the most value through them."""
    rows = []
    for node in g.nodes:
        usd = sum(d["usd"] for _, _, d in g.in_edges(node, data=True)) + \
              sum(d["usd"] for _, _, d in g.out_edges(node, data=True))
        rows.append({"address": node, "label": g.nodes[node].get("label"),
                     "counterparties": g.in_degree(node) + g.out_degree(node), "usd_through_approx": round(usd, 2)})
    return sorted(rows, key=lambda r: (r["counterparties"], r["usd_through_approx"]), reverse=True)[:k]


def frequent_pairs(g: nx.DiGraph, k: int = 10) -> list[dict]:
    """Address pairs that transact most often."""
    rows = [{"from_address": u, "to_address": v, "transfers": d["transfers"], "usd_approx": round(d["usd"], 2)}
            for u, v, d in g.edges(data=True)]
    return sorted(rows, key=lambda r: (r["transfers"], r["usd_approx"]), reverse=True)[:k]


def key_intermediaries(g: nx.DiGraph, k: int = 10, exclude: set | None = None) -> list[dict]:
    """Wallets that sit on the most fund paths (betweenness centrality): the choke points
    funds had to pass through. Starting wallets and labelled services are left out."""
    if g.number_of_nodes() < 3:
        return []
    exclude = exclude or set()
    scores = nx.betweenness_centrality(g, normalized=True)
    rows = [{"address": n, "label": g.nodes[n].get("label") or g.nodes[n].get("inferred_label"),
             "score": round(s, 4), "counterparties": g.in_degree(n) + g.out_degree(n)}
            for n, s in scores.items()
            if s > 0 and n not in exclude and not g.nodes[n].get("category")]
    return sorted(rows, key=lambda r: r["score"], reverse=True)[:k]


def analyze(g: nx.DiGraph, seeds: list[str], k: int = 10) -> dict:
    """Graph analytics in one call: size, connected groups, key intermediaries, hubs and
    the address pairs that transact most often."""
    seeds = [normalize_address(s) for s in seeds]
    components = sorted(nx.connected_components(g.to_undirected()), key=len, reverse=True) if len(g) else []
    return {
        "wallets": g.number_of_nodes(),
        "links": g.number_of_edges(),
        "connected_groups": len(components),
        "largest_group": len(components[0]) if components else 0,
        "connected_to_start": {s: len(connected_wallets(g, s)) for s in seeds if s in g},
        "key_intermediaries": key_intermediaries(g, k, exclude=set(seeds)),
        "hubs": hubs(g, k),
        "frequent_pairs": frequent_pairs(g, k),
    }
