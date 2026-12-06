-- The investigation fact table: one row per value transfer, with labels for
-- both ends, a USD value (at the transfer day's price when available) and an
-- evidence link.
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
),

daily as (
    select * from {{ ref('stg_asset_prices_daily') }}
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
    coalesce(d.usd_price, p.usd_price) is not null  as is_priced,
    -- the price of the transfer's own day when we have it, else the reference price
    round(t.amount * coalesce(d.usd_price, p.usd_price), 2) as usd_value_approx,
    case when d.usd_price is not null then 'daily'
         when p.usd_price is not null then 'reference' end as price_source,
    -- Fake tokens used in address poisoning and airdrop scams:
    --  * URL-like names ("visit-claim.com")
    --  * look-alike symbols with non-ASCII characters (Cyrillic "ЕТН", invisible marks in "U឵S឵DΤ")
    --  * a well-known symbol (ETH, USDT, UNI...) on a contract that is not the real one
    (p.usd_price is null and t.transfer_type = 'erc20' and (
        t.asset_symbol ~* '(https?|www\.|\.com|\.io|\.org|\.net|visit|claim|reward|airdrop|t\.me)'
        or t.asset_symbol ~ '[^ -~]'
        or exists (select 1 from {{ ref('known_tokens') }} k
                   where upper(k.symbol) = upper(t.asset_symbol) and k.address <> t.asset_address)
    ))                                              as is_spam_suspect,
    t.transfer_type,
    'https://etherscan.io/tx/' || t.tx_hash          as evidence_url
from t
left join labels fl on fl.address = t.from_address
left join labels tl on tl.address = t.to_address
left join prices p  on p.asset_address = t.asset_address
left join daily d   on d.asset_address = t.asset_address and d.day = (t.block_time at time zone 'UTC')::date
