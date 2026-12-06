# TraceX database schema

Raw layer, created by `sql/001_raw_schema.sql`. The dbt models built on top of it (Day 2) are documented in their own `schema.yml` files.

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

## Design decisions

**Payload kept as returned.** Each raw row stores the provider's item unchanged in `payload` (jsonb). Cleaning and typing happen in dbt, so a transformation bug can be fixed and replayed without calling the API again.

**Keys derived from content.** Etherscan's token transfers carry no log index, and the two providers number internal calls differently. So `transfer_key` is built from the transfer itself: transaction hash, token, sender, recipient, raw value, plus an occurrence number for identical transfers in the same transaction. The same transfer gets the same key whatever order a provider returns it in, and whichever wallet's history it came from. This is what makes every load idempotent.

**Checkpoints per endpoint.** `wallet_ingestion_state` stores the last block fully ingested for each of the three endpoints. Rows and the new checkpoint are saved in one transaction, so a crash never records progress without the rows. The next run starts at checkpoint + 1.

**Finality buffer.** Ingestion stops at the latest block minus `CONFIRMATIONS` (default 64, about two epochs), so a chain reorganisation cannot leave rows for blocks that were later dropped.

**Addresses lowercased.** Every address column is lowercase, so joins never miss a match on letter case.
