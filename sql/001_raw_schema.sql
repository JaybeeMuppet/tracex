-- TraceX raw layer.
--
-- The raw tables keep each provider item exactly as returned (payload jsonb),
-- plus the few columns needed for keys, checkpoints and lookups. Cleaning and
-- typing happen later in dbt staging models, so a transformation bug can be
-- fixed and replayed without calling the API again.
--
-- Every raw table has a natural key, and the loader upserts on it, so
-- re-ingesting a wallet never creates duplicate rows.

-- Plain ETH transactions sent or received by an ingested wallet (Etherscan txlist).
CREATE TABLE IF NOT EXISTS raw_transactions (
    tx_hash         TEXT        PRIMARY KEY,
    block_number    BIGINT      NOT NULL,
    from_address    TEXT        NOT NULL,
    to_address      TEXT,                      -- NULL for contract creation
    source_provider TEXT        NOT NULL,      -- etherscan | blockscout
    payload         JSONB       NOT NULL,      -- the provider item, unchanged
    first_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ETH moved by contracts on a wallet's behalf (Etherscan txlistinternal).
-- No provider returns a stable per-row id, so transfer_key is derived from the
-- row's own content: tx hash + from + to + value + type + occurrence number.
CREATE TABLE IF NOT EXISTS raw_internal_transfers (
    transfer_key    TEXT        PRIMARY KEY,
    tx_hash         TEXT        NOT NULL,
    block_number    BIGINT      NOT NULL,
    from_address    TEXT        NOT NULL,
    to_address      TEXT,
    source_provider TEXT        NOT NULL,
    payload         JSONB       NOT NULL,
    first_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ERC-20 token transfers (Etherscan tokentx). Etherscan returns no log index,
-- so transfer_key is tx hash + token + from + to + raw value + occurrence number.
CREATE TABLE IF NOT EXISTS raw_token_transfers (
    transfer_key     TEXT        PRIMARY KEY,
    tx_hash          TEXT        NOT NULL,
    block_number     BIGINT      NOT NULL,
    token_address    TEXT        NOT NULL,
    from_address     TEXT        NOT NULL,
    to_address       TEXT        NOT NULL,
    source_provider  TEXT        NOT NULL,
    payload          JSONB       NOT NULL,
    first_seen_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS raw_transactions_from_idx      ON raw_transactions (from_address, block_number);
CREATE INDEX IF NOT EXISTS raw_transactions_to_idx        ON raw_transactions (to_address, block_number);
CREATE INDEX IF NOT EXISTS raw_internal_from_idx          ON raw_internal_transfers (from_address, block_number);
CREATE INDEX IF NOT EXISTS raw_internal_to_idx            ON raw_internal_transfers (to_address, block_number);
CREATE INDEX IF NOT EXISTS raw_token_from_idx             ON raw_token_transfers (from_address, block_number);
CREATE INDEX IF NOT EXISTS raw_token_to_idx               ON raw_token_transfers (to_address, block_number);
CREATE INDEX IF NOT EXISTS raw_token_tx_idx               ON raw_token_transfers (tx_hash);

-- One row per wallet we have ingested: the checkpoint that makes runs resumable.
-- last_block_* = the last block fully ingested for that endpoint. The next run
-- starts at last_block + 1, so a crash or a row cap resumes instead of restarting.
CREATE TABLE IF NOT EXISTS wallet_ingestion_state (
    address              TEXT        PRIMARY KEY,
    chain_id             INTEGER     NOT NULL,
    last_block_txlist    BIGINT      NOT NULL DEFAULT -1,
    last_block_internal  BIGINT      NOT NULL DEFAULT -1,
    last_block_tokentx   BIGINT      NOT NULL DEFAULT -1,
    complete             BOOLEAN     NOT NULL DEFAULT FALSE,  -- false if the last run hit the row cap
    last_run_at          TIMESTAMPTZ,
    last_status          TEXT,
    last_error           TEXT
);

-- Every API call, successful or not: how reliable each provider was, when
-- fallbacks happened, and how long calls took.
CREATE TABLE IF NOT EXISTS api_call_log (
    id           BIGSERIAL   PRIMARY KEY,
    called_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    provider     TEXT        NOT NULL,
    action       TEXT        NOT NULL,
    address      TEXT,
    params       JSONB       NOT NULL,
    attempt      INTEGER     NOT NULL,
    outcome      TEXT        NOT NULL,   -- ok | empty | retry | failed
    rows         INTEGER,
    duration_ms  INTEGER,
    error        TEXT
);
