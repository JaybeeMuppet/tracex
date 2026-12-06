-- One row per ERC-20 transfer, with the amount scaled by the token's decimals.

with typed as (
    select
        transfer_key,
        tx_hash,
        block_number,
        {{ unix_to_ts("payload->>'timeStamp'") }}           as block_time,
        token_address,
        nullif(trim(payload->>'tokenSymbol'), '')           as token_symbol,
        nullif(trim(payload->>'tokenName'), '')             as token_name,
        nullif(payload->>'tokenDecimal', '')::int           as token_decimals,
        from_address,
        to_address,
        (payload->>'value')::numeric                        as amount_raw,
        source_provider
    from {{ source('raw', 'raw_token_transfers') }}
)

select
    *,
    amount_raw / power(10::numeric, coalesce(token_decimals, 0)) as amount
from typed
