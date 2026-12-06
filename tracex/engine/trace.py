"""Multi-hop fund tracing, forward (where did the money go) and backward
(where did it come from).

Forward, from one or more wallets:

    hop 0  source wallet(s)
    hop 1  the wallets they sent the most value to
    hop 2  where those wallets sent it next ... up to max_hops

Backward is the mirror image: from a wallet, which wallets sent it the money,
and who sent them theirs.

Rules that keep a trace accurate and bounded (the same ones an investigator
applies by hand):

* Time order. Forward, a wallet's transfers only count after the traced funds
  arrived. Backward, only transfers received before the wallet sent the funds.
* A wallet cannot pass on more traced funds than it received. Funds arrive in
  "lots" (when, how much). Forward, each lot is spent on the wallet's later
  outgoing transfers, first in, first out. Backward, the funds a wallet sent
  are explained by its most recent earlier inflows, last in, first out. Each
  transfer can only be attributed once, so nothing is counted twice.
* Funds that come back. If traced funds return to a wallet already visited,
  that wallet gets a new lot and is followed again from that point.
* Swaps are not exits. If a wallet sends one asset and receives another in
  the same transaction (a DEX swap), the funds stay with the wallet in the new
  asset, so the trace carries on instead of stopping at the DEX.
* Follow the value: the traced amounts are grouped by counterparty and asset,
  ranked, and only the top `top_n` above `min_usd` are followed. Dust and spam
  tokens are ignored.
* Stop at services: a labelled exchange, mixer, bridge or DEX pools many
  users' funds, so following it further would trace other people's money.
* Bounded: max_hops and max_wallets cap the size.

Every edge, swap and relation in the result is OBSERVED on-chain, with its
transaction hashes. Anything that is a judgement (a likely deposit address,
two flows meeting, a shared operator) is returned separately as an
INFERENCE, with its basis.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Callable

import psycopg

from tracex.config import normalize_address
from tracex.engine import queries

log = logging.getLogger(__name__)

STOP_CATEGORIES = {"exchange", "mixer", "bridge", "dex", "service"}
FINAL_REASONS = {"labelled_service", "high_activity", "not_ingested", "ingest_failed", "wallet_cap", "case_wallet"}
MAX_TRANSFERS_PER_EDGE = 25
MAX_ENRICH_WALLETS = 40
LOOP_LAYERS = 6        # extra rounds for funds that come back to wallets already followed
MAX_LOTS_PER_ROUND = 2_000
WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"


def canon(asset_address: str) -> str:
    """ETH and WETH are one asset for tracing: wrapping is 1:1 and WETH's wrap and
    unwrap emit no Transfer event, so one side of it is invisible in the data."""
    return "eth" if asset_address in ("eth", WETH) else asset_address

REASONS = {
    "labelled_service": "Funds reached a known service. Tracing stops here because the service pools many users' funds.",
    "dormant": "No outgoing transfers after the funds arrived. The funds appear to remain in this wallet.",
    "below_threshold": "Funds left only in amounts below the tracing threshold.",
    "high_activity": ("Very high transaction volume, typical of an exchange, bridge or other service. "
                      "Not expanded, to avoid tracing other users' funds."),
    "max_hops": "Hop limit reached. Funds may have moved further.",
    "case_wallet": "A wallet already known to be part of this case. Reached here, not followed further.",
    "wallet_cap": "Wallet limit for this trace reached. Not expanded.",
    "not_ingested": "This wallet's own history has not been ingested, so its transfers are unknown.",
    "ingest_failed": "Ingesting this wallet's history failed, so its transfers are unknown.",
}
REASONS_BACKWARD = {
    **REASONS,
    "labelled_service": ("Funds came from a known service, for example an exchange withdrawal. "
                         "The service's records could show who withdrew them."),
    "dormant": "No earlier incoming transfers: this is where the traced funds first appear.",
    "below_threshold": "Funds came in only in amounts below the tracing threshold.",
    "max_hops": "Hop limit reached. Funds may have come from further back.",
}


@dataclass
class TraceConfig:
    max_hops: int = 5
    top_n: int = 5
    min_usd: float = 100.0
    asset: str | None = None          # follow one asset (symbol or token address) instead of all priced assets
    since: datetime | None = None     # forward: ignore source outflows before this time
    until: datetime | None = None     # backward: explain inflows received before this time
    max_wallets: int = 60
    direction: str = "forward"        # forward | backward
    value_date: date | None = None    # value the traced funds at this day's prices (default: when the trace starts)
    stop_at: tuple = ()               # wallets already known to be part of the case: reached, not followed


@dataclass
class Transfer:
    tx_hash: str
    block_time: datetime
    amount: Decimal
    usd_value_approx: Decimal | None
    evidence_url: str
    price_source: str | None = None


@dataclass
class Edge:
    """Money moving from_address -> to_address (always the direction the money moved)."""
    from_address: str
    to_address: str
    hop: int
    asset_symbol: str
    asset_address: str
    amount: Decimal = Decimal(0)
    usd_value_approx: Decimal = Decimal(0)
    transfer_count: int = 0
    first_time: datetime | None = None
    last_time: datetime | None = None
    transfers: list[Transfer] = field(default_factory=list)
    traced_amount: Decimal = Decimal(0)  # amount of the asset attributed to the traced funds
    traced_value: Decimal = Decimal(0)   # that amount in USD at the trace's value date
    evidence: str = "observed"
    seen: dict = field(default_factory=dict, repr=False)   # transfer_id -> True (internal)

    def add(self, t: dict, take: Decimal, take_value: Decimal) -> None:
        self.traced_amount += take
        self.traced_value += take_value
        if t["transfer_id"] in self.seen:
            return                       # same transfer, another lot: observed totals count it once
        self.seen[t["transfer_id"]] = True
        self.amount += t["amount"]
        self.usd_value_approx += t["usd_value_approx"] or Decimal(0)
        self.transfer_count += 1
        self.first_time = min(filter(None, [self.first_time, t["block_time"]]))
        self.last_time = max(filter(None, [self.last_time, t["block_time"]]))
        if len(self.transfers) < MAX_TRANSFERS_PER_EDGE:
            self.transfers.append(Transfer(t["tx_hash"], t["block_time"], t["amount"], t["usd_value_approx"],
                                           t["evidence_url"], t.get("price_source")))


@dataclass
class Node:
    address: str
    hop: int
    label: str | None = None
    category: str | None = None
    role: str = "intermediate"            # source | intermediate | destination
    terminal_reason: str | None = None
    arrival: datetime | None = None       # forward: when traced funds first arrived
    received_usd_approx: Decimal = Decimal(0)      # observed value of the traced transfers into it
    received: dict = field(default_factory=dict)   # asset symbol -> amount
    traced_value_in: Decimal = Decimal(0)          # traced funds attributed to it, USD at the value date
    traced_received: dict = field(default_factory=dict)   # asset symbol -> traced amount received
    traced_value_out: Decimal = Decimal(0)         # part of that budget it passed on
    traced_value_unspent: Decimal | None = None    # traced funds that never left (None if not expanded)
    traced_unspent: dict = field(default_factory=dict)    # asset symbol -> traced amount that never left
    traced_value_unfollowed: Decimal = Decimal(0)  # funds that came back to it at the hop limit
    reached_from_sources: set = field(default_factory=set)
    expanded: bool = False
    produced_edges: bool = False
    inferred_label: str | None = None
    safe: dict | None = None              # {"owners": [...], "threshold": k} if it is a Safe multisig
    first_funder: dict | None = None      # who sent it its first ETH


@dataclass
class Swap:
    wallet: str
    tx_hash: str
    block_time: datetime
    sold: list[dict]          # [{"asset_symbol", "amount", "usd_value_approx"}]
    bought: list[dict]
    evidence_url: str
    evidence: str = "observed"


@dataclass
class Relation:
    kind: str                 # safe_owner | first_funder
    subject: str
    other: str
    statement: str
    basis: list[str]          # tx hashes, or the on-chain call it rests on
    in_trace: bool = False    # the other wallet is part of this trace
    notable: bool = False     # worth showing on its own (not just the traced transfer seen again)
    evidence: str = "observed"


@dataclass
class Inference:
    kind: str
    subject: str
    statement: str
    confidence: str            # low | medium
    basis: list[str]           # transaction hashes it rests on
    evidence: str = "inferred"


@dataclass
class Lot:
    time: datetime | None      # forward: when it arrived; backward: when the wallet sent it on
    amount: Decimal | None     # None = unlimited (the starting wallets)
    srcs: frozenset
    asset: str | None = None   # canonical asset; None = any allowed asset (the starting wallets)
    symbol: str | None = None


@dataclass
class TraceResult:
    sources: list[str]
    config: TraceConfig
    nodes: dict[str, Node]
    edges: list[Edge]
    inferences: list[Inference]
    notes: list[str]
    stats: dict
    swaps: list[Swap] = field(default_factory=list)
    relations: list[Relation] = field(default_factory=list)
    unpriced: list[dict] = field(default_factory=list)   # unpriced tokens the starting wallets moved

    @property
    def direction(self) -> str:
        return self.config.direction

    def explain(self, reason: str | None) -> str | None:
        if not reason:
            return None
        return (REASONS_BACKWARD if self.direction == "backward" else REASONS).get(reason)

    @property
    def destinations(self) -> list[Node]:
        """Forward: where the funds ended up. Backward: where they came from (origins)."""
        dests = [n for n in self.nodes.values() if n.role == "destination"]
        return sorted(dests, key=lambda n: n.traced_value_in, reverse=True)

    @property
    def value_unit(self) -> str:
        return self.config.asset.upper() if self.config.asset else "USD (approx)"

    @property
    def value_date(self):
        return self.stats.get("value_date")

    @property
    def unspent(self) -> list[Node]:
        """Expanded wallets still holding part of the traced funds (forward only)."""
        if self.direction == "backward":
            return []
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
        """Traced paths between the starting wallets and the given address, in money-flow order.

        Forward: [source, ..., address]. Backward: [address, ..., starting wallet].
        Shortest first; among equal lengths, the path that carried the most value
        first (ranked by its smallest hop, the bottleneck).
        """
        hop_value: dict[tuple, Decimal] = defaultdict(Decimal)
        nxt = defaultdict(set)
        for e in self.edges:
            hop_value[(e.from_address, e.to_address)] += e.traced_value
            if self.direction == "backward":
                nxt[e.from_address].add(e.to_address)     # walk with the money towards the subject
            else:
                nxt[e.to_address].add(e.from_address)     # walk against the money back to a source
        paths, stack = [], [[address]]
        while stack:
            path = stack.pop()
            end = path[-1]
            if end in self.sources and len(path) > 1:
                paths.append(path)
                continue
            for step in nxt.get(end, ()):
                if step not in path:
                    stack.append([*path, step])
        if self.direction != "backward":
            paths = [list(reversed(p)) for p in paths]

        def bottleneck(p):
            return min(hop_value[(a, b)] for a, b in zip(p, p[1:]))
        unique = [list(p) for p in dict.fromkeys(tuple(p) for p in paths)]
        return sorted(unique, key=lambda p: (len(p), -bottleneck(p)))

    def to_dict(self) -> dict:
        def clean(v):
            if isinstance(v, Decimal):
                return float(v)
            if isinstance(v, (datetime, date)):
                return v.isoformat()
            if isinstance(v, (set, frozenset)):
                return sorted(v)
            if isinstance(v, dict):
                return {k: clean(x) for k, x in v.items()}
            if isinstance(v, (list, tuple)):
                return [clean(x) for x in v]
            return v

        nodes = []
        for n in self.nodes.values():
            d = asdict(n)
            d["terminal_explanation"] = self.explain(n.terminal_reason)
            nodes.append(d)
        edges = []
        for e in self.edges:
            d = asdict(e)
            d.pop("seen", None)
            edges.append(d)
        return clean({
            "direction": self.direction,
            "sources": self.sources,
            "config": asdict(self.config),
            "stats": self.stats,
            "value_unit": self.value_unit,
            "destinations": [{"address": n.address, "label": n.label, "category": n.category,
                              "inferred_label": n.inferred_label, "hop": n.hop,
                              "traced_value": n.traced_value_in, "traced_received": n.traced_received,
                              "received_usd_approx": n.received_usd_approx, "received": n.received,
                              "reason": n.terminal_reason, "explanation": self.explain(n.terminal_reason),
                              "paths": self.paths_to(n.address)[:3]}
                             for n in self.destinations],
            "unspent": [{"address": n.address, "hop": n.hop, "traced_value_unspent": n.traced_value_unspent,
                         "traced_unspent": n.traced_unspent} for n in self.unspent],
            "unpriced_tokens": self.unpriced,
            "swaps": [asdict(s) for s in self.swaps],
            "relations": [asdict(r) for r in self.relations],
            "nodes": nodes,
            "edges": edges,
            "inferences": [asdict(i) for i in self.inferences],
            "notes": self.notes,
        })


def make_ingester(conn: psycopg.Connection, client, settings, max_rows: int = 5_000) -> Callable[[str], bool]:
    """Ingest a wallet on demand during a trace. Returns True if its history is now complete."""
    from tracex.ingest import ingest_wallet

    def ingest(address: str) -> bool:
        return ingest_wallet(conn, client, settings, address, max_rows=max_rows).complete
    return ingest


# --------------------------------------------------------------------------- engine

def trace_funds(conn: psycopg.Connection, sources: list[str] | str, config: TraceConfig | None = None,
                ingest: Callable[[str], bool] | None = None,
                owners_lookup: Callable[[str], dict | None] | None = None) -> TraceResult:
    """Forward trace: where did the money from these wallets go?"""
    return _run(conn, sources, replace(config or TraceConfig(), direction="forward"), ingest, owners_lookup)


def trace_sources(conn: psycopg.Connection, wallets: list[str] | str, config: TraceConfig | None = None,
                  ingest: Callable[[str], bool] | None = None,
                  owners_lookup: Callable[[str], dict | None] | None = None) -> TraceResult:
    """Backward trace: where did the money in these wallets come from?"""
    return _run(conn, wallets, replace(config or TraceConfig(), direction="backward"), ingest, owners_lookup)


def _matches_asset(t: dict, asset: str) -> bool:
    a = asset.lower()
    return ((t["asset_symbol"] or "").lower() == a or t["asset_address"] == a
            or canon(t["asset_address"]) == canon(a))


class _Wallet:
    """One wallet's transfers, prepared once per trace."""

    def __init__(self, rows: list[dict], forward: bool):
        side, other = ("out", "in") if forward else ("in", "out")
        self.rows = [dict(r, asset=canon(r["asset_address"])) for r in rows]
        other_assets = defaultdict(set)
        self.by_tx = defaultdict(list)
        for r in self.rows:
            self.by_tx[r["tx_hash"]].append(r)
            if r["direction"] == other:
                other_assets[r["tx_hash"]].add(r["asset"])
        flows = []
        for r in self.rows:
            if r["direction"] != side:
                continue
            # Wrapping ETH: ETH sent to the WETH contract comes back as WETH (same asset).
            r["is_wrap"] = r["asset_address"] == "eth" and (r["to_address"] if forward else r["from_address"]) == WETH
            # A swap: in the same transaction the wallet also received (forward) or sent
            # (backward) a different asset. The funds stay with the wallet, converted.
            r["is_swap_leg"] = not r["is_wrap"] and bool(other_assets.get(r["tx_hash"], set()) - {r["asset"]})
            flows.append(r)
        self.flows = flows if forward else list(reversed(flows))   # spending order
        self.used: dict[str, Decimal] = defaultdict(Decimal)        # transfer_id -> amount attributed so far


