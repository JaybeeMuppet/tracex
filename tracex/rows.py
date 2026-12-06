"""Turn raw provider items into rows for the raw tables, with stable keys.

Normal transactions are keyed by their hash. Internal transfers and token
transfers have no stable id in the APIs (Etherscan's token transfers carry no
log index, and the providers number internal calls differently), so their key
is built from the row's own content plus an occurrence number:

    tx hash | token | from | to | value  ->  n-th identical transfer in that tx

Identical transfers are interchangeable, so the n-th one gets the same key
whatever order a provider returns them in, and whichever wallet's history it
came from. The same transfer therefore always lands on the same row.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter


def _addr(value) -> str | None:
    value = (value or "").strip().lower()
    return value or None


def _key(prefix: str, parts: tuple, n: int) -> str:
    digest = hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:20]
    return f"{prefix}:{parts[0]}:{digest}:{n}"


def transaction_rows(items: list[tuple[str, dict]]) -> list[dict]:
    rows = {}
    for provider, item in items:
        tx_hash = item["hash"].lower()
        rows[tx_hash] = {
            "tx_hash": tx_hash,
            "block_number": int(item["blockNumber"]),
            "from_address": _addr(item.get("from")),
            "to_address": _addr(item.get("to")),
            "source_provider": provider,
            "payload": json.dumps(item, sort_keys=True),
        }
    return list(rows.values())


def internal_rows(items: list[tuple[str, dict]]) -> list[dict]:
    seen: Counter = Counter()
    rows = {}
    for provider, item in items:
        tx_hash = (item.get("hash") or item.get("transactionHash") or "").lower()
        parts = (tx_hash, _addr(item.get("from")), _addr(item.get("to")),
                 str(item.get("value", "0")), str(item.get("type") or item.get("callType") or ""))
        seen[parts] += 1
        key = _key("int", parts, seen[parts])
        rows[key] = {
            "transfer_key": key,
            "tx_hash": tx_hash,
            "block_number": int(item["blockNumber"]),
            "from_address": _addr(item.get("from")),
            "to_address": _addr(item.get("to")),
            "source_provider": provider,
            "payload": json.dumps(item, sort_keys=True),
        }
    return list(rows.values())


def token_rows(items: list[tuple[str, dict]]) -> list[dict]:
    seen: Counter = Counter()
    rows = {}
    for provider, item in items:
        tx_hash = item["hash"].lower()
        token = _addr(item.get("contractAddress"))
        parts = (tx_hash, token, _addr(item.get("from")), _addr(item.get("to")), str(item.get("value", "0")))
        seen[parts] += 1
        key = _key("tok", parts, seen[parts])
        rows[key] = {
            "transfer_key": key,
            "tx_hash": tx_hash,
            "block_number": int(item["blockNumber"]),
            "token_address": token,
            "from_address": _addr(item.get("from")),
            "to_address": _addr(item.get("to")),
            "source_provider": provider,
            "payload": json.dumps(item, sort_keys=True),
        }
    return list(rows.values())


BUILDERS = {"txlist": transaction_rows, "txlistinternal": internal_rows, "tokentx": token_rows}
