# Deployment

TraceX runs as two web services on Render (Frankfurt), both reading the Neon Postgres database (Frankfurt). The blueprint is [`render.yaml`](../render.yaml).

| Service | What | Start command |
| --- | --- | --- |
| `tracex-dashboard` | Streamlit dashboard | `streamlit run dashboard/app.py` |
| `tracex-api` | FastAPI REST API, docs at `/docs` | `uvicorn tracex.api:app` |

## Steps

1. Push the repository to GitHub.
2. In Render: **New → Blueprint**, connect GitHub, pick the `tracex` repository. Render reads `render.yaml` and proposes both services.
3. Enter the secret values it asks for: `DATABASE_URL` (the Neon connection string) and `ETHERSCAN_API_KEY`. They are stored in Render only, never in the repository.
4. Click **Apply**. The first build takes a few minutes. Each service gets a public `https://<name>.onrender.com` address.

## Choices

- **Public deployments do not ingest new wallets** (`TRACEX_DASHBOARD_INGEST=0`, `TRACEX_API_INGEST=0`). Anyone can explore the cases already in the database, but cannot make the service spend the Etherscan quota. Run new investigations locally, where ingestion is on: the results land in the same Neon database and appear in the deployed dashboard.
- **Same region as the database** (Frankfurt), so every query is a short hop.
- **Free plan**: a service sleeps after about 15 minutes without visitors and takes up to a minute to wake. Open both links a few minutes before a demo.
- The dbt models are built from a laptop (`python -m tracex dbt build`); the deployed services only read them.