def _run(conn, starts, config: TraceConfig, ingest, owners_lookup) -> TraceResult:
    if isinstance(starts, str):
        starts = [starts]
    starts = list(dict.fromkeys(normalize_address(s) for s in starts))
    if not 1 <= config.max_hops <= 6:
        raise ValueError("max_hops must be between 1 and 6")
    if not 1 <= config.top_n <= 20:
        raise ValueError("top_n must be between 1 and 20")
    if config.direction not in ("forward", "backward"):
        raise ValueError("direction must be 'forward' or 'backward'")
    forward = config.direction == "forward"

    # Traced funds are counted as AMOUNTS of each asset ("10 ETH"), never as dollars:
    # a wallet's ETH transfers only spend its traced ETH, its USDT transfers only its
    # traced USDT, and a swap converts at the rate actually received. USD is used only
    # to rank flows, apply the threshold and show totals, at ONE day's prices for the
    # whole trace (by default the day the funds first moved).
    ingested_on_demand = 0
    if ingest is not None:                 # the value date comes from the starting wallets' own transfers
        for s_addr in starts:
            if not queries.is_ingested(conn, s_addr):
                try:
                    ingest(s_addr)
                    ingested_on_demand += 1
                except Exception as exc:
                    log.warning("Ingest of %s failed: %s", s_addr, exc)
    value_day = config.value_date or queries.value_day(conn, starts, forward, config.since, config.until)
    day_prices = {a: Decimal(str(p)) for a, p in queries.prices_on(conn, value_day).items()} if value_day else {}

    def value_of(asset: str, amount: Decimal) -> Decimal | None:
        price = day_prices.get(asset)
        return amount * price if price is not None else None

    threshold = Decimal(str(config.min_usd)) if config.asset is None else Decimal(0)

    def allowed_unlimited(t: dict) -> bool:
        """Which of the starting wallets' transfers are traced: priced assets, or the one asset asked for."""
        if config.asset is not None:
            return _matches_asset(t, config.asset)
        return bool(t["is_priced"]) or t["asset"] in day_prices

    nodes: dict[str, Node] = {}
    edges: dict[tuple, Edge] = {}
    wallets: dict[str, _Wallet] = {}
    swaps: dict[str, Swap] = {}
    notes: list[str] = []
    unpriced: dict[str, dict] = {}

    start_time = config.since if forward else config.until
    label_checked: set[str] = set(starts)
    stop_at = {normalize_address(a) for a in config.stop_at} - set(starts)
    pending: dict[str, list[Lot]] = {}
    for s in starts:
        nodes[s] = Node(address=s, hop=0, role="source", arrival=config.since if forward else None,
                        reached_from_sources={s})
        pending[s] = [Lot(start_time, None, frozenset({s}))]

    def spend(w: _Wallet, address: str, lot: Lot):
        """Spend one lot on the wallet's transfers. Returns (carried, converted lots, amount left)."""
        carried, converted, remaining = [], [], lot.amount
        for t in w.flows:
            if lot.time is not None and (t["block_time"] < lot.time if forward else t["block_time"] > lot.time):
                continue
            if lot.asset is None:
                if not allowed_unlimited(t):
                    if lot.amount is None and not t["is_priced"] and t["asset"] not in day_prices:
                        u = unpriced.setdefault(t["asset_address"], {"asset_symbol": t["asset_symbol"],
                                                "asset_address": t["asset_address"], "amount": Decimal(0),
                                                "transfers": 0, "seen": set()})
                        if t["transfer_id"] not in u["seen"]:
                            u["seen"].add(t["transfer_id"])
                            u["amount"] += t["amount"]
                            u["transfers"] += 1
                    continue
            elif t["asset"] != lot.asset:
                continue
            if t["is_wrap"]:
                continue                                  # same asset, same wallet
            cap = t["amount"] - w.used[t["transfer_id"]]
            if cap <= 0:
                continue
            take = cap if remaining is None else min(cap, remaining)
            if take <= 0:
                break
            if t["is_swap_leg"]:
                _record_swap(swaps, address, w, t)
                if remaining is None:
                    continue      # starting wallets: what they swap into is traced when it leaves
                w.used[t["transfer_id"]] += take
                converted += _convert(w, t, take, lot, value_of)
            else:
                w.used[t["transfer_id"]] += take
                carried.append((t, take, lot.srcs))
            if remaining is not None:
                remaining -= take
                if remaining <= 0:
                    break
        return carried, converted, remaining

    # Hops are measured as distance from the starting wallets. Funds that come back to a
    # wallet already followed are followed again even after max_hops rounds, as long as
    # that wallet is within the hop limit: a loop does not make the money any further away.
    for layer in range(config.max_hops + LOOP_LAYERS):
        next_pending: dict[str, list[Lot]] = defaultdict(list)
        for address, lots in pending.items():
            node = nodes[address]
            if node.terminal_reason in FINAL_REASONS:
                continue
            if node.hop >= config.max_hops:
                next_pending[address].extend(lots)    # kept until the end: reported, not followed
                continue
            if not node.expanded and sum(n.expanded for n in nodes.values()) >= config.max_wallets:
                node.terminal_reason = "wallet_cap"
                continue

            if address not in wallets:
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
                wallets[address] = _Wallet(queries.wallet_transfers(conn, address), forward)
            w = wallets[address]
            node.expanded = True

            # Spend each lot, oldest first (forward) or most recent first (backward).
            # A swap turns a lot into a lot of the asset bought, spent from the swap on.
            def order(l):
                return (l.time is None, l.time) if forward else (l.time is not None, l.time)
            queue = sorted(lots, key=order, reverse=not forward)
            carried: list[tuple[dict, Decimal, frozenset]] = []
            processed = 0
            while queue and processed < MAX_LOTS_PER_ROUND:
                lot = queue.pop(0)
                processed += 1
                got, converted, remaining = spend(w, address, lot)
                carried += got
                queue += converted
                if lot.asset is not None and remaining and remaining > 0:
                    sym = lot.symbol or lot.asset
                    node.traced_unspent[sym] = node.traced_unspent.get(sym, Decimal(0)) + remaining
                    v = value_of(lot.asset, remaining)
                    node.traced_value_unspent = (node.traced_value_unspent or Decimal(0)) + (v or Decimal(0))

            def val(t, take):
                return value_of(t["asset"], take)
            node.traced_value_out += sum((val(t, take) or Decimal(0)) for t, take, _ in carried)

            groups: dict[tuple, list] = defaultdict(list)
            for t, take, srcs in carried:
                other = t["to_address"] if forward else t["from_address"]
                groups[(other, t["asset_address"])].append((t, take, srcs))

            def score(items):
                vals = [val(t, take) for t, take, _ in items]
                return None if any(v is None for v in vals) else sum(vals)
            # Pick the top_n COUNTERPARTIES by traced USD at the value date, and follow
            # every asset they received: a theft wallet sending ETH, UNI and LINK to the
            # same next wallet is one step, not three competing ones. Unpriced amounts
            # (only reachable through a swap or asset=) have no USD figure: kept, ranked last.
            by_party: dict[str, list] = defaultdict(list)
            for (other, asset_address), items in groups.items():
                by_party[other].append(((other, asset_address), items))
            party_score = {p: [score(items) for _, items in g] for p, g in by_party.items()}

            def total(p):
                known = [v for v in party_score[p] if v is not None]
                return (bool(known), sum(known) if known else 0)
            parties = sorted(by_party, key=total, reverse=True)
            parties = [p for p in parties if not total(p)[0] or total(p)[1] >= threshold][:config.top_n]
            selected = [g for p in parties for g in by_party[p]
                        if score(g[1]) is None or score(g[1]) > 0 or config.asset is not None]

            if not selected:
                if not node.produced_edges:
                    node.terminal_reason = "below_threshold" if groups else "dormant"
                continue
            node.produced_edges = True
            if node.terminal_reason in ("dormant", "below_threshold"):
                node.terminal_reason = None

            for (other, asset_address), items in selected:
                frm, to = (address, other) if forward else (other, address)
                key = (frm, to, asset_address)
                edge = edges.get(key)
                if edge is None:
                    edge = edges[key] = Edge(from_address=frm, to_address=to, hop=node.hop + 1,
                                             asset_symbol=items[0][0]["asset_symbol"], asset_address=asset_address)
                for t, take, srcs in items:
                    edge.add(t, take, val(t, take) or Decimal(0))
                target = nodes.get(other)
                if target is None:
                    target = nodes[other] = Node(address=other, hop=node.hop + 1)
                srcs_all = frozenset().union(*(x[2] for x in items))
                target.reached_from_sources |= srcs_all
                if other in starts:
                    continue                      # money returning to a starting wallet: recorded, not re-followed
                if other in stop_at:
                    target.terminal_reason = "case_wallet"
                    continue
                for t, take, srcs in items:
                    next_pending[other].append(Lot(t["block_time"], take, srcs, t["asset"],
                                                   "ETH" if t["asset"] == "eth" else t["asset_symbol"]))
                    if forward and (target.arrival is None or t["block_time"] < target.arrival):
                        target.arrival = t["block_time"]

        # Labelled services are destinations, never expanded.
        new = [a for a in next_pending if a not in label_checked]
        label_checked.update(new)
        for addr, lab in queries.labels_for(conn, new).items():
            n = nodes[addr]
            n.label, n.category = lab["label"], lab["category"]
            if lab["category"] in STOP_CATEGORIES and n.role != "source":
                n.terminal_reason = "labelled_service"
        pending = {a: lots for a, lots in next_pending.items() if nodes[a].terminal_reason not in FINAL_REASONS}
        if all(nodes[a].hop >= config.max_hops for a in pending):
            break                                     # nothing left that may be followed

    # Lots still waiting when the hop limit is reached.
    for address, lots in pending.items():
        n = nodes[address]
        if n.expanded:
            n.traced_value_unfollowed += sum((value_of(l.asset, l.amount) or Decimal(0))
                                             for l in lots if l.asset and l.amount)
        else:
            n.terminal_reason = n.terminal_reason or "max_hops"

    for addr, lab in queries.labels_for(conn, starts).items():
        nodes[addr].label, nodes[addr].category = lab["label"], lab["category"]

    edge_list = sorted(edges.values(), key=lambda e: (e.hop, e.first_time or datetime.min))
    for n in nodes.values():
        n.received_usd_approx, n.received, n.traced_value_in, n.traced_received = Decimal(0), {}, Decimal(0), {}
    for e in edge_list:
        target = nodes[e.from_address] if not forward else nodes[e.to_address]
        target.received_usd_approx += e.usd_value_approx
        target.traced_value_in += e.traced_value
        target.received[e.asset_symbol] = target.received.get(e.asset_symbol, Decimal(0)) + e.amount
        target.traced_received[e.asset_symbol] = target.traced_received.get(e.asset_symbol, Decimal(0)) + e.traced_amount
    for n in nodes.values():
        if n.role == "source":
            continue
        if n.terminal_reason and not n.produced_edges:
            n.role = "destination"
        if n.expanded and forward and n.traced_value_unspent is None:
            n.traced_value_unspent = Decimal(0)
        if not forward:
            n.traced_value_unspent, n.traced_unspent = None, {}
        if n.traced_value_unfollowed > 0:
            notes.append(f"{n.address} received {_fmt(n.traced_value_unfollowed, config)} more of the traced funds "
                         "back at the hop limit. Raise the hop limit to follow it.")

    relations, enrich_inferences = _enrich(conn, nodes, owners_lookup, forward)
    inferences = (_infer(nodes, edge_list, starts) if forward else _infer_backward(nodes, edge_list)) \
        + enrich_inferences
    unpriced_list = sorted(({k: v for k, v in u.items() if k != "seen"} for u in unpriced.values()),
                           key=lambda u: u["transfers"], reverse=True)

    all_transfers = [t for e in edge_list for t in e.transfers]
    stats = {
        "direction": config.direction,
        "wallets": len(nodes),
        "wallets_expanded": sum(n.expanded for n in nodes.values()),
        "wallets_ingested_on_demand": ingested_on_demand,
        "edges": len(edge_list),
        "transfers": sum(e.transfer_count for e in edge_list),
        "swaps": len(swaps),
        "value_unit": "USD (approx)" if config.asset is None else config.asset.upper(),
        "traced_out_of_sources": float(sum(e.traced_value for e in edge_list if e.hop == 1)),
        "destinations": sum(n.role == "destination" for n in nodes.values()),
        "reference_priced_transfers": sum(t.price_source == "reference" for t in all_transfers),
        "value_date": value_day.isoformat() if value_day else None,
    }
    return TraceResult(sources=starts, config=config, nodes=nodes, edges=edge_list,
                       inferences=inferences, notes=notes, stats=stats,
                       swaps=sorted(swaps.values(), key=lambda s: s.block_time), relations=relations,
                       unpriced=unpriced_list)


