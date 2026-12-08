# TraceX

**AI-native blockchain forensics infrastructure.** TraceX ingests Ethereum wallet histories, traces funds across multiple wallets, and exposes its investigation engine to people through a REST API and to AI agents through an MCP server.

Capstone project, Analytic Sages Data Engineering programme (Project 05).

> Status: Day 2 of 5. Ingestion, dbt models and the investigation engine are complete. API, MCP server and dashboard are in progress.

## Architecture

See [docs/architecture.md](docs/architecture.md) for the full diagram and the reasons behind each choice.

```
Etherscan (primary) ─┐
                     ├─► explorer client ─► ingest_wallet ─► Neon Postgres (raw) ─► dbt ─► tracer ─► FastAPI / MCP ─► dashboard / Claude
Blockscout (fallback)┘
```

## What works today

### Investigation engine
- **Multi-hop tracing** from one or more wallets: follows the value forward hop by hop, in time order, stops at exchanges, mixers, bridges and DEXs, and ranks the major destinations with their paths. See [docs/investigation-engine.md](docs/investigation-engine.md).
- **Follows the coins, not dollars**: stolen funds are tracked as amounts of each asset, first in, first out. A wallet's own money is never counted as stolen, a DEX swap converts the stolen amount at the rate actually received, and funds that come back to an earlier wallet are followed again.
- **Prices**: each transfer is valued at its own day's price (DefiLlama), including any token DefiLlama prices with high confidence. Spam tokens are filtered out.
- **Backward tracing**: `origins` shows where a wallet's money came from, for example an exchange withdrawal.
- **On-chain relations**: Safe multisig owners (shared control) and who paid each wallet's first gas.
- **Observed vs inferred**: every traced edge is an on-chain transfer with transaction hashes. Judgements (a likely exchange deposit address, flows from two wallets meeting, a likely unlabelled service) are reported separately, each with its basis.
- **Wallet history, counterparties and timeline**, with Etherscan evidence links.
- **Graph analytics** (NetworkX): fund paths between wallets, connected wallets, hubs, frequently interacting pairs.

