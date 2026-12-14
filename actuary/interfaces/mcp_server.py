"""Token Actuary MCP server (stdio), built on the official `mcp` SDK (v2 `MCPServer`,
formerly FastMCP). Entry point: `python run_mcp.py`.

Every tool returns `contracts.to_dict(...)` JSON. stdout belongs to the MCP protocol:
log to stderr only.
"""
from __future__ import annotations

import logging
import sys
from typing import Annotated, Any

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .. import cg
from . import tools

log = logging.getLogger(__name__)

INSTRUCTIONS = (
    "Token Actuary prices the risk of long-tail crypto tokens with survival statistics from thousands "
    "of historical launches (e.g. 'of 171 past coins that looked like this one, 8% halved or died within 30 days'). "
    "Tokens can be given as a ticker, CoinGecko id or contract address. Call price_check before "
    "executing a swap; call get_survival_odds or due_diligence before recommending a buy. "
    "Results with is_stub=true are demo data from a part that is not live yet. Quote numbers only "
    "from tool results, keep their source links, and show the `attribution` line next to them."
)

ATTRIBUTION = "Powered by [CoinGecko API](https://www.coingecko.com/en/api/)"

mcp = MCPServer("token-actuary", instructions=INSTRUCTIONS)

Query = Annotated[str, Field(description=tools.PARAM_DOCS["query"])]
Network = Annotated[str | None, Field(description=tools.PARAM_DOCS["network"])]


async def _run(fn, *args) -> dict[str, Any]:
    # Part APIs are synchronous and do network I/O: keep the event loop free.
    try:
        return {**await anyio.to_thread.run_sync(fn, *args), "attribution": ATTRIBUTION}
    except tools.ToolInputError as exc:
        raise ToolError(str(exc)) from exc   # shown to the calling agent so it can fix its arguments
    except (cg.DataUnavailable, cg.CoinGeckoError) as exc:
        raise ToolError("CoinGecko is not answering right now, so there is no result. This says nothing about the "
                        "token's risk. Try again in a few minutes.") from exc


@mcp.tool(description=tools.DESCRIPTIONS["get_survival_odds"])
async def get_survival_odds(query: Query, network: Network = None) -> dict[str, Any]:
    return await _run(tools.get_survival_odds, query, network)


@mcp.tool(description=tools.DESCRIPTIONS["due_diligence"])
async def due_diligence(query: Query, network: Network = None) -> dict[str, Any]:
    return await _run(tools.due_diligence, query, network)


@mcp.tool(description=tools.DESCRIPTIONS["explain_move"])
async def explain_move(
    query: Query,
    network: Network = None,
    threshold_pct: Annotated[float, Field(description=tools.PARAM_DOCS["threshold_pct"], ge=0)] = 0.0,
) -> dict[str, Any]:
    return await _run(tools.explain_move, query, network, threshold_pct)


@mcp.tool(description=tools.DESCRIPTIONS["insurance_quote"])
async def insurance_quote(
    query: Query,
    coverage_usd: Annotated[float, Field(description=tools.PARAM_DOCS["coverage_usd"], gt=0)],
    days: Annotated[int, Field(description=tools.PARAM_DOCS["days"], ge=1, le=365)] = 30,
    network: Network = None,
) -> dict[str, Any]:
    return await _run(tools.insurance_quote, query, coverage_usd, days, network)


@mcp.tool(description=tools.DESCRIPTIONS["check_wallet"])
async def check_wallet(
    wallet: Annotated[str, Field(description=tools.PARAM_DOCS["wallet"])],
    network: Annotated[str, Field(description=tools.PARAM_DOCS["wallet_network"])] = "solana",
) -> dict[str, Any]:
    return await _run(tools.check_wallet, wallet, network)


@mcp.tool(description=tools.DESCRIPTIONS["hot_narratives"])
async def hot_narratives(
    theme: Annotated[str | None, Field(description=tools.PARAM_DOCS["theme"])] = None,
) -> dict[str, Any]:
    return await _run(tools.hot_narratives, theme)


@mcp.tool(description=tools.DESCRIPTIONS["price_check"])
async def price_check(
    query: Query,
    quoted_price_usd: Annotated[float, Field(description=tools.PARAM_DOCS["quoted_price_usd"], gt=0)],
    network: Network = None,
    warn_pct: Annotated[float, Field(description=tools.PARAM_DOCS["warn_pct"], gt=0)] = 2.0,
    block_pct: Annotated[float, Field(description=tools.PARAM_DOCS["block_pct"], gt=0)] = 8.0,
) -> dict[str, Any]:
    return await _run(tools.price_check, query, quoted_price_usd, network, warn_pct, block_pct)


def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    log.info("token-actuary MCP server starting on stdio")
    mcp.run("stdio")