def _fmt(value: Decimal, config: TraceConfig) -> str:
    return f"${float(value):,.0f}" if config.asset is None else f"{float(value):,.4f} {config.asset.upper()}"


def _record_swap(swaps: dict, wallet: str, w: _Wallet, leg: dict) -> None:
    if leg["tx_hash"] in swaps:
        return
    legs = w.by_tx[leg["tx_hash"]]

    def side(direction):
        return [{"asset_symbol": r["asset_symbol"], "amount": r["amount"], "usd_value_approx": r["usd_value_approx"]}
                for r in legs if r["direction"] == direction]
    swaps[leg["tx_hash"]] = Swap(wallet=wallet, tx_hash=leg["tx_hash"], block_time=leg["block_time"],
                                 sold=side("out"), bought=side("in"), evidence_url=leg["evidence_url"])


def _convert(w: _Wallet, leg: dict, take: Decimal, lot: Lot, value_of) -> list[Lot]:
    """Turn the traced part of a swap leg into lots of the other side, at the swap's own rate.

    Forward, `leg` is an asset sold and the new lots are the assets bought; backward it is
    the reverse. If 15 ETH were sold for 30,000 USDT and 10 of that ETH was traced, 20,000
    USDT is traced. With several legs on the leg's side, it carries its share by value.
    """
    legs = w.by_tx[leg["tx_hash"]]
    same = [r for r in legs if r["direction"] == leg["direction"]]
    other = [r for r in legs if r["direction"] != leg["direction"]]
    values = [value_of(r["asset"], r["amount"]) for r in same]
    if len(same) > 1 and all(v is not None for v in values) and sum(values) > 0:
        weight = value_of(leg["asset"], leg["amount"]) / sum(values)
    else:
        weight = Decimal(1) / len(same)
    out = []
    for r in other:
        amount = r["amount"] * take * weight / leg["amount"]   # multiply first: exact for whole ratios
        if amount > 0:
            out.append(Lot(r["block_time"], amount, lot.srcs, r["asset"],
                           "ETH" if r["asset"] == "eth" else r["asset_symbol"]))
    return out


