-- One row per ETH transaction. Typed, cleaned and renamed; no business logic.
-- Address columns come straight from the raw columns (already lowercase), so
-- filters on them use the raw indexes.

select
    tx_hash,
    block_number,
    {{ unix_to_ts("payload->>'timeStamp'") }}                       as block_time,
    from_address,
    to_address,
    nullif(payload->>'contractAddress', '')                         as created_contract,
    (payload->>'value')::numeric                                    as value_wei,
    {{ scale_amount("payload->>'value'", 18) }}                     as value_eth,
    coalesce(payload->>'isError', '0') = '1'
        or coalesce(payload->>'txreceipt_status', '1') = '0'        as is_failed,
    nullif(payload->>'methodId', '')                                as method_id,
    nullif(payload->>'functionName', '')                            as function_name,
    -- Gas paid by the sender (in ETH). Paid even when the transaction fails.
    coalesce((payload->>'gasUsed')::numeric * (payload->>'gasPrice')::numeric, 0) / 1e18 as gas_fee_eth,
    source_provider
from {{ source('raw', 'raw_transactions') }}
