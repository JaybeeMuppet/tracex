"""Multi-hop fund tracing.

Starting from one or more wallets, follow where the money went, hop by hop:

    hop 0  source wallet(s)
    hop 1  the wallets they sent the most value to
    hop 2  where those wallets sent it next ... up to max_hops

Rules that keep a trace accurate and bounded (the same ones an investigator
applies by hand):

* Time order: from a wallet, only transfers made AFTER the traced funds
  arrived are followed. Money cannot leave before it came in.
* A wallet cannot pass on more traced funds than it received. Each wallet's
  traced inflow is its budget; its outgoing transfers spend that budget in
  time order (first in, first out). Transfers after the budget is spent are
  the wallet's own unrelated activity and are not part of the trace. Source
  wallets have no budget limit: everything they send is traced.
* Follow the value: the traced amounts are grouped by recipient and asset,
  ranked, and only the top `top_n` above `min_usd` are followed. Dust and
  spam tokens are ignored.
* Stop at services: a labelled exchange, mixer, bridge or DEX pools many
  users' funds, so following it further would trace other people's money.
  The trace records it as a destination and stops there.
* Bounded: max_hops and max_wallets cap the size; already-visited wallets are
  not expanded twice, so loops cannot run forever.

Every edge in the result is an OBSERVED on-chain transfer with its
transaction hashes. Anything that is a judgement (a likely deposit address,
two flows meeting) is returned separately as an INFERENCE, with its basis.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Callable

import psycopg

from tracex.config import normalize_address
from tracex.engine import queries

log = logging.getLogger(__name__)

STOP_CATEGORIES = {"exchange", "mixer", "bridge", "dex", "service"}
MAX_TRANSFERS_PER_EDGE = 25

REASONS = {
    "labelled_service": "Funds reached a known service. Tracing stops here because the service pools many users' funds.",
    "dormant": "No outgoing transfers after the funds arrived. The funds appear to remain in this wallet.",
    "below_threshold": "Funds left only in amounts below the tracing threshold.",
    "high_activity": ("Very high transaction volume, typical of an exchange, bridge or other service. "
                      "Not expanded, to avoid tracing other users' funds."),
    "max_hops": "Hop limit reached. Funds may have moved further.",
    "wallet_cap": "Wallet limit for this trace reached. Not expanded.",
    "not_ingested": "This wallet's own history has not been ingested, so its outflows are unknown.",
    "ingest_failed": "Ingesting this wallet's history failed, so its outflows are unknown.",
}


@dataclass
class TraceConfig:
    max_hops: int = 3
    top_n: int = 5
    min_usd: float = 100.0
    asset: str | None = None          # follow one asset (symbol or token address) instead of all priced assets
    since: datetime | None = None     # ignore source outflows before this time
    max_wallets: int = 60


@dataclass
class Transfer:
    tx_hash: str
    block_time: datetime
    amount: Decimal
    usd_value_approx: Decimal | None
    evidence_url: str


@dataclass
class Edge:
    from_address: str
    to_address: str
    hop: int
    asset_symbol: str
    asset_address: str
    amount: Decimal
    usd_value_approx: Decimal
    transfer_count: int
    first_time: datetime
    last_time: datetime
    transfers: list[Transfer]
    traced_value: Decimal = Decimal(0)   # part of these transfers attributed to the traced funds
    evidence: str = "observed"


@dataclass
class Node:
    address: str
    hop: int
    label: str | None = None
    category: str | None = None
    role: str = "intermediate"            # source | intermediate | destination
    terminal_reason: str | None = None
    arrival: datetime | None = None
    received_usd_approx: Decimal = Decimal(0)      # observed value of the traced transfers into it
    received: dict = field(default_factory=dict)   # asset symbol -> amount
    traced_value_in: Decimal = Decimal(0)          # traced funds attributed to it (its budget)
    traced_value_unspent: Decimal | None = None    # traced funds that never left (None for sources)
    reached_from_sources: set = field(default_factory=set)
    expanded: bool = False
    inferred_label: str | None = None


@dataclass
class Inference:
    kind: str
    subject: str
    statement: str
    confidence: str            # low | medium
    basis: list[str]           # transaction hashes it rests on
    evidence: str = "inferred"


@dataclass
class TraceResult:
    sources: list[str]
    config: TraceConfig
    nodes: dict[str, Node]
    edges: list[Edge]
    inferences: list[Inference]
    notes: list[str]
    stats: dict

    @property
    def destinations(self) -> list[Node]:
        dests = [n for n in self.nodes.values() if n.role == "destination"]
        return sorted(dests, key=lambda n: n.traced_value_in, reverse=True)

    @property
    def value_unit(self) -> str:
        return self.config.asset.upper() if self.config.asset else "USD (approx)"

    @property
    def unspent(self) -> list[Node]:
        """Expanded wallets still holding part of the traced funds: the funds sit there."""
        threshold = Decimal(str(self.config.min_usd)) if self.config.asset is None else Decimal(0)
        rows = [n for n in self.nodes.values()
                if n.traced_value_unspent is not None and n.traced_value_unspent > threshold]
        return sorted(rows, key=lambda n: n.traced_value_unspent, reverse=True)

    @property
    def timeline(self) -> list[dict]:
        rows = []
        for e in self.edges:
            for t in e.transfers:
                rows.append({"block_time": t.block_time, "hop": e.hop, "from_address": e.from_address,
                             "to_address": e.to_address, "asset_symbol": e.asset_symbol, "amount": t.amount,
                             "usd_value_approx": t.usd_value_approx, "tx_hash": t.tx_hash,
                             "evidence_url": t.evidence_url, "evidence": "observed"})
        return sorted(rows, key=lambda r: (r["block_time"], r["hop"], r["tx_hash"]))

    def paths_to(self, address: str) -> list[list[str]]:
        """Every traced path from a source to the given address.

        Shortest first; among equal lengths, the path that carried the most
        value first (ranked by its smallest hop, the bottleneck).
        """
        incoming = defaultdict(list)
        hop_usd: dict[tuple, Decimal] = defaultdict(Decimal)
        for e in self.edges:
            incoming[e.to_address].append(e.from_address)
            hop_usd[(e.from_address, e.to_address)] += e.traced_value
        paths, stack = [], [[address]]
        while stack:
            path = stack.pop()
            head = path[0]
            if head in self.sources and len(path) > 1:
                paths.append(path)
                continue
            for prev in incoming.get(head, []):
                if prev not in path and [prev, *path] not in stack:
                    stack.append([prev, *path])

        def bottleneck(p):
            return min(hop_usd[(a, b)] for a, b in zip(p, p[1:]))
        unique = [list(p) for p in dict.fromkeys(tuple(p) for p in paths)]
        return sorted(unique, key=lambda p: (len(p), -bottleneck(p)))

    def to_dict(self) -> dict:
        def clean(v):
            if isinstance(v, Decimal):
                return float(v)
            if isinstance(v, datetime):
                return v.isoformat()
            if isinstance(v, set):
                return sorted(v)
            if isinstance(v, dict):
                return {k: clean(x) for k, x in v.items()}
            if isinstance(v, (list, tuple)):
                return [clean(x) for x in v]
            return v

        nodes = []
        for n in self.nodes.values():
            d = asdict(n)
            d["terminal_explanation"] = REASONS.get(n.terminal_reason) if n.terminal_reason else None
            nodes.append(d)
        return clean({
            "sources": self.sources,
            "config": asdict(self.config),
            "stats": self.stats,
            "value_unit": self.value_unit,
            "destinations": [{"address": n.address, "label": n.label, "category": n.category,
                              "inferred_label": n.inferred_label, "hop": n.hop,
                              "traced_value": n.traced_value_in,
                              "received_usd_approx": n.received_usd_approx, "received": n.received,
                              "reason": n.terminal_reason, "explanation": REASONS.get(n.terminal_reason),
                              "paths": self.paths_to(n.address)[:3]}
                             for n in self.destinations],
            "unspent": [{"address": n.address, "hop": n.hop, "traced_value_unspent": n.traced_value_unspent}
                        for n in self.unspent],
            "nodes": nodes,
            "edges": [asdict(e) for e in self.edges],
            "inferences": [asdict(i) for i in self.inferences],
            "notes": self.notes,
        })


def make_ingester(conn: psycopg.Connection, client, settings, max_rows: int = 5_000) -> Callable[[str], bool]:
    """Ingest a wallet on demand during a trace. Returns True if its history is now complete."""
    from tracex.ingest import ingest_wallet

    def ingest(address: str) -> bool:
        return ingest_wallet(conn, client, settings, address, max_rows=max_rows).complete
    return ingest


def _allocate(outgoing: list[dict], budget: Decimal | None, value_of) -> tuple[list[tuple[dict, Decimal]], Decimal | None]:
    """Spend a wallet's traced budget on its outgoing transfers, in time order (FIFO).

    Returns the transfers that carry traced funds, each with the part attributed
    to the trace, and what is left of the budget. budget=None means unlimited
    (source wallets).
    """
    carried, remaining = [], budget
    for t in outgoing:                      # already ordered by time
        value = value_of(t)
        if value <= 0:
            continue
        take = value if remaining is None else min(value, remaining)
        if take <= 0:
            break
        carried.append((t, take))
        if remaining is not None:
            remaining -= take
    return carried, remaining


def _aggregate(carried: list[tuple[dict, Decimal]]) -> list[Edge]:
    """Group the traced transfers by (recipient, asset)."""
    groups: dict[tuple, list[tuple[dict, Decimal]]] = defaultdict(list)
    for t, take in carried:
        groups[(t["to_address"], t["asset_address"])].append((t, take))
    edges = []
    for (to, asset_address), pairs in groups.items():
        ts = [t for t, _ in pairs]
        usd = sum((t["usd_value_approx"] or Decimal(0)) for t in ts)
        edges.append(Edge(
            from_address="", to_address=to, hop=0, asset_symbol=ts[0]["asset_symbol"], asset_address=asset_address,
            amount=sum(t["amount"] for t in ts), usd_value_approx=usd, transfer_count=len(ts),
            first_time=min(t["block_time"] for t in ts), last_time=max(t["block_time"] for t in ts),
            transfers=[Transfer(t["tx_hash"], t["block_time"], t["amount"], t["usd_value_approx"], t["evidence_url"])
                       for t in ts[:MAX_TRANSFERS_PER_EDGE]],
            traced_value=sum(take for _, take in pairs),
        ))
    return edges


def trace_funds(conn: psycopg.Connection, sources: list[str] | str, config: TraceConfig | None = None,
                ingest: Callable[[str], bool] | None = None) -> TraceResult:
    config = config or TraceConfig()
    if isinstance(sources, str):
        sources = [sources]
    sources = list(dict.fromkeys(normalize_address(s) for s in sources))
    if not 1 <= config.max_hops <= 6:
        raise ValueError("max_hops must be between 1 and 6")
    if not 1 <= config.top_n <= 20:
        raise ValueError("top_n must be between 1 and 20")

    nodes: dict[str, Node] = {}
    edges: list[Edge] = []
    notes: list[str] = []
    ingested_on_demand = 0
    unpriced_skipped = 0

    # Tracing unit: approximate USD across priced assets, or native units of one asset.
    if config.asset is None:
        def value_of(t):
            return t["usd_value_approx"] or Decimal(0)
        threshold = Decimal(str(config.min_usd))
    else:
        def value_of(t):
            return t["amount"]
        threshold = Decimal("0")

    for s in sources:
        nodes[s] = Node(address=s, hop=0, role="source", arrival=config.since, reached_from_sources={s})

    frontier = list(sources)
    for hop in range(config.max_hops):
        next_frontier: list[str] = []
        for address in frontier:
            node = nodes[address]
            if sum(n.expanded for n in nodes.values()) >= config.max_wallets:
                node.terminal_reason = node.terminal_reason or "wallet_cap"
                continue

            if not queries.is_ingested(conn, address):
                if ingest is None:
                    node.terminal_reason = "not_ingested"
                    continue
                try:
                    ingest(address)
                    ingested_on_demand += 1
                except Exception as exc:  # one failing wallet must not kill the whole trace
                    log.warning("Ingest of %s failed: %s", address, exc)
                    node.terminal_reason = "ingest_failed"
                    continue

            # A wallet too active to ingest in full behaves like a service (exchange
            # hot wallet, bridge, contract): expanding it would trace other users' funds.
            state = queries.ingestion_state(conn, address)
            if node.role != "source" and state and not state["complete"]:
                node.terminal_reason = "high_activity"
                continue

            node.expanded = True
            outgoing = queries.outgoing_after(conn, address, node.arrival, config.asset)
            if config.asset is None:
                unpriced_skipped += queries.unpriced_outgoing_count(conn, address, node.arrival)
            budget = None if node.role == "source" else node.traced_value_in
            carried, remaining = _allocate(outgoing, budget, value_of)
            node.traced_value_unspent = remaining
            candidates = sorted(_aggregate(carried), key=lambda e: e.traced_value, reverse=True)
            selected = [e for e in candidates if e.traced_value >= threshold][:config.top_n]

            if not selected:
                node.terminal_reason = "below_threshold" if candidates else "dormant"
                continue

            for e in selected:
                e.from_address, e.hop = address, hop + 1
                edges.append(e)
                target = nodes.get(e.to_address)
                if target is None:
                    target = nodes[e.to_address] = Node(address=e.to_address, hop=hop + 1, arrival=e.first_time)
                    target.label, target.category = None, None
                    if e.to_address not in sources:
                        next_frontier.append(e.to_address)
                else:
                    if target.arrival is None or e.first_time < target.arrival:
                        target.arrival = e.first_time
                target.received_usd_approx += e.usd_value_approx
                target.traced_value_in += e.traced_value
                target.received[e.asset_symbol] = target.received.get(e.asset_symbol, Decimal(0)) + e.amount
                target.reached_from_sources |= node.reached_from_sources

        # Labelled services are destinations, never expanded.
        labels = queries.labels_for(conn, list({*next_frontier, *[e.to_address for e in edges]}))
        for addr, lab in labels.items():
            n = nodes.get(addr)
            if n and n.role != "source":
                n.label, n.category = lab["label"], lab["category"]
                if lab["category"] in STOP_CATEGORIES:
                    n.terminal_reason = "labelled_service"
        frontier = [a for a in dict.fromkeys(next_frontier) if nodes[a].terminal_reason is None]

    for address in frontier:
        nodes[address].terminal_reason = nodes[address].terminal_reason or "max_hops"

    # Source labels too (a source might itself be a known address).
    for addr, lab in queries.labels_for(conn, sources).items():
        nodes[addr].label, nodes[addr].category = lab["label"], lab["category"]

    for n in nodes.values():
        if n.role != "source" and n.terminal_reason:
            n.role = "destination"

    inferences = _infer(nodes, edges, sources)
    if unpriced_skipped:
        notes.append(f"{unpriced_skipped} transfers of unpriced tokens were not followed. "
                     "Pass asset=<symbol or token address> to trace a specific token.")

    stats = {
        "wallets": len(nodes),
        "wallets_expanded": sum(n.expanded for n in nodes.values()),
        "wallets_ingested_on_demand": ingested_on_demand,
        "edges": len(edges),
        "transfers": sum(e.transfer_count for e in edges),
        "value_unit": "USD (approx)" if config.asset is None else config.asset.upper(),
        "traced_out_of_sources": float(sum(e.traced_value for e in edges if e.hop == 1)),
        "destinations": sum(n.role == "destination" for n in nodes.values()),
    }
    return TraceResult(sources=sources, config=config, nodes=nodes, edges=edges,
                       inferences=inferences, notes=notes, stats=stats)


def _infer(nodes: dict[str, Node], edges: list[Edge], sources: list[str]) -> list[Inference]:
    """Judgements drawn from the observed edges. Each states its basis and is never treated as fact."""
    out: list[Inference] = []
    by_from = defaultdict(list)
    for e in edges:
        by_from[e.from_address].append(e)

    # 1. Likely deposit address: an unlabelled wallet that forwarded nearly
    #    everything it sent on to one exchange or one bridge. Exchanges give each
    #    customer a deposit address; cross-chain bridges such as Chainflip open a
    #    one-time deposit address per swap. Both sweep into the service's wallet.
    for addr, outs in by_from.items():
        n = nodes[addr]
        if n.role == "source" or n.label:
            continue
        total = sum(e.traced_value for e in outs)
        if total <= 0:
            continue
        per_service = defaultdict(Decimal)
        for e in outs:
            t = nodes[e.to_address]
            if t.category in ("exchange", "bridge"):
                per_service[(t.label, t.category)] += e.traced_value
        if not per_service:
            continue
        (service, category), amount = max(per_service.items(), key=lambda kv: kv[1])
        share = amount / total
        if share >= Decimal("0.9"):
            basis = [t.tx_hash for e in outs if nodes[e.to_address].label == service for t in e.transfers][:10]
            if category == "exchange":
                n.inferred_label = f"likely {service} deposit address"
                out.append(Inference(
                    kind="likely_exchange_deposit", subject=addr,
                    statement=(f"{addr} forwarded {share:.0%} of the traced value it sent to {service}. "
                               f"This pattern is typical of a {service} deposit address, which would make "
                               f"{service} the party able to identify the account holder. Not proof of ownership."),
                    confidence="medium", basis=basis))
            else:
                n.inferred_label = f"likely {service} deposit address (cross-chain)"
                out.append(Inference(
                    kind="likely_bridge_deposit", subject=addr,
                    statement=(f"{addr} forwarded {share:.0%} of the traced value it sent to {service}, "
                               f"a cross-chain bridge. This pattern is typical of a one-time {service} deposit "
                               f"address, meaning the funds were most likely swapped out of Ethereum. "
                               f"{service}'s records of the swap would show the destination chain and address. "
                               f"Not proof of ownership."),
                    confidence="medium", basis=basis))

    # 2. Unlabelled but very active wallets: probably a service.
    for n in nodes.values():
        if n.terminal_reason == "high_activity" and not n.label:
            n.inferred_label = "likely service (very high activity)"
            basis = [t.tx_hash for e in edges if e.to_address == n.address for t in e.transfers][:10]
            out.append(Inference(
                kind="likely_service", subject=n.address,
                statement=(f"{n.address} has too many transactions to ingest in full, which is typical of an "
                           "exchange hot wallet, bridge or other contract. Treated as a destination. "
                           "Check its identity on Etherscan or with the service before relying on it."),
                confidence="low", basis=basis))

    # 3. Flows from different sources meeting at one wallet. Only the meeting
    #    point itself: wallets further downstream inherit the mix and are not flagged.
    if len(sources) > 1:
        preds = defaultdict(set)
        for e in edges:
            preds[e.to_address].add(e.from_address)
        for n in nodes.values():
            if n.role == "source" or len(n.reached_from_sources) < 2 or n.category in STOP_CATEGORIES:
                continue
            if any(nodes[p].reached_from_sources == n.reached_from_sources for p in preds[n.address]):
                continue   # one predecessor already carried the mix: the flows met upstream
            basis = [t.tx_hash for e in edges if e.to_address == n.address for t in e.transfers][:10]
            out.append(Inference(
                kind="flows_converge", subject=n.address,
                statement=(f"Funds traced from {len(n.reached_from_sources)} source wallets "
                           f"({', '.join(sorted(n.reached_from_sources))}) meet at {n.address}. "
                           "This links the flows, not necessarily their owners."),
                confidence="low", basis=basis))
    return out
