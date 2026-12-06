"""Unit tests for the explorer client and row keys (no network, no database)."""

import httpx
import pytest

from tests.fake_explorer import FakeExplorer, internal_item, token_item
from tracex.rows import internal_rows, token_rows
from tracex.sources.explorer import AllProvidersFailed, ExplorerClient, Provider

A = "0x" + "a1" * 20
B = "0x" + "b2" * 20


def client_for(fake: FakeExplorer, page_size=5, providers=("etherscan", "blockscout")) -> ExplorerClient:
    plist = []
    if "etherscan" in providers:
        plist.append(Provider("etherscan", "https://api.etherscan.io/v2/api", 0, api_key="SECRET", chain_id=1))
    if "blockscout" in providers:
        plist.append(Provider("blockscout", "https://eth.blockscout.com/api", 0))
    return ExplorerClient(plist, http=httpx.Client(transport=fake.transport()),
                          page_size=page_size, base_delay=0, sleep=lambda s: None, max_attempts=3)


def keys(result):
    return [(int(i["blockNumber"]), i["hash"], i["value"]) for _, i in result.items]


def test_pagination_never_splits_a_block_and_loses_nothing():
    fake = FakeExplorer()
    rows = []
    for block in range(100, 110):              # 10 blocks
        for n in range(3 if block % 2 else 1):  # uneven: 1 or 3 transfers per block
            rows.append(token_item(block, f"0x{block:04x}{n:060x}", A, B, str(n + 1)))
    fake.add("tokentx", A, rows)
    res = client_for(fake, page_size=5).fetch_account_rows("tokentx", A, 0, 1000)
    assert sorted(keys(res)) == sorted((int(r["blockNumber"]), r["hash"], r["value"]) for r in rows)
    assert res.last_complete_block == 1000 and not res.truncated
    # every request after the first restarts at a block boundary
    starts = [int(q["startblock"]) for _, q in fake.calls]
    assert starts[0] == 0 and all(s >= 100 for s in starts[1:])


def test_single_block_bigger_than_a_page_uses_page_numbers():
    fake = FakeExplorer()
    big = [token_item(500, f"0x{n:064x}", A, B, str(n)) for n in range(12)]  # 12 rows in one block
    fake.add("tokentx", A, big + [token_item(501, "0x" + "f" * 64, A, B, "99")])
    res = client_for(fake, page_size=5).fetch_account_rows("tokentx", A, 0, 1000)
    assert len(res.items) == 13
    assert any(q.get("page") == "3" and q["startblock"] == q["endblock"] == "500" for _, q in fake.calls)


def test_empty_history_is_not_an_error():
    fake = FakeExplorer()
    res = client_for(fake).fetch_account_rows("txlist", A, 0, 1000)
    assert res.items == [] and res.last_complete_block == 1000


def test_rate_limit_is_retried_then_succeeds():
    fake = FakeExplorer()
    fake.add("txlist", A, [{"blockNumber": "10", "hash": "0x" + "1" * 64, "from": A, "to": B, "value": "1"}])
    fake.fail_next["etherscan"] = ["Max calls per sec rate limit reached (3/sec)", 503]
    res = client_for(fake).fetch_account_rows("txlist", A, 0, 1000)
    assert len(res.items) == 1 and res.items[0][0] == "etherscan"
    assert [p for p, _ in fake.calls] == ["etherscan"] * 3


def test_falls_back_to_blockscout_when_etherscan_key_is_invalid():
    fake = FakeExplorer()
    fake.add("txlist", A, [{"blockNumber": "10", "hash": "0x" + "1" * 64, "from": A, "to": B, "value": "1"}])
    fake.fail_next["etherscan"] = ["Invalid API Key"]
    log = []
    client = client_for(fake)
    client.call_logger = log.append
    res = client.fetch_account_rows("txlist", A, 0, 1000)
    assert res.items[0][0] == "blockscout"
    assert [p for p, _ in fake.calls] == ["etherscan", "blockscout"]   # invalid key is not retried
    assert log[0]["outcome"] == "failed" and log[1]["outcome"] == "ok"
    assert all("apikey" not in e["params"] for e in log)                # the key is never logged


def test_all_providers_failing_raises():
    fake = FakeExplorer()
    fake.fail_next["etherscan"] = [500] * 3
    fake.fail_next["blockscout"] = [500] * 3
    with pytest.raises(AllProvidersFailed):
        client_for(fake).fetch_account_rows("txlist", A, 0, 1000)


