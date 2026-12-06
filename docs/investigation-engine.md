# Investigation engine

`tracex/engine/trace.py` follows stolen or suspicious funds the way an investigator does by hand on Etherscan, and returns observed paths, ranked end points, swaps, on-chain relations and clearly separated inferences. It runs in two directions:

- **Forward** (`trace`): where did the money from these wallets go?
- **Backward** (`origins`): where did the money in this wallet come from?

## How a trace runs

1. **Hop 0** is the source wallet(s).
2. For each wallet, TraceX makes sure its history is ingested (fetching it on demand), then reads its outgoing transfers **made after the traced funds arrived**.
3. **A wallet cannot pass on more traced funds than it received** (see the budget rule below). Only the part of its outgoing transfers covered by its budget is part of the trace.
4. The traced amounts are grouped by counterparty, ranked by USD value, and the **top 5 counterparties above $100** are followed, with every asset each of them received. A theft wallet sending ETH, UNI and LINK to the same next wallet is one step, not three competing ones.
5. Each recipient becomes a wallet at the next hop, up to **5 hops** by default.
6. The trace stops at a wallet when one of the stop rules below applies. That wallet becomes a **destination**.

## Following the coins (first in, first out, per asset)

A wallet cannot pass on more stolen funds than it received, and it cannot pass on stolen funds it never received. TraceX tracks the traced funds each wallet holds as **lots of a specific asset**: "10 ETH that arrived at 12:06", "17,500 USDT from a swap at 14:10". Never as dollars.

