-- TraceX enrichment tables (Day 3).

-- Daily USD prices for the assets TraceX values, from DefiLlama's free coins API.
-- fct_transfers values each transfer at the price of its own day, and falls back
-- to the reference price in the asset_prices seed only when a day is missing.
CREATE TABLE IF NOT EXISTS asset_prices_daily (
    asset_address TEXT        NOT NULL,    -- 'eth' for native ETH, else the token contract (lowercase)
    day           DATE        NOT NULL,    -- UTC day
    usd_price     NUMERIC     NOT NULL,
    source        TEXT        NOT NULL,    -- e.g. defillama
    fetched_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (asset_address, day)
);

-- On-chain owners of Safe (Gnosis Safe) multisig wallets, read with getOwners()
-- and getThreshold(). Cached: a wallet is checked once, not on every trace.
-- is_safe = false means the address answered as a plain wallet or another contract.
CREATE TABLE IF NOT EXISTS contract_owners (
    address     TEXT        PRIMARY KEY,
    is_safe     BOOLEAN     NOT NULL,
    owners      TEXT[],
    threshold   INTEGER,
    checked_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Swap detection matches a wallet's sent and received transfers in the same transaction.
CREATE INDEX IF NOT EXISTS raw_internal_tx_idx ON raw_internal_transfers (tx_hash);
