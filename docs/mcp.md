# MCP server (Claude Desktop)

TraceX speaks the Model Context Protocol, so an AI agent such as Claude Desktop can run investigations with it in plain language.

```bash
uv run python -m tracex.mcp_server      # stdio: this is how Claude Desktop starts it
```

## Tools

| Tool | Answers |
| --- | --- |
| `get_wallet_transaction_history` | What did this wallet send and receive? (newest first, with links) |
| `get_wallet_counterparties` | Who does this wallet deal with, by value? |
| `get_transaction_timeline` | In what order did things happen? (oldest first) |
| `trace_fund_movements` | Where did the money go (forward), or where did it come from (backward)? |
| `trace_multi_hop_transactions` | How did funds get from wallet A to wallet B, step by step? |
| `generate_investigation_report` | A full evidence-backed report in Markdown |
| `get_wallet_profile` | A wallet at a glance: holdings (ETH checked on-chain), counterparties by entity, swaps, contract calls |
| `analyze_wallet_graph` | Graph analytics: key intermediaries, wallets shared by several routes, hubs, frequent pairs |

## Resources and prompts

| Resource | Content |
| --- | --- |
| `tracex://methodology` | How TraceX follows funds (the engine rules) |
| `tracex://limits` | Known limits and next steps |
| `tracex://wallet/{address}` | What TraceX already knows about a wallet |

| Prompt | Use |
| --- | --- |
| `investigate_theft` | Trace stolen funds and write up the findings |
| `explain_wallet` | Describe what a wallet does |
| `source_of_funds` | Trace where a wallet's money came from |

The server also sends Claude **instructions** on reporting: keep observed facts (with links) apart from inferences, quote traced amounts, explain that a service's records (not the chain) identify account holders, and never name or guess a person.

## Validation

A real Claude Desktop session was checked figure by figure against the backend: see [ai-validation.md](ai-validation.md).

## Errors

Tools never return stack traces. A bad address, a bad option, an unready database or unavailable data providers each come back as one clear sentence Claude can relay or act on, for example *"'hello' is not an Ethereum address (expected 0x followed by 40 hex characters)."* Logs go to stderr, because stdout carries the MCP messages.

## Connect Claude Desktop (Windows, project in WSL)

Open Claude Desktop, then **Settings → Developer → Edit Config**, and add TraceX to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "tracex": {
      "command": "wsl.exe",
      "args": ["bash", "-lc", "cd /mnt/c/Users/johnb/tracex && uv run python -m tracex.mcp_server"]
    }
  }
}
```

Restart Claude Desktop. TraceX's tools appear under the tools icon in the chat box. On macOS or Linux, use `"command": "uv"` and `"args": ["--directory", "/path/to/tracex", "run", "python", "-m", "tracex.mcp_server"]`.

Try: *"Use TraceX to trace where the funds from 0x8c6525dba109111b47b8264540e23f1f04e5581d and 0xe925c31d47d1abc41bd8a407e027302ac8c4dcef went, 6 hops, valued at 2024-06-17. Then show the path to Binance with evidence."*
