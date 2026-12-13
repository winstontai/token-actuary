# Token Actuary

An AI agent that tells you how long tokens like yours tend to live.

- **Ask about a token** → due-diligence memo led by survival odds from thousands
  of past launches, plus red flags and comparables.
- **Ask what insuring it would cost** → the risk as a pretend "rug insurance" fee
  (nothing is sold).
- **A token moves sharply** → "why did it move" note with sources, and what the
  move means for its survival odds.
- **You hold a token** → the wallet watcher warns when it starts to look like the
  tokens that died.
- **Other agents** can call the same tools over MCP before they trade.

Built on CoinGecko Pro API data (onchain megafilter, pool OHLCV, token info,
inactive coins) and Claude.

## Setup

```
pip install -r requirements.txt
cp .env.example .env   # fill in keys
python scripts/smoke.py
```

## Layout

```
actuary/
  contracts.py   shared dataclasses every part exchanges
  cg.py          CoinGecko Pro client (throttled, retries)
  llm.py         Claude wrapper
  survival/      survival model + insurance quote
  dd/            due-diligence memo
  moves/         move detection + "why did it move"
  watcher/       wallet holdings + exit warnings
  interfaces/    Telegram bot + MCP server
scripts/         data pulls, model fitting, smoke test
```
