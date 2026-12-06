-- Every successful ETH transaction with value must reach the fact table exactly once.
-- Fails if the union or the label joins drop or duplicate rows.
select tx_hash
from {{ ref('stg_transactions') }}
where not is_failed and value_wei > 0 and to_address is not null
  and tx_hash not in (select tx_hash from {{ ref('fct_transfers') }} where transfer_type = 'native')
union all
select tx_hash
from {{ ref('fct_transfers') }}
where transfer_type = 'native'
group by tx_hash
having count(*) > 1
