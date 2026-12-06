-- One row per address seen in any transfer, with its label and activity.
-- A view, like fct_transfers, so it is always current.
{{ config(materialized='view') }}

with sides as (
    select from_address as address, block_time, usd_value_approx, 'out' as direction from {{ ref('fct_transfers') }}
    union all
    select to_address, block_time, usd_value_approx, 'in' from {{ ref('fct_transfers') }}
)

select
    s.address,
    l.label,
    l.category,
    min(s.block_time)                                       as first_seen,
    max(s.block_time)                                       as last_seen,
    count(*) filter (where s.direction = 'in')              as transfers_in,
    count(*) filter (where s.direction = 'out')             as transfers_out,
    coalesce(sum(s.usd_value_approx) filter (where s.direction = 'in'), 0)  as usd_in_approx,
    coalesce(sum(s.usd_value_approx) filter (where s.direction = 'out'), 0) as usd_out_approx,
    w.address is not null                                   as is_ingested
from sides s
left join {{ ref('stg_address_labels') }} l on l.address = s.address
left join {{ source('raw', 'wallet_ingestion_state') }} w on w.address = s.address and w.last_status = 'ok'
group by s.address, l.label, l.category, w.address
