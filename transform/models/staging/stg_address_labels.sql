-- Known addresses (exchanges, mixers, bridges, DEX routers), one row per address.
-- Three lists are combined: the hand-checked list, then Dune Spellbook's Ethereum
-- bridge list, then Dune Spellbook's exchange list. When an address appears in
-- more than one, the earlier list wins.

with combined as (
    select lower(address) as address, label, detail, category, source, 1 as priority
    from {{ ref('address_labels_manual') }}
    union all
    select lower(address), label, detail, category, source, 2
    from {{ ref('address_labels_bridges') }}
    union all
    select lower(address), label, detail, category, source, 3
    from {{ ref('address_labels_cex') }}
)

select distinct on (address)
    address, label, detail, category, source
from combined
where address ~ '^0x[0-9a-f]{40}$'
order by address, priority
