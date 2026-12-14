"""Anyone can create a token, so names, symbols, pool names and websites are written by strangers,
some of them scammers. Nothing they write may become a link, a Telegram mention or a fake verdict."""
from __future__ import annotations

import re
import unicodedata
from urllib.parse import urlsplit

# Where Claude may look up the story behind a token. A token's maker can't write there freely, so they can be linked.
STORY_SITES = ("knowyourmeme.com", "en.wikipedia.org", "coingecko.com", "coindesk.com", "decrypt.co", "cointelegraph.com",
               "theblock.co", "blockworks.co", "dlnews.com")
LINK_HOSTS = {"geckoterminal.com", "www.geckoterminal.com", "solscan.io"} | {w + s for s in STORY_SITES for w in ("", "www.")}
_PLAIN_DOMAINS = {"pump.fun", "coingecko.com", "geckoterminal.com"}      # named in our own sentences

_SCHEME = re.compile(r"\b[a-z][a-z0-9+.-]{1,15}:[/\\]+", re.I)
_DOMAIN = re.compile(r"[\w-]+(?:[.\u3002\u2024\uff0e][\w-]+)*[.\u3002\u2024\uff0e][^\W\d_]{2,}")
_IP = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_DOT = re.compile(r"[.\u3002\u2024\uff0e]")
_MENTION = re.compile(r"(?<!\w)@(?=\w)")
_BLANK = {"\u3164", "\u115f", "\u1160", "\uffa0", "\u2800"}              # letters that show as nothing
_OUR_SIGNS = re.compile("[\U0001F7E2\U0001F7E1\U0001F534\u26AA\u2705\u2611\u2714\u26A0\U0001F6A8\U0001F6A9\u26D4"
                        "\U0001F6E1\U0001F4A5\U0001F6B1\U0001F49A\ufe0f]")


def same_address(a: str, b: str) -> bool:
    """0x addresses come in mixed or lower case, Solana's mean something else in another case."""
    return a.lower() == b.lower() if a[:2].lower() == "0x" else a == b


def one_line(text: object, limit: int) -> str:
    """Drop invisible and direction-changing characters, join lines, cap the length."""
    out, marks = [], 0
    for ch in str(text):
        cat = unicodedata.category(ch)
        marks = marks + 1 if cat in ("Mn", "Me") else 0
        if ch in _BLANK or cat in ("Cf", "Co", "Cs", "Cn") or marks > 2:
            continue
        out.append(" " if cat in ("Cc", "Zl", "Zp", "Zs") else ch)
    flat = " ".join("".join(out).split())
    return flat if len(flat) <= limit else flat[:limit - 1].rstrip() + "\u2026"


def defang(text: str) -> str:
    """Telegram turns any "site.com" or "@name" in a message into a link by itself. Break those up."""
    def split(m: re.Match) -> str:
        if m.group(0).lower() in _PLAIN_DOMAINS and text[m.end():m.end() + 1] not in ("/", ":"):
            return m.group(0)
        return _DOT.sub(" .", m.group(0))
    text = _MENTION.sub("", _SCHEME.sub("", text))
    return _IP.sub(lambda m: m.group(0).replace(".", " ."), _DOMAIN.sub(split, text))


def token_text(text: str | None, limit: int) -> str | None:
    """A token's name or symbol: one short line, no links, none of the signs we use for verdicts."""
    if not text:
        return text
    clean = defang(_OUR_SIGNS.sub("", one_line(unicodedata.normalize("NFKC", str(text)[:500]), 400)))
    clean = re.sub(r"(?<!\S)/+(?=\w)", "", clean)                        # "/unwatch" would be a tappable command
    return one_line(clean, limit) or None


def is_trusted_link(url: object) -> bool:
    if not isinstance(url, str) or "\\" in url or any(c.isspace() for c in url):
        return False
    try:
        u = urlsplit(url)
        return u.scheme == "https" and not u.username and not u.port and u.hostname in LINK_HOSTS
    except ValueError:
        return False