def test_row_cap_stops_at_a_block_boundary():
    fake = FakeExplorer()
    fake.add("tokentx", A, [token_item(b, f"0x{b:064x}", A, B, "1") for b in range(1, 101)])
    res = client_for(fake, page_size=10).fetch_account_rows("tokentx", A, 0, 1000, max_rows=25)
    assert res.truncated
    assert max(int(i["blockNumber"]) for _, i in res.items) == res.last_complete_block


def test_block_number_from_each_provider():
    fake = FakeExplorer(latest_block=21_234_567)
    assert client_for(fake).block_number() == 21_234_567
    fake.fail_next["etherscan"] = ["Invalid API Key"]
    assert client_for(fake).block_number() == 21_234_567


def test_token_keys_are_order_independent_and_count_identical_transfers():
    tx = "0x" + "c" * 64
    items = [("etherscan", token_item(5, tx, A, B, "100")),
             ("etherscan", token_item(5, tx, A, B, "100")),   # identical second transfer: kept
             ("etherscan", token_item(5, tx, B, A, "7"))]
    k1 = {r["transfer_key"] for r in token_rows(items)}
    k2 = {r["transfer_key"] for r in token_rows(list(reversed(items)))}
    assert len(k1) == 3 and k1 == k2


def test_internal_keys_match_across_provider_formats():
    tx = "0x" + "d" * 64
    eth = internal_rows([("etherscan", internal_item(9, tx, A, B, "5"))])
    bs = internal_rows([("blockscout", internal_item(9, tx, A, B, "5", blockscout=True))])
    assert eth[0]["transfer_key"] == bs[0]["transfer_key"]
    assert eth[0]["tx_hash"] == bs[0]["tx_hash"] == tx


def test_safe_owner_decoding_rejects_non_safes():
    from tracex.sources.safe import decode_address_array
    word = lambda n: format(n, "064x")   # noqa: E731
    owners = decode_address_array("0x" + word(32) + word(2) + "0" * 24 + "ab" * 20 + "0" * 24 + "cd" * 20)
    assert owners == ["0x" + "ab" * 20, "0x" + "cd" * 20]
    assert decode_address_array("0x") is None                          # a plain wallet
    assert decode_address_array("0x" + word(32) + word(1) + "ff" * 32) is None   # not an address
    assert decode_address_array("0x" + word(1)) is None                # a single number, e.g. a balance


def test_price_fetch_splits_long_ranges_and_falls_back_day_by_day():
    from datetime import date, timedelta

    import httpx

    from tracex.sources import prices
    seen = []

    def handler(request):
        path = request.url.path
        seen.append(path)
        if path.startswith("/chart/ethereum:"):
            return httpx.Response(400, json={"message": "bad request"})   # chart refuses the token
        if path.startswith("/chart/"):
            start, span = int(request.url.params["start"]), int(request.url.params["span"])
            return httpx.Response(200, json={"coins": {"coingecko:ethereum": {"prices": [
                {"timestamp": start + d * 86400 + 60, "price": 3000 + d} for d in range(span)]}}})
        ts = int(path.split("/")[3])                                       # /prices/historical/{ts}/{coins}
        return httpx.Response(200, json={"coins": {c: {"price": 1.0, "timestamp": ts}
                                                   for c in path.split("/")[4].split(",")}})
    eth_days = {date(2024, 1, 1) + timedelta(d) for d in range(182)}     # Jan to June 2024
    usdt = "0xdac17f958d2ee523a2206206994597c13d831ec7"
    rows = prices.fetch_daily(httpx.Client(transport=httpx.MockTransport(handler)),
                              {"eth": eth_days, usdt: {date(2024, 6, 5), date(2024, 6, 6)}})
    eth_rows = [r for r in rows if r[0] == "eth"]
    assert len(eth_rows) == 182 and eth_rows[0] == ("eth", date(2024, 1, 1), 3000.0)
    assert sum(p.startswith("/chart/coingecko") for p in seen) == 2       # 182 days in two requests
    assert [r for r in rows if r[0] == usdt] == [(usdt, date(2024, 6, 5), 1.0), (usdt, date(2024, 6, 6), 1.0)]
    assert sum(p.startswith("/prices/historical") for p in seen) == 2     # the fallback, one call per day