### Data models (dbt, in `transform/`)
- **Staging** parses the raw provider payloads (timestamps, decimals, failed transactions). **Intermediate** merges ETH, internal ETH and ERC-20 movements into one shape. **Marts**: `fct_transfers` (one row per transfer, with labels, approximate USD value and evidence link) and `dim_wallets`.
- **Address labels**: 5,100 known addresses. 4,956 exchange addresses across 328 exchanges and 136 Ethereum bridge contracts, taken from [Dune Spellbook](https://github.com/duneanalytics/spellbook)'s community-curated label models (the source of Dune's `cex.addresses` table), plus a hand-checked list of Tornado Cash pools (OFAC SDN list) and DEX routers. Every label keeps its source.
- **Data quality tests** on every layer: unique keys, valid address and hash formats, positive amounts, accepted values, and checks that no value movement is lost or duplicated.

### Ingestion
- **Ingestion** of a wallet's ETH transactions, internal transfers and ERC-20 transfers.
- **Reliability**: Etherscan first, Blockscout as a keyless fallback; retries with backoff; throttled to Etherscan's free-tier limit of 3 calls/second.
- **Pagination** that respects the free tier's 1,000 rows per call and never splits a block across calls.
- **Idempotent loads**: re-ingesting a wallet adds 0 duplicate rows.
- **Resumable**: per-wallet checkpoints, saved in the same transaction as the rows; big wallets continue where they stopped.
- **Finality buffer**: only blocks 64 confirmations old are loaded.
- **Observability**: every API call is logged to `api_call_log` (provider, outcome, duration, error), never with the API key.

## Setup

Requirements: [uv](https://docs.astral.sh/uv/) (installs Python 3.12 for you), a free [Neon](https://neon.tech) Postgres database, a free [Etherscan API key](https://etherscan.io/apidashboard).

```bash
git clone https://github.com/JaybeeMuppet/tracex.git
cd tracex
cp .env.example .env        # paste your Neon connection string and Etherscan key
uv sync
uv run python -m tracex migrate
uv run python -m tracex dbt build      # builds the models and runs the data tests
```

## Usage

```bash
# Ingest a wallet's full history (run it again any time: it only fetches new blocks)
uv run python -m tracex ingest 0xWALLET

# Several wallets at once
uv run python -m tracex ingest 0xWALLET1 0xWALLET2

# What has been ingested
uv run python -m tracex status

# Investigate
uv run python -m tracex history 0xWALLET
uv run python -m tracex counterparties 0xWALLET
uv run python -m tracex trace 0xWALLET1 0xWALLET2 --json trace.json   # where did the money go
uv run python -m tracex origins 0xWALLET                                # where did it come from
uv run python -m tracex prices                                          # daily USD prices (run automatically by trace)
```

`trace` and `origins` ingest every wallet they reach on demand, so one command runs a whole investigation. Options: `--hops` (default 5), `--top` counterparties followed per wallet (default 5), `--min-usd` threshold (default 100), `--asset USDT` to follow one token, `--no-prices` to skip the price update, `--stop-at 0xA 0xB` to stop at wallets already known to be part of the case, `--value-date YYYY-MM-DD` to show USD at another day's prices.

Very active wallets stop after `--max-rows` rows per endpoint (default 20,000) and report `partial`. Run the same command again to continue.

## Dashboard

```bash
uv run streamlit run dashboard/app.py          # then open the address it prints
```

Two views. **Investigate funds**: enter wallets, choose "Where did the money go?" or "Where did it come from?", and TraceX shows an interactive flow graph (starting wallets on the left, end points on the right, coloured by type), the end points with traced and observed amounts and their evidence, graph analytics (key intermediaries, shared routes, hubs), a timeline and a downloadable report. **Wallet profile**: paste any address for an Arkham-style page with holdings (ETH checked against the live balance), a balance history chart, top counterparties grouped by entity, filterable transfers, swaps, contract calls and a neighbourhood graph, with buttons to start a trace from it. Open one directly with `?wallet=0x...`. **Load the demo case** fills in the June 2024 theft. Any trace can be shared as a link: `?wallets=0x..,0x..&hops=6&value_date=2024-06-17&run=1`.

## Reports, API and MCP

```bash
uv run python -m tracex report 0xWALLET1 0xWALLET2 --hops 6 --out report.md --json report.json
uv run uvicorn tracex.api:app --reload        # REST API, docs at http://127.0.0.1:8000/docs
uv run python -m tracex.mcp_server            # MCP server for Claude Desktop
```

- **Reports** keep observed facts (each with its transaction link), inferences (leads, not proof) and limits in separate sections.
- **REST API**: wallet history, counterparties, timeline, trace, graph and report endpoints. See [docs/api.md](docs/api.md).
- **MCP server**: 6 tools, 3 resources and 3 prompts for AI agents, with clear error messages. See [docs/mcp.md](docs/mcp.md) for the Claude Desktop setup.

## Scheduled refresh and CI

- **Daily refresh** (`.github/workflows/refresh.yml`): every day GitHub Actions runs `python -m tracex refresh`, which brings every ingested wallet up to date from its own checkpoint and adds missing prices, then runs the dbt data quality tests on the live database. Add `DATABASE_URL` and `ETHERSCAN_API_KEY` as repository secrets to enable it. It also has a "Run workflow" button.
- **Tests** (`.github/workflows/tests.yml`): the full test suite runs on every push against a throwaway Postgres, with no secrets and no real API calls.

## Deployment

The dashboard and API run on Render (Frankfurt) next to the Neon database. See [docs/deploy.md](docs/deploy.md).

## AI validation

A real Claude Desktop session checked figure by figure against the backend: [docs/ai-validation.md](docs/ai-validation.md).

## Known limits

What TraceX does not do yet, and what could be built next: [docs/known-limits.md](docs/known-limits.md).

## Tests

```bash
uv run pytest                                    # unit tests, no network needed
TEST_DATABASE_URL=postgresql://... uv run pytest # + database integration tests
```

The integration tests drop and recreate the tables: point `TEST_DATABASE_URL` at a throwaway database (for example a separate Neon branch), never the main one.

## Project structure

```
tracex/
├── sql/001_raw_schema.sql      raw tables, checkpoints, API call log
├── transform/                  dbt project: staging, intermediate, marts, seeds, tests
├── tracex/
│   ├── config.py               settings from .env, address validation
│   ├── db.py                   connection, migrations
│   ├── sources/explorer.py     Etherscan/Blockscout client
│   ├── rows.py                 raw items -> rows with stable keys
│   ├── ingest.py               idempotent, resumable wallet ingestion
│   ├── dbt_runner.py           runs dbt with the connection from DATABASE_URL
│   ├── engine/queries.py       history, counterparties, summaries
│   ├── engine/trace.py         multi-hop tracing, destinations, inferences
│   ├── engine/graph.py         NetworkX graph analytics
│   └── __main__.py             command line
├── tests/                      fake explorer API, synthetic theft case, unit and integration tests
└── docs/                       architecture and schema
```

## Data sources and limitations

| Source | Used for | Limits |
| --- | --- | --- |
| [Etherscan API v2](https://docs.etherscan.io) | Primary source | Free tier: 3 calls/second, 100,000 calls/day, 1,000 rows per call |
| [Blockscout](https://eth.blockscout.com) | Fallback when Etherscan fails | Public, rate-limited, no key |

- Ethereum mainnet only.
- Token transfers include spam and fake tokens. They are stored raw and filtered in the transformation layer.
- USD values use approximate reference prices for major assets, to rank flows only. Reports show native amounts. Unpriced tokens are not followed unless requested with `--asset`.
- Blocks newer than the finality buffer appear on the next run.
