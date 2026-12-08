"""An in-memory Etherscan-style API for tests, served through httpx.MockTransport.

It follows the real API's rules: startblock/endblock filters, sort=asc,
page/offset pagination, "No transactions found" for empty results and
error messages with status "0".
"""

from __future__ import annotations

import random

import httpx

ETHERSCAN = "https://api.etherscan.io/v2/api"
BLOCKSCOUT = "https://eth.blockscout.com/api"


class FakeExplorer:
    def __init__(self, latest_block: int = 20_000_000):
        self.latest_block = latest_block
        self.data: dict[tuple[str, str], list[dict]] = {}
        self.fail_next: dict[str, list] = {"etherscan": [], "blockscout": []}  # queued failures per provider
        self.calls: list[tuple[str, dict]] = []
        self.shuffle_within_block = False
        self.safes: dict[str, tuple[list[str], int]] = {}   # Safe address -> (owners, threshold)
        self.balances: dict[str, int] = {}                     # address -> ETH balance in wei

    def add(self, action: str, address: str, rows: list[dict]):
        self.data.setdefault((action, address.lower()), []).extend(rows)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        provider = "etherscan" if str(request.url).startswith(ETHERSCAN) else "blockscout"
        q = dict(request.url.params)
        self.calls.append((provider, q))
        if self.fail_next[provider]:
            failure = self.fail_next[provider].pop(0)
            if isinstance(failure, int):
                return httpx.Response(failure, text="error")
            return httpx.Response(200, json={"status": "0", "message": "NOTOK", "result": failure})

        if q.get("action") == "balance":
            return httpx.Response(200, json={"status": "1", "message": "OK",
                                             "result": str(self.balances.get(q["address"].lower(), 0))})

        if q.get("action") == "eth_call":
            safe = self.safes.get(q["to"].lower())
            if safe is None:
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x"})
            owners, threshold = safe
            if q["data"] == "0xe75235b8":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x" + format(threshold, "064x")})
            words = [format(32, "064x"), format(len(owners), "064x")] + ["0" * 24 + o[2:].lower() for o in owners]
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x" + "".join(words)})

        if q.get("action") in ("eth_blockNumber", "eth_block_number"):
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": hex(self.latest_block)})

        rows = [r for r in self.data.get((q["action"], q["address"].lower()), [])
                if int(q["startblock"]) <= int(r["blockNumber"]) <= int(q["endblock"])]
        rows.sort(key=lambda r: int(r["blockNumber"]))
        if self.shuffle_within_block:
            rows = sorted(rows, key=lambda r: (int(r["blockNumber"]), random.random()))
        page, offset = int(q.get("page", 1)), int(q.get("offset", 10_000))
        rows = rows[(page - 1) * offset: page * offset]
        if not rows:
            return httpx.Response(200, json={"status": "0", "message": "No transactions found", "result": []})
        return httpx.Response(200, json={"status": "1", "message": "OK", "result": rows})


def token_item(block: int, tx: str, frm: str, to: str, value: str, token: str = "0xdac17f958d2ee523a2206206994597c13d831ec7") -> dict:
    return {"blockNumber": str(block), "timeStamp": str(1_700_000_000 + block), "hash": tx,
            "from": frm, "to": to, "contractAddress": token, "value": value,
            "tokenName": "Tether USD", "tokenSymbol": "USDT", "tokenDecimal": "6"}


def tx_item(block: int, tx: str, frm: str, to: str, value: str) -> dict:
    return {"blockNumber": str(block), "timeStamp": str(1_700_000_000 + block), "hash": tx,
            "from": frm, "to": to, "value": value, "isError": "0", "txreceipt_status": "1",
            "methodId": "0x", "functionName": ""}


def internal_item(block: int, tx: str, frm: str, to: str, value: str, blockscout: bool = False) -> dict:
    base = {"blockNumber": str(block), "timeStamp": str(1_700_000_000 + block),
            "from": frm, "to": to, "value": value, "type": "call", "isError": "0"}
    if blockscout:
        return {**base, "transactionHash": tx, "callType": "call", "index": "0"}
    return {**base, "hash": tx, "traceId": "0"}
