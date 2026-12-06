-- Reference USD prices for major assets. Approximate, used only to rank and
-- compare flows across assets while tracing; reports show native amounts.

select lower(asset_address) as asset_address, symbol, usd_price, note
from {{ ref('asset_prices') }}
