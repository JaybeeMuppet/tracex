# Validating the AI's answers against the backend

The capstone asks teams to "validate AI-generated responses against backend results". TraceX's rule is that the AI never calculates anything authoritative: every amount, path and inference comes from the deterministic engine, and Claude only chooses which tools to call and explains the results. This page checks that this held in a real session.

## The session

Claude Desktop, connected to the TraceX MCP server, was asked:

> Use TraceX to trace where the funds from 0x8c6525dba109111b47b8264540e23f1f04e5581d and 0xe925c31d47d1abc41bd8a407e027302ac8c4dcef went, 6 hops, valued at 2024-06-17. Then show me the path to Binance with evidence.

It called `trace_fund_movements` once and `trace_multi_hop_transactions` twice (once per starting wallet), then wrote its answer. The same trace was run from the command line with identical settings:

```bash
uv run python -m tracex trace 0x8c6525dba109111b47b8264540e23f1f04e5581d 0xe925c31d47d1abc41bd8a407e027302ac8c4dcef --hops 6 --value-date 2024-06-17
```

## Figures compared

| End point | Claude's answer | Backend (CLI) | Match |
| --- | --- | --- | --- |
| Binance hot wallet 0x28c6…1d60 | 548,956 USDT + 1,097.92 ETH, $4,523,976 | 548,956.4015 USDT, 1,097.9216 ETH, ~$4,523,976 | ✅ |
| Chainflip (bridge) | 13.365 ETH + 828 USDT, $49,218 | 13.3650 ETH, 827.6822 USDT, ~$49,218 | ✅ |
| Bitrefill | 4,434 USDT, $4,432 | 4,433.7300 USDT, ~$4,432 | ✅ |
| Coinbase | 959 USDT, $958 | 958.8459 USDT, ~$958 | ✅ |
| Unlabelled busy wallet 0x0166…49ee | 563 USDT, $563 | 562.9900 USDT, ~$563 | ✅ |
| Shared control | 0x671f is one of two required signers on Safe 0xd4c6 | Relation: owner of Safe 0xd4c6 (2 of 2) | ✅ |
| Likely Binance deposit addresses | 0x9d1d and 0x8776, medium confidence, "not proof" | Inferences on 0x9d1d and 0x8776, medium | ✅ |

Every transaction link Claude quoted for the path to Binance came from the `trace_multi_hop_transactions` output; none were invented. Claude kept observed facts (transfers, Safe ownership) apart from inferences (deposit addresses) and said that Binance and Chainflip, not the blockchain, could identify the account holders, as the server's instructions ask.

## What the check found, and what changed

Claude also flagged things to check before relying on the result. Two of them came from gaps in what the tools returned, not from the engine being wrong:

| Claude's warning | Cause | Change made |
| --- | --- | --- |
| "The Binance figure ($4.52M) is higher than the total for the whole trace ($4.41M)" | Correct numbers: the stolen UNI and WOO were swapped six months later at higher prices, and TraceX converts at the swap's real rate. The tool output did not say so. | Summaries and reports now include a plain explanation (`reading_the_numbers`) whenever end points exceed the starting total. |
| "The Safe received 1,198 ETH but only about 1,098 is traced; roughly 100 ETH came from somewhere else" | Not new money: 100 ETH went from the Safe to its owner 0x671f and back. Observed totals count each arrival; traced counts the coins once. | Summaries now list such `loops` explicitly, so an agent does not guess. |
| "Ignore the direct 0x671f → 0x8776 link, only 0.087 ETH" | A correct reading of the evidence. | None needed. |
| "LINK and LQTY reached 0x671f but don't appear in the swap list" | A fair open question for the investigation. | Kept as a lead. |

## How to repeat this check

1. Run a trace from the CLI or the dashboard and keep its output (`--json trace.json`).
2. Ask Claude Desktop the same question with the same settings (wallets, hops, value date).
3. Compare each end point's traced amounts and the evidence links. Amounts must match to the coin; any difference means the agent used different settings or misread a tool result.