def _enrich(conn, nodes: dict[str, Node], owners_lookup, forward: bool) -> tuple[list[Relation], list[Inference]]:
    """Observed facts about the wallets in a trace that are not transfers along it:
    Safe owners (shared control) and who first funded each wallet."""
    relations: list[Relation] = []
    inferences: list[Inference] = []
    candidates = sorted((n for n in nodes.values() if n.category not in STOP_CATEGORIES and n.expanded),
                        key=lambda n: n.hop)[:MAX_ENRICH_WALLETS]

    if owners_lookup is not None:
        for n in candidates:
            safe = owners_lookup(n.address)
            if not safe:
                continue
            n.safe = safe
            k, owners = safe.get("threshold"), safe["owners"]
            rule = f"{k} of {len(owners)} signatures needed" if k else f"{len(owners)} owners"
            for owner in owners:
                in_trace = owner in nodes
                relations.append(Relation(
                    kind="safe_owner", subject=n.address, other=owner, in_trace=in_trace, notable=True,
                    statement=(f"{owner} is an owner (signer) of the Safe multisig {n.address} ({rule})."
                               + (" It is also part of this trace, so the two wallets are under shared control."
                                  if in_trace else "")),
                    basis=[f"getOwners() on {n.address}"]))

    funders = queries.first_native_inflows(conn, [n.address for n in candidates])
    for n in candidates:
        f = funders.get(n.address)
        if not f:
            continue
        n.first_funder = {k: f[k] for k in ("funder", "funder_label", "funder_category", "amount",
                                            "block_time", "tx_hash", "evidence_url")}
        name = f["funder_label"] or "an unlabelled wallet"
        in_trace = f["funder"] in nodes
        relation = Relation(
            kind="first_funder", subject=n.address, other=f["funder"], in_trace=in_trace,
            notable=bool(f["funder_label"]),
            statement=(f"{n.address} received its first ETH ({float(f['amount']):,.4f} ETH) from {f['funder']} "
                       f"({name}) on {f['block_time']:%Y-%m-%d}."),
            basis=[f["tx_hash"]])
        relations.append(relation)
        if f["funder_category"] == "exchange":
            inferences.append(Inference(
                kind="exchange_funded", subject=n.address, confidence="medium", basis=[f["tx_hash"]],
                statement=(f"{n.address} was first funded from {f['funder_label']}, which looks like an exchange "
                           f"withdrawal. {f['funder_label']}'s records could identify who withdrew it.")))
        elif (forward and in_trace and n.role != "source" and n.arrival is not None
              and f["block_time"] < n.arrival and nodes[f["funder"]].category not in STOP_CATEGORIES):
            # Forward only: going backward, every upstream wallet funds the next one by
            # definition (that is the flow itself), and the far end is often the victim.
            # Forward, a wallet funded by another trace wallet BEFORE the traced money
            # arrived was set up in advance.
            relation.notable = True
            inferences.append(Inference(
                kind="funded_by_trace_wallet", subject=n.address, confidence="medium", basis=[f["tx_hash"]],
                statement=(f"{n.address} got its first ETH from {f['funder']}, another wallet in this trace, "
                           f"on {f['block_time']:%Y-%m-%d}, before the traced funds arrived. Funding a wallet's "
                           "gas from another wallet in the same flow is a common sign that one operator controls "
                           "both. Not proof of ownership.")))
    return relations, inferences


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

    out += _likely_services(nodes, edges)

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


def _infer_backward(nodes: dict[str, Node], edges: list[Edge]) -> list[Inference]:
    return _likely_services(nodes, edges)


def _likely_services(nodes: dict[str, Node], edges: list[Edge]) -> list[Inference]:
    """Unlabelled but very active wallets: probably a service."""
    out = []
    for n in nodes.values():
        if n.terminal_reason == "high_activity" and not n.label:
            n.inferred_label = "likely service (very high activity)"
            basis = [t.tx_hash for e in edges if n.address in (e.to_address, e.from_address)
                     for t in e.transfers][:10]
            out.append(Inference(
                kind="likely_service", subject=n.address,
                statement=(f"{n.address} has too many transactions to ingest in full, which is typical of an "
                           "exchange hot wallet, bridge or other contract. Treated as an end point. "
                           "Check its identity on Etherscan or with the service before relying on it."),
                confidence="low", basis=basis))
    return out
