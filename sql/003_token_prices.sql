-- Which tokens DefiLlama prices with high confidence (Day 3).
-- Checked once per token: confident tokens get daily prices like ETH and USDT;
-- the rest stay unpriced and are listed, not followed, unless asked for with asset=.
CREATE TABLE IF NOT EXISTS token_price_checks (
    token_address TEXT        PRIMARY KEY,
    symbol        TEXT,
    confidence    NUMERIC,                -- DefiLlama's confidence in its price, 0 to 1
    priced        BOOLEAN     NOT NULL,   -- confidence >= the threshold
    checked_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
