# Token Actuary

**Rug checkers tell you what a token looks like. Token Actuary tells you what happened to the last few hundred that looked the same.**

A Telegram agent for people who buy long-tail Solana tokens. Send it a ticker, a contract address or a link. It finds
past tokens of the same size, age and trading volume in CoinGecko's history, dead ones included, and answers in money:
*"$100 in past tokens like this typically became $32 after 7 days and $10 after 30."* Then it watches your wallet and
messages you when something you hold doubles, crashes or starts to go wrong.

**Try it: [@frenlyscoutbot](https://t.me/frenlyscoutbot)** on Telegram. Send `WIF`, or paste a DEX Screener link.

| A launch with no red flags | An established coin |
|---|---|
| ![TWO: no red flags, $100 typically became $10 in 30 days](docs/img/1-new-token.png) | ![WIF: $100 typically became $92 in 30 days](docs/img/2-ticker.png) |
| **A wallet** | **Another agent, over MCP** |
| ![A wallet with two risky tokens](docs/img/3-wallet.png) | ![price_check blocks a bad quote](docs/img/4-mcp.png) |
| **What people are buying today** | |
| ![Stories found in the hot coins, with how many already crashed](docs/img/5-narratives.png) | |

The pictures are live answers drawn by [`scripts/screenshots.py`](scripts/screenshots.py). The first one is the point of
the project: every usual check on that token passes, but of the 95 launches that looked like it, the typical one turned
$100 into $10 within a month. 17% doubled first. Only 7% were still up at the end.

## What it does

- **Checks a token**: what $100 became in past tokens like it, how many doubled, the chance it halves or dies, red flags,
  holders, liquidity. The live figures link to their source.
- **Tells its lore**: why the coin was made, from CoinGecko, from what its maker wrote into the token, or from the X or
  Reddit post it was made after. Sales talk ("1000x") is left out, and a maker's words are marked as theirs.
- **Says if it is trending**: its place on CoinGecko's trending lists, or a last hour far busier than its usual one.
- **Shows what people are buying today and why** (`/narratives`): Year of the Goat, Bitcoin runes, quantum. It groups a few
  hundred hot coins by what their names share, and compares that with the 20,000 active coins on CoinGecko, so ten quantum coins
  are news and ten cats are not. Coins whose trading is acted out by bots are left out first: nobody but buyers, the
  same wallets buying and selling the same amount, $1 trades, or a price that only goes up. On 14 Dec 2026 about half of the hot
  coins were left out this way, or for being under an hour old or no longer traded. It also says how many coins of each story already crashed, and which names several different coins share.
- **Watches wallets by itself** (`/watch`, Solana wallets): looks every 10 minutes and messages you once when a holding crashes,
  loses its liquidity, gets clearly riskier, or makes a big move, with the likely reasons. Holdings under $10 are skipped, and
  the risk check covers the 15 biggest, not counting SOL and dollar coins.
- **Speaks up when you are winning**: when a holding doubles, it says what past ones did next. Of 254 launches that
  doubled, 68% had lost all of that profit 30 days later.
- **Checks a swap price** (`/price WIF 0.12`) against CoinGecko's onchain price: allow, warn or block.
- **Puts the risk in dollars** (`/insure WIF 500 30`): what covering $500 would cost if such insurance existed. Nothing is sold.
- **Serves other agents**: the same tools over MCP, so a trading agent can ask before it buys. See [MCP.md](actuary/interfaces/MCP.md).

## Are the odds any good?

They are counts, not guesses by an AI. The tables come from **8,105 Solana launches** and **6,705 coins drawn at random
from CoinGecko's active and delisted coins**. "Dies" means a week with almost no trading, or 99% below its peak.

Tested on tokens the tables had not seen, 30 days ahead. First the money ("typical" is the middle result, before fees):

| | check-ins | $100 typically became, predicted | what happened | doubled, predicted | what happened |
|---|---|---|---|---|---|
| Solana launches, unseen tokens | 5,039 | $53 | $59 | 13.4% | 13.0% |
| Solana launches, learning only from older launches | 2,454 | $56 | $57 | 13.9% | 12.8% |
| Listed coins, unseen tokens | 73,018 | $89 | $90 | 8.4% | 8.3% |
| Listed coins, learning only from the past, judged on the last 12 months | 11,295 | $91 | $92 | 8.6% | 5.4% |

Then the risk:

| | check-ins | halved or died, predicted | what happened |
|---|---|---|---|
| Solana launches, unseen tokens | 5,039 | 94.0% | 94.4% |
| Solana launches, learning only from older launches | 2,454 | 97.2% | 93.5% |
| Listed coins, unseen tokens | 73,018 | 39.2% | 39.0% |
| Listed coins, learning only from the past, judged on the last 12 months | 11,295 | 48.8% | 45.5% |

The averages hide misses: in the last test, coins given a 60-80% chance of halving did so 64% of the time, not 72%, and
fewer coins doubled than the past suggested. A launch whose liquidity is gone counts as $0 after its last real trade,
because its last price is one nobody could sell at. All tables, misses and limits are in [FINDINGS.md](actuary/survival/FINDINGS.md). When fewer than 30 comparable tokens exist, the bot
says it doesn't know instead of giving a number.

## Run it

Python 3.13 and a CoinGecko Pro API key (Analyst plan or higher).

```
pip install -r requirements.txt
cp .env.example .env        # put your CoinGecko key in it
python ask.py WIF           # the full check in your terminal, no Telegram needed
python ask.py https://dexscreener.com/solana/<pair>
python ask.py odds BONK
python ask.py narratives
python ask.py <solana wallet>
python -m pytest            # 404 tests, no keys or network needed
```

**Telegram bot:** get a token from [@BotFather](https://t.me/BotFather), put it in `.env` as `TELEGRAM_BOT_TOKEN`, then
`python run_bot.py`. Run one copy per bot token.

**MCP server:** `python run_mcp.py --list` shows the tools. [MCP.md](actuary/interfaces/MCP.md) has the Claude Desktop and Claude Code setup.

**On a server:** the [`Dockerfile`](Dockerfile) runs the bot. It opens no port. Keep `/data` on a disk that survives
restarts, because it holds the watched wallets.

**Claude is optional.** With `ANTHROPIC_API_KEY` set, the bot also answers longer questions ("why did WIF drop, and
should I worry?") using the same tools, and lists any number in its reply that it can't trace to their results. It also
writes the lore in plain words, looking it up on a few known sites (Wikipedia, Know Your Meme, crypto news). Without a
key you read the original text. Spending stops at $1 a day by default.

## How CoinGecko API is used

Without it there is no product: the odds, the checks and the alerts are all CoinGecko data, through the REST API
([`actuary/cg.py`](actuary/cg.py)).

| For | Endpoints |
|---|---|
| Past launches, dead ones included | `/onchain/pools/megafilter` by pool age, `/onchain/networks/{n}/tokens/multi`, `/onchain/networks/{n}/pools/{p}/ohlcv/day`, `/onchain/networks/{n}/tokens/{t}/info`, `/coins/{id}/market_chart/range` |
| Past listed coins | `/coins/list` (active and `status=inactive`), `/coins/{id}/market_chart` |
| Finding the token you mean | `/search`, `/onchain/search/pools`, `/coins/list` with platforms, `/onchain/networks` |
| Red flags | `/onchain/networks/{n}/tokens/{t}/info`, `/top_holders`, `/pools`, `/coins/{id}`, `/coins/markets` |
| Lore | `/coins/{id}`, `/onchain/networks/{n}/tokens/{t}/info` |
| Is it trending | `/search/trending`, `/onchain/networks/{n}/trending_pools`, `/onchain/networks/{n}/tokens/{t}/pools` |
| What people are buying | `/onchain/pools/megafilter` across networks (trending, busiest, biggest, rising), `/coins/list` |
| Why did it move | `/insights`, `/coins/categories`, `/onchain/categories/{id}/pools`, `/onchain/networks/{n}/pools/{p}/trades` and `/ohlcv/hour`, `/onchain/networks/{n}/trending_pools`, `/coins/top_gainers_losers` |
| Wallet alerts | `/onchain/simple/networks/solana/token_price/{t}`, `/simple/token_price/solana`, `/onchain/networks/{n}/tokens/multi`, `/pools/multi` and `/tokens/{t}/pools` |
| Swap price check | `/onchain/simple/networks/{n}/token_price/{t}`, `/simple/price` |

`status=inactive` and the pool-age filter matter most: a list of coins that still trade would hide every failure. All
requests share one daily budget, and its last fifth is kept for wallet alerts, so a busy day of questions can't silence them.

## How Solana is used

- **The odds for new tokens are made from Solana launches**: 8,105 of them, sampled by launch time and not by success.
- **Wallets**: balances are read from Solana itself (SPL Token and Token-2022 accounts over RPC), then priced and checked.
  Only the public address is needed. The bot never asks for a key or a signature.
- **Solana risks**: live mint and freeze authority, holder concentration, pool liquidity.

## Built to be left alone

- **No invented numbers.** In token checks, lore and alerts Claude only words things: a text with a number or link that isn't
  in the data is thrown away and the plain version is sent. In a free conversation the answer is kept, and any number above 3
  that can't be traced to the data is listed under it as unverified.
- **An outage is not a verdict.** If CoinGecko doesn't answer, the bot says so instead of showing low risk.
- **Alerts arrive once.** They are written to disk before sending and retried for a day if Telegram is down.
- **Strangers are expected.** Token names can't become links, mentions or fake verdicts; there are limits per person, and
  daily caps on CoinGecko and Claude use.

## Layout

```
ask.py, run_bot.py, run_mcp.py   terminal, Telegram, MCP
actuary/survival/                past-token tables and odds
actuary/dd/                      token lookup, red flags, lore and trend
actuary/narratives.py            what people are buying today
actuary/staged.py                spots trading acted out by bots
actuary/moves/                   big moves and their likely reasons
actuary/watcher/                 wallets and alerts
actuary/interfaces/              Telegram, MCP and Claude, all on the same tools
scripts/                         data pulls, table fitting, pictures
```

Built from scratch during the hackathon (December 2026).

Not financial advice: past tokens don't promise anything about this one. Data powered by
[CoinGecko API](https://www.coingecko.com/en/api/). This project is not affiliated with or endorsed by CoinGecko.
