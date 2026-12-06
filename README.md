# TraceX

**AI-native blockchain forensics infrastructure.** TraceX ingests Ethereum wallet histories, traces funds across multiple wallets, and exposes its investigation engine to people through a REST API and to AI agents through an MCP server.

Capstone project, Analytic Sages Data Engineering programme (Project 05).

> Status: Day 1 of 5. Ingestion layer complete. Transformation, tracing, API, MCP and dashboard are in progress.

## Architecture

See [docs/architecture.md](docs/architecture.md) for the full diagram and the reasons behind each choice.

```
Etherscan (primary) ─┐
                     ├─► explorer client ─► ingest_wallet ─► Neon Postgres (raw) ─► dbt ─► tracer ─► FastAPI / MCP ─► dashboard / Claude
Blockscout (fallback)┘
```

## What works today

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
```

## Usage

```bash
# Ingest a wallet's full history (run it again any time: it only fetches new blocks)
uv run python -m tracex ingest 0xWALLET

# Several wallets at once
uv run python -m tracex ingest 0xWALLET1 0xWALLET2

# What has been ingested
uv run python -m tracex status
```

Very active wallets stop after `--max-rows` rows per endpoint (default 20,000) and report `partial`. Run the same command again to continue.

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
├── tracex/
│   ├── config.py               settings from .env, address validation
│   ├── db.py                   connection, migrations
│   ├── sources/explorer.py     Etherscan/Blockscout client
│   ├── rows.py                 raw items -> rows with stable keys
│   ├── ingest.py               idempotent, resumable wallet ingestion
│   └── __main__.py             command line
├── tests/                      fake explorer API, unit and integration tests
└── docs/                       architecture and schema
```

## Data sources and limitations

| Source | Used for | Limits |
| --- | --- | --- |
| [Etherscan API v2](https://docs.etherscan.io) | Primary source | Free tier: 3 calls/second, 100,000 calls/day, 1,000 rows per call |
| [Blockscout](https://eth.blockscout.com) | Fallback when Etherscan fails | Public, rate-limited, no key |

- Ethereum mainnet only.
- Token transfers include spam and fake tokens. They are stored raw and filtered in the transformation layer.
- Blocks newer than the finality buffer appear on the next run.
