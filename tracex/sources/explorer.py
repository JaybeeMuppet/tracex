"""Block explorer client: Etherscan first, Blockscout as fallback.

Both providers speak the same Etherscan-style API (module=account&action=...),
so one client handles both. Reliability features:

* Fallback: if a provider keeps failing, the same call goes to the next one.
* Retries with exponential backoff on network errors, HTTP 429/5xx and
  rate-limit messages.
* Throttling: a minimum gap between calls per provider (Etherscan's free
  tier allows 3 calls/second).
* Block-based pagination: the free tier returns at most 1,000 rows per call,
  so the client walks the block range and never splits a block across pages
  (see fetch_account_rows). That keeps row keys stable and loads idempotent.
* Every call is reported to an optional logger (written to api_call_log).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Callable

import httpx

log = logging.getLogger(__name__)

PAGE_SIZE = 1000            # Etherscan free tier: max 1,000 records per request
MAX_PAGES_IN_ONE_BLOCK = 50  # safety cap for a single block with huge activity

ACTIONS = ("txlist", "txlistinternal", "tokentx")


class ProviderError(Exception):
    """One provider failed for one call."""


class AllProvidersFailed(Exception):
    """Every provider failed for a call, after retries."""


@dataclass
class Provider:
    name: str
    base_url: str
    min_interval: float               # seconds between calls
    api_key: str | None = None
    chain_id: int | None = None       # Etherscan v2 needs chainid
    _last_call: float = field(default=0.0, repr=False)

    def build_params(self, params: dict) -> dict:
        out = dict(params)
        if self.chain_id is not None:
            out["chainid"] = self.chain_id
        if self.api_key:
            out["apikey"] = self.api_key
        return out


def default_providers(etherscan_api_key: str | None, chain_id: int = 1) -> list[Provider]:
    providers = []
    if etherscan_api_key:
        providers.append(Provider("etherscan", "https://api.etherscan.io/v2/api",
                                  min_interval=0.4, api_key=etherscan_api_key, chain_id=chain_id))
    else:
        log.warning("ETHERSCAN_API_KEY not set: using Blockscout only")
    if chain_id == 1:
        providers.append(Provider("blockscout", "https://eth.blockscout.com/api", min_interval=0.25))
    if not providers:
        raise SystemExit("No data provider available: set ETHERSCAN_API_KEY")
    return providers


@dataclass
class FetchResult:
    items: list[tuple[str, dict]]     # (provider name, raw item)
    last_complete_block: int          # every block up to here is fully fetched
    truncated: bool                   # stopped early because of max_rows


def _classify(data) -> tuple[str, object]:
    """Classify an Etherscan-style response: ok | empty | rate_limited | fatal | error."""
    if not isinstance(data, dict):
        return "error", "response is not a JSON object"
    status, message, result = str(data.get("status", "")), str(data.get("message", "")), data.get("result")
    if status == "1" and isinstance(result, list):
        return "ok", result
    text = f"{message} {result if isinstance(result, str) else ''}".lower()
    if status == "0" and (result in ([], None)) and message.lower().startswith("no "):
        return "empty", []
    if "rate limit" in text or "max calls" in text:
        return "rate_limited", text.strip()
    if "api key" in text and ("invalid" in text or "missing" in text):
        return "fatal", text.strip()
    if "result window is too large" in text:
        return "fatal", text.strip()
    return "error", text.strip() or "unknown error"


class ExplorerClient:
    def __init__(
        self,
        providers: list[Provider],
        http: httpx.Client | None = None,
        max_attempts: int = 4,
        base_delay: float = 1.0,
        page_size: int = PAGE_SIZE,
        call_logger: Callable[[dict], None] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.providers = providers
        self.http = http or httpx.Client(timeout=30, headers={"User-Agent": "tracex/0.1"})
        self.max_attempts = max_attempts
        self.base_delay = base_delay
        self.page_size = page_size
        self.call_logger = call_logger
        self.sleep = sleep

    # ------------------------------------------------------------------ calls

    def _throttle(self, provider: Provider) -> None:
        wait = provider.min_interval - (time.monotonic() - provider._last_call)
        if wait > 0:
            self.sleep(wait)
        provider._last_call = time.monotonic()

    def _report(self, **entry) -> None:
        if self.call_logger:
            try:
                self.call_logger(entry)
            except Exception:  # logging must never break ingestion
                log.exception("Could not write the API call log")

    def _call(self, params: dict, parse: Callable[[object], tuple[str, object]],
              providers: list[Provider] | None = None) -> tuple[str, object]:
        """Run one call with retries and provider fallback. Returns (provider name, parsed result)."""
        errors = []
        action = params.get("action", "")
        address = params.get("address")
        for provider in providers or self.providers:
            last_error = "no attempt made"
            for attempt in range(1, self.max_attempts + 1):
                self._throttle(provider)
                started = time.monotonic()
                outcome, result, error = "error", None, None
                try:
                    resp = self.http.get(provider.base_url, params=provider.build_params(params))
                    if resp.status_code == 429 or resp.status_code >= 500:
                        outcome, error = "rate_limited" if resp.status_code == 429 else "error", f"HTTP {resp.status_code}"
                    elif resp.status_code >= 400:
                        outcome, error = "fatal", f"HTTP {resp.status_code}"
                    else:
                        outcome, result = parse(resp.json())
                        if outcome not in ("ok", "empty"):
                            error = str(result)
                except (httpx.HTTPError, ValueError) as exc:
                    outcome, error = "error", f"{type(exc).__name__}: {exc}"
                ms = int((time.monotonic() - started) * 1000)
                safe_params = dict(params)  # never includes the API key
                if outcome in ("ok", "empty"):
                    rows = len(result) if isinstance(result, list) else None
                    self._report(provider=provider.name, action=action, address=address, params=safe_params,
                                 attempt=attempt, outcome=outcome, rows=rows, duration_ms=ms, error=None)
                    return provider.name, result
                last_error = error
                final = outcome == "fatal" or attempt == self.max_attempts
                self._report(provider=provider.name, action=action, address=address, params=safe_params,
                             attempt=attempt, outcome="failed" if final else "retry", rows=None,
                             duration_ms=ms, error=error)
                if outcome == "fatal":
                    break
                if attempt < self.max_attempts:
                    delay = min(self.base_delay * 2 ** (attempt - 1), 10.0)
                    if outcome == "rate_limited":
                        delay = max(delay, 1.0)
                    log.warning("%s %s attempt %d/%d failed (%s), retrying in %.1fs",
                                provider.name, action, attempt, self.max_attempts, error, delay)
                    self.sleep(delay)
            # A reverted eth_call just means "not a Safe": not worth a warning.
            (log.debug if action == "eth_call" else log.warning)(
                "%s gave up on %s: %s", provider.name, action, last_error)
            errors.append(f"{provider.name}: {last_error}")
        raise AllProvidersFailed("; ".join(errors))

    # ------------------------------------------------------------- endpoints

    def block_number(self) -> int:
        """Latest block number, from the first provider that answers."""
        errors = []
        for provider in self.providers:
            params = ({"module": "proxy", "action": "eth_blockNumber"} if provider.name == "etherscan"
                      else {"module": "block", "action": "eth_block_number"})

            def parse(data):
                result = data.get("result") if isinstance(data, dict) else None
                if isinstance(result, str) and result.startswith("0x"):
                    return "ok", int(result, 16)
                return _classify(data) if isinstance(data, dict) else ("error", "bad response")

            try:
                return self._call(params, parse, providers=[provider])[1]
            except AllProvidersFailed as exc:
                errors.append(str(exc))
        raise AllProvidersFailed("; ".join(errors))

    def eth_balance(self, address: str) -> int:
        """Current ETH balance in wei (Etherscan, Blockscout as fallback)."""
        def parse(resp):
            if isinstance(resp, dict) and str(resp.get("status")) == "1" and str(resp.get("result", "")).isdigit():
                return "ok", int(resp["result"])
            return _classify(resp) if isinstance(resp, dict) else ("error", "bad response")
        params = {"module": "account", "action": "balance", "address": address, "tag": "latest"}
        return self._call(params, parse)[1]

    def eth_call(self, to: str, data: str) -> str:
        """Read-only contract call at the latest block (Etherscan proxy module). Returns the hex result.

        Only Etherscan offers this through the Etherscan-style API, so there is no fallback.
        A plain wallet answers "0x"; a call that reverts raises AllProvidersFailed.
        """
        providers = [p for p in self.providers if p.name == "etherscan"]
        if not providers:
            raise AllProvidersFailed("eth_call needs the Etherscan provider (set ETHERSCAN_API_KEY)")

        def parse(resp):
            if not isinstance(resp, dict):
                return "error", "bad response"
            result = resp.get("result")
            if isinstance(result, str) and result.startswith("0x"):
                return "ok", result
            if resp.get("error"):
                return "fatal", str(resp["error"])      # reverted: not this kind of contract
            return _classify(resp)

        params = {"module": "proxy", "action": "eth_call", "to": to, "data": data, "tag": "latest"}
        return self._call(params, parse, providers=providers)[1]

    def _page(self, action: str, address: str, start: int, end: int, page: int) -> tuple[str, list[dict]]:
        params = {"module": "account", "action": action, "address": address,
                  "startblock": start, "endblock": end, "page": page,
                  "offset": self.page_size, "sort": "asc"}
        provider, rows = self._call(params, _classify)
        return provider, rows

    def fetch_account_rows(self, action: str, address: str, start_block: int, end_block: int,
                           max_rows: int = 20_000) -> FetchResult:
        """Fetch every row of one endpoint for an address over [start_block, end_block].

        Pages are walked by block, not by page number. When a page comes back
        full, its highest block may be cut off, so those rows are dropped and the
        next request starts at that block again. A block is therefore never
        split across requests, which keeps the derived row keys stable.
        """
        if action not in ACTIONS:
            raise ValueError(f"Unknown action {action!r}")
        items: list[tuple[str, dict]] = []
        cursor, last_complete, truncated = start_block, start_block - 1, False

        while cursor <= end_block:
            provider, page = self._page(action, address, cursor, end_block, 1)
            if len(page) < self.page_size:
                items += [(provider, r) for r in page]
                last_complete = end_block
                break

            blocks = [int(r["blockNumber"]) for r in page]
            low, high = min(blocks), max(blocks)
            if low == high:
                # The whole page is one block: page through that block by page number.
                items += self._fetch_single_block(action, address, high, provider, page)
                last_complete, cursor = high, high + 1
            else:
                items += [(provider, r) for r in page if int(r["blockNumber"]) < high]
                last_complete, cursor = high - 1, high

            if len(items) >= max_rows and cursor <= end_block:
                truncated = True
                break

        return FetchResult(items=items, last_complete_block=last_complete, truncated=truncated)

    def _fetch_single_block(self, action, address, block, provider, first_page) -> list[tuple[str, dict]]:
        out = [(provider, r) for r in first_page]
        for page_no in range(2, MAX_PAGES_IN_ONE_BLOCK + 1):
            provider, page = self._page(action, address, block, block, page_no)
            out += [(provider, r) for r in page]
            if len(page) < self.page_size:
                return out
        log.warning("Block %d has more than %d pages of %s rows for %s: truncated",
                    block, MAX_PAGES_IN_ONE_BLOCK, action, address)
        return out
