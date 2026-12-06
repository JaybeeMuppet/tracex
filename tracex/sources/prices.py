"""Daily USD prices from DefiLlama's free coins API (no API key).

Why: a fixed reference price (ETH = $3,000) misstates what stolen funds were
worth. Valuing each transfer at the price of its own day makes the USD figures
in a trace and a report match what the victim actually lost.

Which assets and days: the assets in the asset_prices seed (ETH, WETH, stETH,
WBTC and the major stablecoins), plus any token DefiLlama prices with high
confidence (checked once per token, cached in token_price_checks), and only the
days on which the ingested data actually has transfers of them. Spam tokens
(suspicious names, or no confident price) stay unpriced.

Two DefiLlama endpoints, tried in this order:
  1. chart, one coin at a time, up to 100 days per request:
     GET /chart/{coin}?start=<unix>&span=<days>&period=1d
     -> {"coins": {coin: {"prices": [{"timestamp": .., "price": ..}, ...]}}}
  2. historical, one day at a time, all coins at once (fallback for anything
     the chart did not return):
     GET /prices/historical/{unix}/{coin,coin,...}
     -> {"coins": {coin: {"price": .., "timestamp": ..}}}
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import httpx
import psycopg

log = logging.getLogger(__name__)

BASE_URL = "https://coins.llama.fi"
MAX_SPAN = 100              # days per chart request
MAX_HISTORICAL_CALLS = 500  # per run; the rest is fetched next time
MIN_CONFIDENCE = 0.9        # DefiLlama confidence needed to price a token
MAX_TOKEN_CHECKS = 400      # new tokens checked per run, most-used first
CHECK_BATCH = 50
NATIVE = "eth"


def coin_id(asset_address: str) -> str:
    """DefiLlama coin id: native ETH by its CoinGecko id, tokens by chain:address."""
    return "coingecko:ethereum" if asset_address == NATIVE else f"ethereum:{asset_address}"


def _ts(d: date, hour: int = 0) -> int:
    return int(datetime(d.year, d.month, d.day, hour, tzinfo=timezone.utc).timestamp())


def _chart(http: httpx.Client, asset: str, start: date, end: date) -> dict[date, float]:
    out: dict[date, float] = {}
    day = start
    while day <= end:
        span = min(MAX_SPAN, (end - day).days + 1)
        resp = http.get(f"{BASE_URL}/chart/{coin_id(asset)}",
                        params={"start": _ts(day), "span": span, "period": "1d"})
        resp.raise_for_status()
        payload = ((resp.json() or {}).get("coins") or {}).get(coin_id(asset)) or {}
        for point in payload.get("prices") or []:
            d = datetime.fromtimestamp(int(point["timestamp"]), tz=timezone.utc).date()
            if start <= d <= end and point.get("price"):
                out.setdefault(d, float(point["price"]))       # first point of each day
        day += timedelta(days=span)
    return out


def _historical(http: httpx.Client, assets: list[str], day: date) -> dict[str, float]:
    ids = {coin_id(a): a for a in assets}
    resp = http.get(f"{BASE_URL}/prices/historical/{_ts(day, 12)}/{','.join(ids)}",
                    params={"searchWidth": "12h"})
    resp.raise_for_status()
    coins = (resp.json() or {}).get("coins") or {}
    return {ids[c]: float(v["price"]) for c, v in coins.items() if c in ids and v.get("price")}


def fetch_daily(http: httpx.Client, needs: dict[str, set[date]]) -> list[tuple[str, date, float]]:
    """Prices for the (asset, day) pairs needed. Returns (asset, day, usd) rows."""
    got: dict[tuple[str, date], float] = {}
    for asset, days in needs.items():
        if not days:
            continue
        try:
            for d, p in _chart(http, asset, min(days), max(days)).items():
                if d in days:
                    got[(asset, d)] = p
        except httpx.HTTPError as exc:
            log.info("DefiLlama chart failed for %s (%s); falling back to day-by-day prices", asset, exc)

    missing: dict[date, list[str]] = defaultdict(list)
    for asset, days in needs.items():
        for d in days:
            if (asset, d) not in got:
                missing[d].append(asset)
    for i, d in enumerate(sorted(missing)):
        if i >= MAX_HISTORICAL_CALLS:
            log.info("Price fetch: %d days left for the next run", len(missing) - i)
            break
        try:
            for asset, p in _historical(http, missing[d], d).items():
                got[(asset, d)] = p
        except httpx.HTTPError as exc:
            log.warning("DefiLlama historical price failed for %s: %s", d, exc)
    return [(a, d, p) for (a, d), p in sorted(got.items())]


def check_tokens(conn: psycopg.Connection, http: httpx.Client) -> int:
    """Ask DefiLlama how confident it is in each new token's price. Returns tokens checked."""
    candidates = conn.execute("""
        SELECT f.asset_address, max(f.asset_symbol), count(*) AS n
        FROM fct_transfers f
        WHERE f.transfer_type = 'erc20' AND NOT f.is_spam_suspect
          AND f.asset_address NOT IN (SELECT asset_address FROM stg_asset_prices)
          AND f.asset_address NOT IN (SELECT token_address FROM token_price_checks)
        GROUP BY f.asset_address ORDER BY n DESC LIMIT %s
    """, (MAX_TOKEN_CHECKS,)).fetchall()
    checked = []
    for i in range(0, len(candidates), CHECK_BATCH):
        batch = candidates[i:i + CHECK_BATCH]
        ids = ",".join(coin_id(a) for a, _, _ in batch)
        try:
            resp = http.get(f"{BASE_URL}/prices/current/{ids}")
            resp.raise_for_status()
            coins = (resp.json() or {}).get("coins") or {}
        except httpx.HTTPError as exc:
            log.warning("DefiLlama token check failed: %s", exc)
            break
        for address, symbol, _ in batch:
            info = coins.get(coin_id(address)) or {}
            confidence = info.get("confidence")
            priced = confidence is not None and float(confidence) >= MIN_CONFIDENCE and bool(info.get("price"))
            checked.append((address, info.get("symbol") or symbol, confidence, priced))
    if checked:
        with conn.cursor() as cur:
            cur.executemany("""
                INSERT INTO token_price_checks (token_address, symbol, confidence, priced) VALUES (%s, %s, %s, %s)
                ON CONFLICT (token_address) DO UPDATE SET symbol = EXCLUDED.symbol, confidence = EXCLUDED.confidence,
                    priced = EXCLUDED.priced, checked_at = now()
            """, checked)
        conn.commit()
        log.info("Tokens: %d checked, %d priced with high confidence", len(checked), sum(c[3] for c in checked))
    return len(checked)


