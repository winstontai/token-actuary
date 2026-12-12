"""Start the Token Actuary MCP server on stdio.

    python run_mcp.py            # serve (an MCP client launches this)
    python run_mcp.py --list     # print the tools and exit (self-check)
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _list_tools() -> None:
    import asyncio

    from mcp.client.client import Client
    from mcp.client.stdio import StdioServerParameters

    async def go():
        params = StdioServerParameters(command=sys.executable, args=[str(Path(__file__).resolve())])
        async with Client(params) as client:
            result = await client.list_tools()
            for t in result.tools:
                print(f"- {t.name}({', '.join(t.input_schema.get('properties', {}))})")
    asyncio.run(go())


if __name__ == "__main__":
    if "--list" in sys.argv:
        _list_tools()
    else:
        from actuary.interfaces.mcp_server import main
        main()
