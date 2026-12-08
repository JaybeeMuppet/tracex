# TraceX database schema

Three layers in one Postgres database (Neon):

1. **Raw** tables written by the Python loaders: `sql/001_raw_schema.sql`, `002_enrichment.sql`, `003_token_prices.sql`.
2. **Seeds** loaded by dbt: labels, reference prices, known tokens.
3. **dbt models** (views) that clean, join and enrich: staging, intermediate and marts.

## Raw layer

```mermaid
erDiagram
    wallet_ingestion_state ||--o{ raw_transactions : "from_address / to_address"
    wallet_ingestion_state ||--o{ raw_internal_transfers : "from_address / to_address"
    wallet_ingestion_state ||--o{ raw_token_transfers : "from_address / to_address"
    raw_transactions ||--o{ raw_internal_transfers : "tx_hash"
    raw_transactions ||--o{ raw_token_transfers : "tx_hash"

    wallet_ingestion_state {
        text address PK
        int chain_id
        bigint last_block_txlist
        bigint last_block_internal
        bigint last_block_tokentx
        bool complete
        text last_status
    }
    raw_transactions {
        text tx_hash PK
        bigint block_number
        text from_address
        text to_address
        jsonb payload
    }
    raw_internal_transfers {
        text transfer_key PK
        text tx_hash
        bigint block_number
        text from_address
        text to_address
        jsonb payload
    }
    raw_token_transfers {
        text transfer_key PK
        text tx_hash
        bigint block_number
        text token_address
        text from_address
        text to_address
        jsonb payload
    }
    api_call_log {
        bigint id PK
        text provider
        text action
        text outcome
        int duration_ms
    }
    asset_prices_daily {
        text asset_address PK
        date day PK
        numeric usd_price
        text source
    }
    contract_owners {
        text address PK
        bool is_safe
        text_array owners
        int threshold
    }
    token_price_checks {
        text token_address PK
        text symbol
        numeric confidence
        bool priced
    }
```

The relationships are logical: a token transfer's transaction is only in `raw_transactions` if that transaction involved an ingested wallet directly, so there are no foreign key constraints.

## Tables

| Table | One row per | Key | Source |
| --- | --- | --- | --- |
| `raw_transactions` | ETH transaction involving an ingested wallet | `tx_hash` | Etherscan `txlist` |
| `raw_internal_transfers` | ETH moved by a contract | `transfer_key` | Etherscan `txlistinternal` |
| `raw_token_transfers` | ERC-20 transfer | `transfer_key` | Etherscan `tokentx` |
| `wallet_ingestion_state` | Ingested wallet, with its checkpoints | `address` | the loader |
| `api_call_log` | API call attempt | `id` | the explorer client |
| `asset_prices_daily` | Asset per UTC day | `asset_address, day` | DefiLlama (`tracex prices`) |
| `contract_owners` | Wallet checked for Safe ownership | `address` | `getOwners()` / `getThreshold()` via Etherscan |
| `token_price_checks` | Token checked for a confident price | `token_address` | DefiLlama current prices |

## Design decisions

**Payload kept as returned.** Each raw row stores the provider's item unchanged in `payload` (jsonb). Cleaning and typing happen in dbt, so a transformation bug can be fixed and replayed without calling the API again.

**Keys derived from content.** Etherscan's token transfers carry no log index, and the two providers number internal calls differently. So `transfer_key` is built from the transfer itself: transaction hash, token, sender, recipient, raw value, plus an occurrence number for identical transfers in the same transaction. The same transfer gets the same key whatever order a provider returns it in, and whichever wallet's history it came from. This is what makes every load idempotent.

**Checkpoints per endpoint.** `wallet_ingestion_state` stores the last block fully ingested for each of the three endpoints. Rows and the new checkpoint are saved in one transaction, so a crash never records progress without the rows. The next run starts at checkpoint + 1.

**Finality buffer.** Ingestion stops at the latest block minus `CONFIRMATIONS` (default 64, about two epochs), so a chain reorganisation cannot leave rows for blocks that were later dropped.

**Addresses lowercased.** Every address column is lowercase, so joins never miss a match on letter case.

## Seeds (dbt)

| Seed | Rows | Content |
| --- | --- | --- |
| `address_labels_cex` | ~4,960 | Exchange wallets (Dune Spellbook `cex_evms_addresses`) |
| `address_labels_bridges` | 136 | Bridge contracts (Dune Spellbook `labels_bridges_ethereum`) |
| `address_labels_manual` | 10 | Hand-checked: Tornado Cash (OFAC list), DEX routers, Chainflip Vault |
| `asset_prices` | 7 | Reference USD prices, the fallback when a day has no daily price |
| `known_tokens` | 14 | Real contracts of well-known tokens, to catch look-alike fakes |

## dbt models

```mermaid
flowchart LR
    rt[raw_transactions] --> st[stg_transactions]
    ri[raw_internal_transfers] --> si[stg_internal_transfers]
    rk[raw_token_transfers] --> sk[stg_token_transfers]
    st --> it[int_transfers]
    si --> it
    sk --> it
    l1[address_labels_*] --> sl[stg_address_labels]
    ap[asset_prices] --> sp[stg_asset_prices]
    pd[asset_prices_daily] --> spd[stg_asset_prices_daily]
    it --> ft[fct_transfers]
    sl --> ft
    sp --> ft
    spd --> ft
    kt[known_tokens] --> ft
    ft --> dw[dim_wallets]
```

| Model | One row per | What it adds |
| --- | --- | --- |
| `stg_transactions` | ETH transaction | Types, timestamps, `is_failed`, `function_name`, `method_id`, `gas_fee_eth` |
| `stg_internal_transfers` | Internal ETH transfer | Types, both providers' formats unified |
| `stg_token_transfers` | ERC-20 transfer | Amounts scaled by the token's decimals |
| `stg_address_labels` | Labelled address | One label per address (manual over bridges over exchanges) |
| `int_transfers` | Value movement | ETH, internal ETH and tokens in one shape; failed and zero-value rows dropped |
| `fct_transfers` | Value movement | Labels on both ends, USD at the transfer day's price (`price_source`), spam flag, Etherscan link |
| `dim_wallets` | Wallet seen in the data | Label, activity summary, whether its history is ingested |

All marts are **views**, so data ingested in the middle of a trace is visible to the next query immediately. 92 dbt tests check keys, nulls, address and hash formats, accepted values, non-negative amounts, one label per address, and that no value movement is lost between staging and the mart.
