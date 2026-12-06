-- One row per internal ETH transfer (ETH moved by a contract).

select
    transfer_key,
    tx_hash,
    block_number,
    {{ unix_to_ts("payload->>'timeStamp'") }}           as block_time,
    from_address,
    to_address,
    (payload->>'value')::numeric                        as value_wei,
    {{ scale_amount("payload->>'value'", 18) }}         as value_eth,
    coalesce(payload->>'type', payload->>'callType')    as call_type,
    coalesce(payload->>'isError', '0') = '1'            as is_failed,
    source_provider
from {{ source('raw', 'raw_internal_transfers') }}
