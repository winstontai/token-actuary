# Token Actuary MCP server

Any MCP client (Claude Desktop, Claude Code, other agents) can call Token Actuary's
survival-statistics tools over stdio.

```powershell
python run_mcp.py          # serve on stdio (normally the MCP client starts it)
python run_mcp.py --list   # self-check: start the server as a subprocess and list its tools
npx @modelcontextprotocol/inspector python run_mcp.py   # optional: interactive inspector
```

Needs `COINGECKO_API_KEY` in `.env` (loaded automatically from the project root).
It does not need the Telegram or Anthropic keys.

## Tools

| Tool | Arguments | Returns |
|---|---|---|
| `get_survival_odds` | `query`, `network?` | `SurvivalOdds`: status, the past tokens it is compared with, what $1 in them became and how many doubled (`money`), chance it halves (`drop_half`) and chance it survives (`conditional_alive`) over 7/30/90 days, warnings, sources, plus `display` percentages |
| `due_diligence` | `query`, `network?` | `DDMemo`: memo markdown, facts with sources, survival odds, default insurance quote, `lore` (why it was made, and who says so) and `trend` |
| `explain_move` | `query`, `network?`, `threshold_pct?` | `MoveNote` (+ `moved: true`), or `{moved: false}` |
| `insurance_quote` | `query`, `coverage_usd`, `days?` (30), `network?` | `InsuranceQuote`: death probability and premium in USD |
| `check_wallet` | `wallet`, `network?` (solana) | `{holdings: [Holding], warnings: [ExitWarning]}` |
| `hot_narratives` | `theme?` | `{themes: [Narrative], same_name_different_coins}`: stories that hot coins share, new ones first, with how much more common than usual they are, their coins, how many are up, how many already crashed and how many were left out for staged trading |
| `price_check` | `query`, `quoted_price_usd`, `network?`, `warn_pct?` (2), `block_pct?` (8) | `{verdict: allow/warn/block, deviation_pct, market_price_usd, reason, sources}` |

`query` is a ticker, name, CoinGecko id, contract/mint address, or a CoinGecko, GeckoTerminal or DEX Screener link. `network` is a
GeckoTerminal network id (`solana`, `eth`, `base`, ...). Every result is
JSON from `contracts.to_dict`. If CoinGecko can't be reached the tool returns an error, never a guess.

## Claude Desktop

Add to `%APPDATA%\Claude\claude_desktop_config.json` (Windows) or
`~/Library/Application Support/Claude/claude_desktop_config.json` (macOS), then restart Claude Desktop:

```json
{
  "mcpServers": {
    "token-actuary": {
      "command": "python",
      "args": ["/full/path/to/token-actuary/run_mcp.py"]
    }
  }
}
```

## Claude Code

```powershell
claude mcp add token-actuary -- python /full/path/to/token-actuary/run_mcp.py
```

or in a project's `.mcp.json`:

```json
{
  "mcpServers": {
    "token-actuary": {
      "command": "python",
      "args": ["/full/path/to/token-actuary/run_mcp.py"]
    }
  }
}
```

On Windows write the path with double backslashes. If `python` isn't found, use its full path.

Then ask, for example: "Use token-actuary to check whether a quote of $0.0021 per
BONK is sane, and what its 90-day survival odds are."
