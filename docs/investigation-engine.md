# Investigation engine

`tracex/engine/trace.py` follows stolen or suspicious funds forward from one or more wallets, the way an investigator does by hand on Etherscan, and returns observed paths, ranked destinations and clearly separated inferences.

## How a trace runs

1. **Hop 0** is the source wallet(s).
2. For each wallet, TraceX makes sure its history is ingested (fetching it on demand), then reads its outgoing transfers **made after the traced funds arrived**.
3. **A wallet cannot pass on more traced funds than it received** (see the budget rule below). Only the part of its outgoing transfers covered by its budget is part of the trace.
4. The traced amounts are grouped by recipient and asset, ranked by approximate USD value, and the **top 5 above $100** are followed.
5. Each recipient becomes a wallet at the next hop, up to **3 hops** by default.
6. The trace stops at a wallet when one of the stop rules below applies. That wallet becomes a **destination**.

## The budget rule (first in, first out)

Without it, a trace overstates what reached each destination. A hop wallet that received $300k of stolen funds may later move $5M of unrelated money, and summing all its later transfers would attribute that $5M to the theft. This happened on the first real trace: one destination was credited with about $41M from a theft of about $4M.

So each wallet gets a budget equal to the traced funds it received. Its outgoing transfers spend that budget in time order. When the budget is spent, its later transfers are its own activity and are not followed. Source wallets have no budget: everything they send is traced.

Each destination shows two numbers:

- **traced**: the share of the stolen funds attributed to it. Use this for "where did the money go".
- **observed**: the total of the on-chain transfers on the traced paths into it. Use this for evidence: every transfer is real and linked.

Budget left over in a wallet after its last outgoing transfer is reported under **funds still sitting**.

The budget is counted in approximate USD across assets, or in native units when tracing one asset with `--asset`. First in, first out is the simplest of the standard attribution methods (others are proportional "haircut" and last in, first out). It treats money as interchangeable once it lands in a wallet, which is how investigators reason about a wallet with mixed funds.

## Stop rules

| Reason | When | Why |
| --- | --- | --- |
| `labelled_service` | The wallet is a known exchange, mixer, bridge or DEX | A service pools many users' funds, so tracing further would follow other people's money |
| `high_activity` | The wallet has too many transactions to ingest in full | Typical of an unlabelled exchange hot wallet, bridge or contract. Same reason as above |
| `dormant` | No outgoing transfers after the funds arrived | The funds appear to remain there |
| `below_threshold` | Funds left only in amounts under the threshold | Dust is not worth following |
| `max_hops` | The hop limit was reached | Funds may move further: raise `--hops` |
| `wallet_cap` | The trace reached its wallet limit (60) | Keeps a trace bounded |

Wallets already visited are not expanded twice, so loops end.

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

## Known limits

- Ethereum mainnet only. Funds that cross a bridge to another chain are reported at the bridge.
- USD values use approximate reference prices, to rank flows only. Reports show native amounts.
- Unpriced tokens are not followed unless requested with `asset`, because most of them are spam.
- Swaps are not followed through: if a hop wallet swaps stolen ETH for USDT, the USDT it later sends is valued in USD, so the budget still applies, but the swap itself is not drawn as a step.
- Labels are only as good as the label list (5,100 addresses from Dune Spellbook and a hand-checked list): an exchange missing from it is caught by the high-activity rule, not by name.

## Tests

`tests/scenario.py` builds a synthetic theft case covering every rule: a split, a deposit address forwarding to an exchange, a mixer, dormant funds, dust, a spam token, a transfer made before the stolen funds arrived, flows from two theft wallets meeting, a busy unlabelled service, a one-time Chainflip deposit address sweeping into the Chainflip Vault, and a hop wallet that later moves $5M of unrelated money (the budget rule must cap its attribution at the $299k it received). `tests/test_engine_db.py` runs it end to end: ingest, `dbt build` with all data tests, then trace.
