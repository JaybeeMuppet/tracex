# REST API

```bash
uv run uvicorn tracex.api:app --reload
```

Interactive docs (try every endpoint in the browser): http://127.0.0.1:8000/docs

| Method | Path | What it returns |
| --- | --- | --- |
| GET | `/health` | Database check |
| GET | `/wallets/{address}/history?limit=50&asset=USDT` | A wallet's transfers, newest first, each with its Etherscan link |
| GET | `/wallets/{address}/counterparties?direction=out&limit=20` | Who a wallet transacts with, by value, with labels |
| GET | `/wallets/{address}/timeline?limit=200` | A wallet's transfers, oldest first |
| GET | `/wallets/{address}/profile` | Arkham-style profile: label, holdings (ETH checked on-chain), balance history, counterparties by entity, transfers, swaps, contract calls |
| GET | `/wallets/{address}/contract-calls?limit=100` | Contract functions the wallet called, including calls that moved no value |
| GET | `/wallets/{address}/graph?depth=2` | Graph analytics on the wallet's neighbourhood |
| POST | `/trace` | Multi-hop trace summary (add `?full=true` for every node and edge) |
| POST | `/trace/graph` | The trace as nodes and edges, for the dashboard graph |
| POST | `/trace/analytics` | Graph analytics on a trace: key intermediaries, shared routes, routes per end point, hubs, frequent pairs |
| POST | `/report?format=json` or `?format=markdown` | Investigation report |

Trace and report request body:

```json
{
  "addresses": ["0x8c6525dba109111b47b8264540e23f1f04e5581d", "0xe925c31d47d1abc41bd8a407e027302ac8c4dcef"],
  "direction": "forward",
  "hops": 6,
  "top": 5,
  "min_usd": 100,
  "asset": null,
  "stop_at": [],
  "value_date": "2024-06-17",
  "title": "June 2024 home-invasion theft"
}
```

`direction` is `forward` (where the money went) or `backward` (where it came from). Only `addresses` is required.

## Errors

| Status | When | Body |
| --- | --- | --- |
| 400 | A bad address or option | `{"error": "'0x123' is not an Ethereum address ..."}` |
| 422 | A value out of range (for example `hops: 9`) | FastAPI's validation details |
| 502 | Etherscan and Blockscout both failed | `{"error": "The blockchain data providers did not answer ..."}` |
| 503 | The database or the dbt models are not ready | `{"error": "..."}` |

Wallets that are not in the database are ingested on demand. Set `TRACEX_API_INGEST=0` to turn that off, for example on a public demo, so only wallets already ingested can be queried.
