# Known limits and next steps

TraceX is honest about what it does not do. In forensics a wrong attribution can point at the wrong person, so these limits are stated rather than hidden. Each one is a clear next step.

## Method

| Limit | Effect | Next step |
| --- | --- | --- |
| **Deposit-address checks are simple** | "Likely deposit address" rests on one rule: an unlabelled wallet forwarded at least 90% of the traced value it passed on to one exchange or bridge. A personal wallet that happens to send everything to an exchange would also match | Add the checks investigators use: many unrelated senders, full sweeps soon after each deposit, gas paid by the exchange. Raise or lower confidence from them |
| **Tokens without a confident price** | Tokens DefiLlama does not price with high confidence are listed, not followed, unless named with `--asset`. Most are spam, but a new or illiquid real token is missed | A second price source, or the token's own DEX pool price |
| **No time window** | A hop wallet's transfer months later can still spend its traced budget | An optional window (for example 30 days after the funds arrived), the way investigators bound a trace |
| **Top 5 flows per wallet** | A peel chain, where small amounts are split off at each step, can fall outside the top 5 | Raise `--top`, or add a peel-chain detector that follows a wallet's change output |
| **One attribution method per direction** | First in, first out forward and last in, first out backward, per asset. Proportional ("haircut") attribution, where every transfer out of a mixed wallet is part stolen, is not offered | Make the method a setting so an investigator can compare results |
| **Swaps paid out in a later transaction** | Intent-based and limit-order swaps (CoW Swap, 1inch Fusion, UniswapX) pay the bought asset in a separate transaction, often from a solver. TraceX sees the sold asset reach the DEX or settlement contract and stops there | Recognise the settlement contracts and match the later payout to the order |
| **Swap proceeds sent to another wallet** | When a swap's output goes to a different wallet in the same transaction, TraceX only ingests the swapping wallet's own transfers, so it never sees the other wallet receive it | Read the transaction's full transfer logs (Etherscan's transaction receipt) for swaps through known routers |
| **Gas is not a transfer** | ETH spent on gas leaves no transfer record, so a wallet's traced ETH can be overstated by the gas it paid, usually a fraction of a percent | Subtract gas from each wallet's ETH lots using the transactions' gas fees |

## Coverage

| Limit | Effect | Next step |
| --- | --- | --- |
| **Ethereum mainnet only** | No Arbitrum, Base, BSC or other chains. Funds that bridge out are reported at the bridge (for example Chainflip) and not followed to Bitcoin or Solana | The Etherscan v2 API covers 60+ EVM chains with the same key, so other EVM chains are mostly configuration. Following bridge swaps needs each bridge's own API |
| **NFTs are not ingested** | Stolen NFTs, or value moved through NFT sales, are invisible | Add Etherscan's `tokennfttx` and `token1155tx` endpoints to ingestion |
| **Static label list** | Labels are a Dune Spellbook snapshot (about 5,100 exchanges and bridges) plus a hand-checked list. A new exchange wallet is only caught by the high-activity rule | A live label source (Arkham or Etherscan labels, both paid APIs) and a way to add labels from the dashboard |
| **Big wallets are not ingested in full** | Wallets with more than 5,000 transfers per endpoint during a trace are treated as services | Higher limits or a warehouse source (BigQuery's public Ethereum dataset) for large wallets |
| **Safe owners only** | Shared control is read for Safe multisigs. Other smart-contract wallets (Argent, ERC-4337 accounts) and contract deployers are not checked | Add deployer lookups and the common smart-account owner calls |

## Wallet profile

| Limit | Effect | Next step |
| --- | --- | --- |
| **Holdings are computed from transfers** | Exact for ERC-20 tokens and for ETH (gas is subtracted and the result is checked against the live balance). Rebasing tokens such as stETH drift, and a wallet too busy to ingest in full shows partial figures | Read live token balances for the top holdings |
| **Beacon chain withdrawals and block rewards are not ingested** | A validator or builder wallet's ETH balance would not match the chain; the profile flags the mismatch | Add Etherscan's withdrawal and block-reward endpoints |

## Operations

| Limit | Effect | Next step |
| --- | --- | --- |
| **Etherscan free tier** | 3 calls per second and 1,000 rows per call, so a deep trace takes minutes | A paid key, or parallel ingestion within the limit |
| **Point-in-time evidence** | A report shows what the chain and the label list said when it ran. It does not snapshot the label list it used | Store the label list version and a hash of the evidence with each report |
