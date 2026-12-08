# TraceX architecture

```mermaid
flowchart LR
    subgraph Sources["1. Data sources"]
        ES[Etherscan API v2<br/>primary]
        BS[Blockscout API<br/>fallback, keyless]
        DL[DefiLlama<br/>daily prices]
    end

    subgraph Ingest["2. Ingestion (Python)"]
        EX[Explorer client<br/>retries, fallback,<br/>3 calls/s throttle,<br/>block-safe pagination]
        IN[ingest_wallet<br/>checkpoints,<br/>finality buffer,<br/>idempotent upserts]
    end

    subgraph Store["3-4. Storage and transformation (Neon Postgres)"]
        RAW[(raw tables<br/>payload as returned)]
        DBT[dbt models<br/>staging, intermediate,<br/>marts + tests]
    end

    subgraph Engine["5. Intelligence engine"]
        TR[Tracer<br/>forward and backward,<br/>FIFO attribution, swaps,<br/>Safe owners, gas funders]
        GR[Wallet graph<br/>NetworkX]
        RP[Report generator<br/>observed vs inferred,<br/>JSON and Markdown]
    end

    subgraph Serve["6-7. Serving"]
        API[FastAPI<br/>REST endpoints]
        MCP[MCP server<br/>tools, resources, prompts]
    end

    subgraph Use["8-9. Users"]
        AI[Claude Desktop<br/>AI agent]
        UI[Streamlit<br/>investigation dashboard]
    end

    ES --> EX
    BS --> EX
    EX --> IN --> RAW --> DBT --> TR
    DL --> RAW
    TR --> GR
    TR --> RP
    TR --> API
    TR --> MCP
    GR --> API
    RP --> API
    RP --> MCP
    API --> UI
    MCP --> AI
    TR -. ingests new wallets on demand .-> IN
```

| Layer | Component | Status |
| --- | --- | --- |
| 1. Data sources | Etherscan (primary), Blockscout (fallback) | Day 1, done |
| 2. Ingestion | `tracex/sources/explorer.py`, `tracex/ingest.py` | Day 1, done |
| 3. Transformation | dbt models and data tests (`transform/`) | Day 2, done |
| 4. Storage | Neon Postgres, `sql/001_raw_schema.sql`, `sql/002_enrichment.sql` | Day 1, done. Day 3: prices, Safe owners |
| 5. Intelligence engine | `tracex/engine/`: tracer, queries, wallet graph | Day 2, done. Day 3: loops, swaps, daily prices, Safe owners, gas funders, backward tracing |
| 6. API | FastAPI, `tracex/api.py` ([api.md](api.md)) | Day 3, done |
| 7. MCP server | `tracex/mcp_server.py`: 6 tools, 3 resources, 3 prompts ([mcp.md](mcp.md)) | Day 3, done |
| 8. AI application | Claude Desktop via the MCP server ([mcp.md](mcp.md)) | Day 4, done |
| 9. User interface | Streamlit dashboard, `dashboard/app.py`, graph in `tracex/viz.py` | Day 4, done |

## Why these choices

- **Explorer APIs over raw RPC for ingestion.** A wallet's full history is 3 calls per 1,000 rows, already decoded. Raw RPC would mean scanning millions of blocks of logs per wallet.
- **Two providers.** Both speak the same Etherscan-style API, so the fallback costs one class, and a single provider outage or rate limit no longer stops ingestion.
- **Postgres (Neon) as the single store.** Transfers are relational data queried by address and block. Hosted Postgres needs no local Docker and is reachable from the deployed API.
- **`fct_transfers` is a view, not a table.** The tracer ingests new wallets in the middle of an investigation. A view shows their transfers immediately, with no dbt run in between, and address filters still reach the raw tables' indexes.
- **NetworkX, not Neo4j, for the graph.** Traces are bounded (a few hops, a few hundred wallets), so an in-memory graph built from Postgres is fast enough and avoids running and syncing a second database.

- **One service layer for every entry point.** `tracex/service.py` holds what the CLI, the REST API and the MCP server do, so a trace started from Claude Desktop, the dashboard or the terminal gives the same answer.

- **Scheduled ingestion.** A daily GitHub Actions job refreshes every ingested wallet from its checkpoint, adds missing prices and runs the dbt tests on the live data (`.github/workflows/refresh.yml`). A second workflow runs the test suite on every push.
