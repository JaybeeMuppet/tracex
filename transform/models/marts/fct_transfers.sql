-- The investigation fact table: one row per value transfer, with labels for
-- both ends, an approximate USD value and an evidence link.
--
-- Materialized as a VIEW on purpose: the tracer ingests new wallets in the
-- middle of an investigation, and a view shows their transfers immediately,
-- with no dbt run in between. Filters on from/to addresses reach the raw
-- tables' indexes, so one wallet's transfers come back fast.
{{ config(materialized='view') }}

with t as (
    select * from {{ ref('int_transfers') }}
),

labels as (
    select * from {{ ref('stg_address_labels') }}
),

prices as (
    select * from {{ ref('stg_asset_prices') }}
)

select
    t.transfer_id,
    t.tx_hash,
    t.block_number,
    t.block_time,
    t.from_address,
    fl.label                                        as from_label,
    fl.category                                     as from_category,
    t.to_address,
    tl.label                                        as to_label,
    tl.category                                     as to_category,
    t.asset_address,
    t.asset_symbol,
    t.amount,
    p.usd_price is not null                         as is_priced,
    round(t.amount * p.usd_price, 2)                as usd_value_approx,
    -- Fake tokens used in address poisoning and airdrop scams: URL-like names, no price
    (p.usd_price is null and t.asset_symbol ~* '(https?|www\.|\.com|\.io|\.org|\.net|visit|claim|reward|airdrop|t\.me)')
                                                    as is_spam_suspect,
    t.transfer_type,
    'https://etherscan.io/tx/' || t.tx_hash          as evidence_url
from t
left join labels fl on fl.address = t.from_address
left join labels tl on tl.address = t.to_address
left join prices p  on p.asset_address = t.asset_address
