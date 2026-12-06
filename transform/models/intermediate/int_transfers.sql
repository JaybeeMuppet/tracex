-- Every successful value movement in one shape, whatever its kind:
--   native   ETH sent by a transaction
--   internal ETH moved by a contract
--   erc20    token transfer
-- Failed transactions and zero-value transfers move nothing, so they are left out.

with native as (
    select
        'eth:' || tx_hash          as transfer_id,
        tx_hash, block_number, block_time,
        from_address, to_address,
        'eth'                      as asset_address,
        'ETH'                      as asset_symbol,
        value_eth                  as amount,
        'native'                   as transfer_type
    from {{ ref('stg_transactions') }}
    where not is_failed and value_wei > 0 and to_address is not null
),

internal as (
    select
        transfer_key, tx_hash, block_number, block_time,
        from_address, to_address,
        'eth', 'ETH', value_eth, 'internal'
    from {{ ref('stg_internal_transfers') }}
    where not is_failed and value_wei > 0 and to_address is not null
),

erc20 as (
    select
        transfer_key, tx_hash, block_number, block_time,
        from_address, to_address,
        token_address, coalesce(token_symbol, 'UNKNOWN'), amount, 'erc20'
    from {{ ref('stg_token_transfers') }}
    where amount_raw > 0
)

select * from native
union all
select * from internal
union all
select * from erc20
