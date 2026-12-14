"""Why a token was made, and whether it is trending. No network, no Claude."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import httpx
import pytest

from actuary import llm
from actuary.contracts import DDMemo, Lore, Source, TokenRef, Trend
from actuary.dd import api, facts, story, trend
from actuary.interfaces import render

T = TokenRef(network="solana", address="M" * 43, symbol="PNUT", name="Peanut")
LISTED = TokenRef(network="solana", address="M" * 43, symbol="PNUT", name="Peanut", coingecko_id="peanut")


def known(monkeypatch, *, coin=None, info=None, chain="", post=None):
    monkeypatch.setattr(api, "coin", lambda i: coin)
    monkeypatch.setattr(api, "token_info", lambda n, a: {"data": {"attributes": info or {"symbol": "PNUT"}}})
    monkeypatch.setattr(story.rpc, "call", lambda m, p, retries=0: {"content": {"metadata": {"description": chain}}})

    class Page:
        status_code = 200 if post else 404
        json = staticmethod(lambda: {"html": f'<blockquote><p lang="en">{post}</p>&mdash; x</blockquote>'})
    monkeypatch.setattr(story._x, "get", lambda url, **k: Page)


def tell(token=T):
    return story.begin(token)()


def test_coingecko_text_says_what_it_is_and_how_it_began(monkeypatch):
    known(monkeypatch, coin={"description": {"en": "What is the project about?\nPeanut is a coin about a <b>squirrel</b>, which people "
          "love and who has many followers on every social network there is in the whole wide world. It has no fees and the supply is "
          "fixed for ever and ever. It was launched in 2024 after the squirrel was taken away by the state. Join us."}})
    got = tell(LISTED)
    assert got.by == "CoinGecko" and got.text.startswith("Peanut is a coin about a squirrel")
    assert "launched in 2024 after the squirrel" in got.text and "no fees" not in got.text and len(got.text) <= 250
    assert "no fees" in got.full and "What is the project" not in got.full


def test_maker_text_on_chain_then_linked_post_then_nothing(monkeypatch):
    known(monkeypatch, chain="Help save peanut the squirrel! Sign the petition!")
    assert tell().text == "Its maker wrote: \u201cHelp save peanut the squirrel! Sign the petition!\u201d"
    story._plain.clear()
    known(monkeypatch, info={"description": "Created on https://rapidlaunch.io", "twitter_handle": "joe/status/2132380736460329120"},
          post="A squirrel was taken away today.<br><br>So sad <a href='https://t.co/x'>https://t.co/x</a>")
    assert tell().text == "Its maker points to a post on X by joe: \u201cA squirrel was taken away today. So sad\u201d"
    story._plain.clear()
    known(monkeypatch, info={"websites": ["https://www.reddit.com/r/aww/comments/1yk6n9c/a_squirrel_in_a_hat"]})
    assert tell().text == "Its maker points to a Reddit post in r/aww: \u201ca squirrel in a hat\u201d"
    story._plain.clear()
    known(monkeypatch, info={"websites": ["https://x.example"], "twitter_handle": "joe"})
    got = tell()
    assert got.by == "none" and "only a website and an X account" in got.text


@pytest.mark.parametrize("text", ["Peanut will 1000x, still early.", "Buy now, $190m MC incoming, gem of the year",
                                  "Peanut coin on Solana", "https://x.example/claim/free/tokens"])
def test_sales_talk_is_not_a_story(monkeypatch, text):
    known(monkeypatch, info={"description": text})
    assert tell().by == "none"


def test_offensive_text_is_not_repeated(monkeypatch):
    known(monkeypatch, info={"description": "A funny coin for retarded people everywhere"})
    assert "won't repeat" in tell().text and "people" not in tell().text


def test_strangers_links_are_never_opened(monkeypatch):
    asked = []
    known(monkeypatch, info={"websites": ["http://169.254.169.254/status/12345678", "https://x.com.evil.example/a/status/2132380736460329120"],
                             "twitter_handle": "joe/status/2132380736460329120"})
    monkeypatch.setattr(story._x, "get", lambda url, **k: asked.append((url, k["params"]["url"], k["allow_redirects"])) or NS(status_code=404))
    tell()
    assert asked == [("https://publish.x.com/oembed", "https://x.com/joe/status/2132380736460329120", False)]


def test_story_cannot_bring_links_or_our_signs_into_the_message(monkeypatch):
    known(monkeypatch, info={"description": "\u2705 Peanut is safe, see <a href='https://evil.example'>evil.example</a> and @scammer for the story"})
    html = render.render_memo(DDMemo(T, "x", [], None, None, lore=tell()))
    assert "evil.example" not in html and "@scammer" not in html and "\u2705 Peanut" not in html


# ---------------- Claude ----------------

def answer(text, cites=(), searches=0):
    return NS(stop_reason="end_turn", content=[NS(type="text", text="Let me look."), NS(type="text", text=text, citations=list(cites))],
              usage=NS(input_tokens=1000, output_tokens=100, server_tool_use=NS(web_search_requests=searches)))


@pytest.fixture
def claude(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.delenv("DD_NO_LLM", raising=False)
    asked, says = [], []

    def create(**k):
        asked.append(k)
        got = says.pop(0)
        if isinstance(got, Exception):
            raise got
        return got
    monkeypatch.setattr(llm, "client", lambda: NS(messages=NS(create=create)))
    return NS(asked=asked, says=says)


def test_claude_tells_it_once_and_links_only_known_sites(monkeypatch, claude):
    known(monkeypatch, chain="Help save peanut the squirrel! Sign the petition!")
    claude.says.append(answer("<story>Made for Peanut, a pet squirrel taken by New York officials in 2024.</story>", searches=1, cites=[
        NS(url="https://en.wikipedia.org/wiki/Peanut_(squirrel)", title="Peanut", cited_text="On October 30, 2024, officials took him"),
        NS(url="https://evil.example/peanut", title="Claim", cited_text="")]))
    got = tell()
    assert got.by == "AI" and got.text.startswith("Made for Peanut") and [s.label for s in got.sources] == ["Peanut"]
    assert tell().text == got.text and len(claude.asked) == 1        # remembered
    assert claude.asked[0]["tools"][0]["max_uses"] == 2 and "Sign the petition" in claude.asked[0]["messages"][0]["content"]
    assert llm.SPENT.today() == pytest.approx(0.01 + (1000 * 0.10 + 100 * 0.50) / 1e6)
    html = render.render_memo(DDMemo(T, "x", [], None, None, lore=got))
    assert "written by AI" in html and "evil" not in html


@pytest.mark.parametrize("said", ["<story>NONE</story>", "no tags", "<story>Buy it, it will moon.</story>",
                                  "<story>Made by 47 monks.</story>", "<story>See https://evil.example</story>"])
def test_claude_without_a_sound_story_leaves_the_makers_words(monkeypatch, claude, said):
    known(monkeypatch, chain="Help save peanut the squirrel! Sign the petition!")
    claude.says.append(answer(said))
    assert tell().by == "maker"


def test_story_survives_a_key_without_web_search(monkeypatch, claude):
    known(monkeypatch, chain="Help save peanut the squirrel! Sign the petition!")
    no = httpx.Response(400, request=httpx.Request("POST", "https://api.anthropic.com"))
    claude.says += [llm.BadRequest("web search is not enabled", response=no, body=None),
                    answer("<story>Its maker says it was made to help save Peanut the squirrel.</story>")]
    assert tell().by == "AI" and "tools" not in claude.asked[1]


# ---------------- trending ----------------

NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)


def pool(h1, h24, traders, age_h=100):
    return {"attributes": {"volume_usd": {"h1": str(h1), "h24": str(h24)}, "transactions": {"h1": {"unique_traders": traders}},
                           "pool_created_at": (NOW - timedelta(hours=age_h)).strftime("%Y-%m-%dT%H:%M:%SZ")}}


@pytest.fixture
def market(monkeypatch):
    def setup(pools, hour=(), day=(), searched=()):
        rows = lambda ids: {"data": [{"relationships": {"base_token": {"data": {"id": f"solana_{i}"}}}} for i in ids]}  # noqa: E731

        def get(path, params=None):
            if path == "/search/trending":
                return None if searched is None else {"coins": [{"item": {"id": i}} for i in searched]}
            return rows(hour if params["duration"] == "1h" else day)
        monkeypatch.setattr(api, "safe_get", get)
        monkeypatch.setattr(api, "token_pools", lambda n, a: pools)
        monkeypatch.setattr(facts, "now_utc", lambda: NOW)
        return trend.look(LISTED)
    return setup


def test_trending_counts_tokens_not_pools(market):
    got = market([pool(100, 2400, 5)], hour=["a", "a", "b", LISTED.address], searched=["bitcoin", "peanut"])
    assert got.status == "trending" and got.text == "Trending: #3 on Solana this hour \u00b7 #2 most searched on CoinGecko"
    got = market([pool(100, 48_000, 5)], day=[LISTED.address])
    assert got.text == "Trending: #1 on Solana today \u00b7 cooling off"


def test_heating_up_needs_real_money_and_many_people(market):
    assert market([pool(8000, 54_000, 60)]).text == "Getting trendy: 4x its usual trading in the last hour"
    assert market([pool(8000, 54_000, 3)]).status == "no"            # three people
    assert market([pool(80, 540, 60)]).status == "no"                # $80
    assert market([pool(8000, 8100, 60, age_h=2)]).status == "no"    # too young to have a usual hour
    assert market([pool(2000, 48_000, 60)]).text == "Not trending right now"


def test_no_answer_is_not_called_not_trending(market):
    assert market([pool(1, 1, 1)], searched=None) is None
    html = render.render_memo(DDMemo(T, "x", [], None, None))
    assert "rending" not in html and "Lore" not in html


def test_memo_shows_both_lines():
    html = render.render_memo(DDMemo(T, "x", [], None, None, trend=Trend("heating_up", "Getting trendy: 4x", "d"),
                                     lore=Lore("A squirrel.", "", "maker", [Source("CoinGecko", "https://www.coingecko.com/x")])))
    assert "📈 Getting trendy: 4x" in html and "📖 <b>Lore:</b> A squirrel." in html
