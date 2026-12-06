-- A duplicated label would duplicate every transfer to or from that address.
select address from {{ ref('stg_address_labels') }} group by address having count(*) > 1
