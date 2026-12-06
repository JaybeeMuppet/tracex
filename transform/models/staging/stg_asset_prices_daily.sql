-- Daily USD prices per asset (DefiLlama), one row per asset per UTC day.

select lower(asset_address) as asset_address, day, usd_price, source
from {{ source('raw', 'asset_prices_daily') }}