def update_prices(conn: psycopg.Connection, http: httpx.Client | None = None) -> int:
    """Fetch the daily prices missing for days that have transfers of priced assets
    (the seed's assets and tokens DefiLlama prices with high confidence). Returns rows added."""
    own_client = http is None
    http = http or httpx.Client(timeout=30, headers={"User-Agent": "tracex/0.1"})
    try:
        check_tokens(conn, http)
        rows = conn.execute("""
            WITH priced AS (
                SELECT asset_address FROM stg_asset_prices
                UNION SELECT token_address FROM token_price_checks WHERE priced
            )
            SELECT DISTINCT f.asset_address, (f.block_time AT TIME ZONE 'UTC')::date AS day
            FROM fct_transfers f
            JOIN priced p ON p.asset_address = f.asset_address
            WHERE NOT EXISTS (SELECT 1 FROM asset_prices_daily d
                              WHERE d.asset_address = f.asset_address
                                AND d.day = (f.block_time AT TIME ZONE 'UTC')::date)
        """).fetchall()
        if not rows:
            return 0
        needs: dict[str, set[date]] = defaultdict(set)
        for asset, day in rows:
            needs[asset].add(day)
        found = fetch_daily(http, needs)
    finally:
        if own_client:
            http.close()
    if found:
        with conn.cursor() as cur:
            cur.executemany("""
                INSERT INTO asset_prices_daily (asset_address, day, usd_price, source)
                VALUES (%s, %s, %s, 'defillama')
                ON CONFLICT (asset_address, day) DO UPDATE SET usd_price = EXCLUDED.usd_price,
                                                               fetched_at = now()
            """, found)
    conn.commit()
    log.info("Prices: %d daily prices added for %d asset-days needed", len(found), len(rows))
    return len(found)
