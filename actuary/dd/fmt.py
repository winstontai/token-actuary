"""Number formatting and Telegram (legacy "Markdown" parse mode) helpers."""
from __future__ import annotations

import math
from datetime import datetime, timezone


def num(x) -> float | None:
    try:
        if x is None or x == "":
            return None
        return float(x)
    except (TypeError, ValueError):
        return None


def usd(x) -> str:
    x = num(x)
    if x is None:
        return "n/a"
    a = abs(x)
    if a >= 1e9:
        return f"${x / 1e9:,.2f}B"
    if a >= 1e6:
        return f"${x / 1e6:,.2f}M"
    if a >= 1e3:
        return f"${x / 1e3:,.1f}K"
    if a >= 1:
        return f"${x:,.2f}"
    if a == 0:
        return "$0"
    decimals = min(12, -math.floor(math.log10(a)) + 2)   # 3 significant digits: $0.00000188
    return f"${x:.{decimals}f}"


def pct(x, signed: bool = True) -> str:
    x = num(x)
    if x is None:
        return "n/a"
    return f"{x:+.1f}%" if signed else f"{x:.1f}%"


def share(p: float) -> str:
    """0.093 -> '9%' (survival probabilities)."""
    v = p * 100
    return f"{v:.0f}%" if v >= 1 or v == 0 else f"{v:.1f}%"


def intc(x) -> str:
    x = num(x)
    return "n/a" if x is None else f"{x:,.0f}"


def parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def age_text(days: float) -> str:
    if days < 1:
        return f"{days * 24:.1f} hours"
    if days < 60:
        return f"{days:.1f} days"
    return f"{days:,.0f} days"


def day(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d")


def minute(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def esc(text: str) -> str:
    """Escape user-controlled text for Telegram legacy Markdown."""
    for ch in ("\\", "_", "*", "`", "["):
        text = text.replace(ch, "\\" + ch)
    return text


def short_addr(a: str) -> str:
    return a if len(a) <= 12 else f"{a[:4]}...{a[-4:]}"


def src_link(url: str, label: str = "src") -> str:
    """Clickable link for http(s) sources; plain text for API-only sources."""
    if url.startswith("http"):
        return f"[{label}]({url})"
    return f"({esc(url)})"