- **Per asset.** A wallet's ETH transfers only spend its traced ETH, its USDT transfers only its traced USDT. A wallet that receives 10 stolen ETH and already holds 20,000 USDT of its own can send that USDT anywhere: it is not counted as stolen.
- **First in, first out within an asset.** Outgoing ETH is matched to the earliest traced ETH that arrived before it. FIFO is the most common method in tracing and has legal standing (the rule from *Clayton's Case* for mixed accounts). Proportional ("haircut") attribution is listed as an alternative in [known-limits.md](known-limits.md).
- **Swaps convert at the rate actually received.** If a wallet swaps 10 stolen ETH for 17,500 USDT, it now holds 17,500 stolen USDT, whatever the price of ETH did meanwhile. A partial swap is proportional: 15 ETH swapped (10 stolen, 5 its own) for 30,000 USDT makes 20,000 USDT stolen. A swap into several assets is split by value.
- **ETH and WETH are one asset.** Wrapping is 1:1, and WETH's wrap and unwrap emit no Transfer event, so one side would otherwise be invisible.
- **Starting wallets have no limit.** Everything they send is traced.

Each end point shows two figures:

- **traced**: the coins of the stolen funds that reached it, for example `1,097.92 ETH`, with a USD figure for comparison. Use this for "where did the money go".
- **observed**: all transfers on the traced paths into it, each at its own day's price. Use this as evidence: every transfer is real and linked. Observed can be larger than traced when a wallet also moved its own or other people's money.

Traced coins left in a wallet after its last outgoing transfer are reported under **funds still sitting**.

**Why not dollars.** Counting the stolen funds as a dollar budget fails in two ways that showed up on the demo case. Valued at each day's price, a wallet that received ETH at $3,440 and sent the same ETH on when it was cheaper looked as if it kept hundreds of thousands of dollars. Valued at one fixed price, a wallet could spend its "budget" on unrelated USDT it already held, or on more USDT than a swap actually produced after ETH fell. Counting coins avoids both.

## Stop rules

| Reason | When | Why |
| --- | --- | --- |
| `labelled_service` | The wallet is a known exchange, mixer, bridge or DEX | A service pools many users' funds, so tracing further would follow other people's money |
| `high_activity` | The wallet has too many transactions to ingest in full | Typical of an unlabelled exchange hot wallet, bridge or contract. Same reason as above |
| `dormant` | No outgoing transfers after the funds arrived | The funds appear to remain there |
| `below_threshold` | Funds left only in amounts under the threshold | Dust is not worth following |
| `max_hops` | The hop limit was reached | Funds may move further: raise `--hops` |
| `wallet_cap` | The trace reached its wallet limit (60) | Keeps a trace bounded |

## Funds that come back

Traced money often goes out and comes back: in the demo case a Safe sent 100 ETH back to the wallet that funded it. TraceX tracks the traced funds each wallet holds as **lots** (when they arrived, how much). When funds return to a wallet that was already followed, it gets a new lot and is followed again from that moment, spending only transfers that were not already attributed. Each transfer is attributed once, so nothing is counted twice. Hops are measured as distance from the starting wallets, so a loop does not use up the hop limit: in the demo case the 100 ETH went from the Safe (hop 3) to its owner and back, and is still followed on to Binance. Funds that come back to a wallet beyond the hop limit are reported in a note.

## Swaps are not exits

If a wallet sends one asset and receives another **in the same transaction**, that is a swap (Uniswap, 1inch, any DEX or aggregator). The funds stay with the wallet in the new asset, so TraceX does not treat the DEX as a destination. It converts the traced part of what was sold into the amount actually bought, records the swap (sold, bought, transaction link) and keeps following the wallet's later transfers of the asset it bought. Detection uses the transaction itself, not the DEX's address, so it works with pools and routers that are not in the label list.

With `--asset`, the starting wallets' transfers of that one asset are traced, and swaps out of it are still followed into what was bought.

## Backward tracing (origins)

The mirror image of the forward trace. Starting from a wallet, TraceX reads its incoming transfers **received before it sent the funds on**, and attributes them **last in, first out**: the most recent inflows are taken to have paid for what it sent. The trace stops at the same services: a labelled exchange here means the funds were withdrawn from that exchange, whose records could show who withdrew them. A wallet with no earlier inflows is where the funds first appear.

## Daily prices

Each transfer is valued at the USD price of its own day (DefiLlama's free API, stored in `asset_prices_daily`). Only days that have transfers are fetched: one coin at a time by date range, with a day-by-day fallback. A fixed price misstates the loss: ETH was about $3,400 in June 2024, not the $3,000 reference. `trace` and `origins` fetch missing days automatically. When a day is missing (no network, a new token), the reference price from the `asset_prices` seed is used and the transfer is marked `price_source = 'reference'`.

USD figures are only for ranking flows, the $100 threshold and display. Traced coins are shown in USD at **one day's prices for the whole trace**, by default the day the funds first moved (the theft). `--value-date YYYY-MM-DD` (or `TraceConfig(value_date=...)`) uses another day. Observed values use each transfer's own day's price.

## Tokens

Besides ETH, WETH, stETH, WBTC and the major stablecoins, TraceX prices **any token DefiLlama prices with high confidence** (0.9 or more), checked once per token and cached in `token_price_checks`. In the demo case that brings in the stolen UNI, WOO and LINK. Fake tokens used in address poisoning are marked as spam in `fct_transfers` and ignored: URL-like names ("visit-claim.com"), look-alike symbols with non-ASCII characters (a Cyrillic "ЕТН", invisible marks in "U឵S឵DΤ"), and a well-known symbol such as ETH, USDT or UNI on a contract that is not the real one (`known_tokens` seed). The first run on the demo case listed six such fakes, several copying the exact amounts of the stolen tokens. Tokens with no confident price stay unpriced: the starting wallets' unpriced tokens are **listed with amounts, not followed**, and one can be traced with `--asset`.

## Known case wallets

`--stop-at 0xA 0xB` (or `TraceConfig(stop_at=...)`) marks wallets already known to be part of the case. The trace records reaching them and stops there, with the reason `case_wallet`. Useful backward: starting from an exchange deposit address, `origins --stop-at <theft wallets>` walks back and lands on the theft wallets instead of running past them.

## Relations (observed, not transfers)

Facts about the wallets in a trace that are not transfers along it:

| Relation | How | Why it matters |
| --- | --- | --- |
| **Safe owner** | `getOwners()` and `getThreshold()` read on-chain from each wallet in the trace (cached in `contract_owners`) | If a wallet that moved the funds also signs for the Safe they went into, the two are under shared control. An on-chain fact |
| **First funder** | The first ETH each wallet ever received (from its ingested history) | Who paid a wallet's first gas. A wallet funded by another trace wallet before the stolen funds arrived was set up in advance. A wallet first funded from an exchange points to an account that exchange can identify |

## Observed vs inferred

Transaction proximity alone does not prove common ownership. TraceX keeps the two apart:

- **Observed**: every edge is an on-chain transfer, with its transaction hashes and Etherscan links. Facts anyone can check.
- **Inferred**: judgements drawn from the observed edges, each with a confidence level and the hashes it rests on. An inference never becomes a label.

| Inference | Rule | Confidence |
| --- | --- | --- |
| Likely exchange deposit address | An unlabelled wallet forwarded at least 90% of the traced value it sent to one exchange | Medium |
| Likely bridge deposit address | An unlabelled wallet forwarded at least 90% of the traced value it sent to one cross-chain bridge (for example a one-time Chainflip deposit address sweeping into the Chainflip Vault). The funds most likely left Ethereum | Medium |
| Likely service | An unlabelled wallet is too active to ingest in full | Low |
| Flows converge | Funds traced from different source wallets meet at one wallet (only the meeting point is flagged) | Low |
| Funded by a trace wallet | In a forward trace, a wallet's first ETH came from another wallet in the trace **before** the traced funds arrived. Not used backward, where upstream wallets funding the next one is simply the flow | Medium |
| Exchange funded | A wallet's first ETH came from a labelled exchange: likely a withdrawal | Medium |

## Known limits

- Ethereum mainnet only. Funds that cross a bridge to another chain are reported at the bridge.
- USD values use daily prices for the major assets (ETH, WETH, stETH, WBTC, USDT, USDC, DAI). Other tokens are unpriced.
- Unpriced tokens are not followed unless requested with `asset`, because most of them are spam.
- See [known-limits.md](known-limits.md) for the full list of limits and what could be built next.
- Labels are only as good as the label list (5,100 addresses from Dune Spellbook and a hand-checked list): an exchange missing from it is caught by the high-activity rule, not by name.

## Tests

`tests/scenario.py` builds a synthetic theft case covering every rule: a split, a deposit address forwarding to an exchange, a mixer, dormant funds, dust, a spam token, a transfer made before the stolen funds arrived, flows from two theft wallets meeting, a busy unlabelled service, a one-time Chainflip deposit address sweeping into the Chainflip Vault, and a hop wallet that later moves $5M of unrelated money (the budget rule must cap its attribution at the $299k it received), funds sent out and back to a wallet that is followed again, a Uniswap swap from ETH to USDT followed through to Kraken, a Safe owned by the wallet that funded it, gas paid in advance by a theft wallet, and a wallet first funded from Binance. A backward test traces a deposit address back to the two victims. Each feature was checked by switching it off and confirming its test fails. `tests/test_engine_db.py` runs it end to end: ingest, `dbt build` with all data tests, then trace.
