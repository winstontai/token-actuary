"""Draw the README pictures from live answers: the real functions run, their HTML is put in a chat bubble and
photographed with headless Chrome. Nothing in them is typed by hand except the questions.

    python scripts/screenshots.py <token link> <wallet>
"""
import asyncio
import json
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from actuary.interfaces import render, tools  # noqa: E402

CHROME = next((p for p in ("C:/Program Files/Google/Chrome/Application/chrome.exe", "/usr/bin/google-chrome",
                           "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome") if Path(p).exists()), "chrome")
CSS = """*{box-sizing:border-box}body{margin:0;background:#e4ebf1;font:17px/1.42 'Segoe UI',Roboto,sans-serif,'Segoe UI Emoji';color:#16202a;
width:640px;padding:22px}.q,.a{border-radius:16px;padding:11px 16px;margin:0 0 12px;max-width:92%;width:fit-content;overflow-wrap:anywhere}
.q{background:#d8f3cf;margin-left:auto}.a{background:#fff;white-space:pre-wrap}a{color:#1a73c7;text-decoration:none}
.more{color:#1a73c7;border-left:3px solid #1a73c7;background:#eef5fb;border-radius:4px;padding:4px 10px;margin:8px 0 6px;display:block}
pre{margin:0;font:14px/1.5 Consolas,monospace;white-space:pre-wrap}.note{color:#5d6b78;font-size:13px;text-align:center}"""


def bubble(html: str) -> str:
    start, end = html.find("\n<blockquote"), html.find("</blockquote>")
    if start >= 0:                                    # Telegram shows this part folded until it is tapped
        html = html[:start] + '<span class="more">▸ Details</span>' + html[end + len("</blockquote>"):]
    return f'<div class="a">{html}</div>'


def shoot(name: str, body: str, height: int) -> None:
    stamp = datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M UTC")
    page = f'<meta charset="utf-8"><style>{CSS}</style>{body}<div class="note">Live answer, {stamp}</div>'
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        src = Path(tmp) / "p.html"
        src.write_text(page, encoding="utf-8")
        out = ROOT / "docs" / "img" / f"{name}.png"
        subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars", f"--user-data-dir={tmp}/c",
                        "--force-device-scale-factor=2", f"--window-size=640,{height}", f"--screenshot={out}",
                        src.as_uri()], check=True, capture_output=True, timeout=90)
        print(out.name, out.stat().st_size // 1024, "KB")


async def mcp_call(tool: str, args: dict) -> dict:
    from mcp.client.client import Client
    from mcp.client.stdio import StdioServerParameters
    async with Client(StdioServerParameters(command=sys.executable, args=[str(ROOT / "run_mcp.py")])) as client:
        return json.loads((await client.call_tool(tool, args)).content[0].text)


def main(link: str, wallet: str) -> None:
    shoot("1-new-token", f'<div class="q">{escape(link)}</div>' + bubble(render.render_memo(tools.look_up(link))), 645)
    shoot("2-ticker", '<div class="q">WIF</div>' + bubble(render.render_memo(tools.look_up("WIF"))), 675)
    shoot("5-narratives", '<div class="q">/narratives</div>' + bubble(render.render_narratives(tools.narratives_now())), 890)
    shoot("3-wallet", f'<div class="q">{wallet}</div>' + bubble(render.render_wallet(tools.look_up(wallet))), 320)
    args = {"query": "WIF", "quoted_price_usd": 0.2}
    got = asyncio.run(mcp_call("price_check", args))
    keep = {k: got[k] for k in ("verdict", "deviation_pct", "market_price_usd", "quoted_price_usd", "reason", "attribution")}
    shoot("4-mcp", f'<div class="q"><pre>price_check({escape(json.dumps(args))})</pre></div>'
                   f'<div class="a"><pre>{escape(json.dumps(keep, indent=2))}</pre></div>', 365)


if __name__ == "__main__":
    main(*sys.argv[1:3])
