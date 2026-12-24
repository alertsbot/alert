"""Offline tests: nothing here touches the internet. Run with:  python -m pytest tests -q"""
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("ANTHROPIC_API_KEY", None)
import yaml  # noqa: E402

import radar  # noqa: E402

radar.KNOWN_FILE = ""  # the repo's own list of known stories is not part of these tests

T = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone.utc)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG = yaml.safe_load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.yaml")))


class Resp:
    def __init__(self, text="", status=200, url="", data=None):
        self.text, self.status_code, self.url, self._data = text, status, url, data
        self.ok = status < 400
        self.headers = {}

    def json(self):
        return self._data if self._data is not None else json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"http {self.status_code}")


class FakeHttp:
    """Answers from a table of (substring of the address -> answer)."""

    def __init__(self, table):
        self.table, self.calls = table, []

    def _find(self, url, body=None):
        self.calls.append(url)
        for k, v in self.table.items():
            if k in url:
                v = v(url, body) if callable(v) else v
                if isinstance(v, Resp):
                    v.url = v.url or url
                    return v
                return Resp(v, url=url) if isinstance(v, str) else Resp(data=v, url=url)
        return Resp("", 404, url)

    def get(self, url, **kw):
        return self._find(url)

    def post(self, url, json=None, **kw):
        return self._find(url, json)

    def json(self, url, **kw):
        r = self._find(url)
        r.raise_for_status()
        return r.json()


def story(key, text, first, check="news", **kw):
    s = {"check": check, "key": key, "text": text, "first": radar.iso(first), "last": radar.iso(first),
         "urgent": False, "minor": False, "level": "low", "sources": 1}
    s.update(kw)
    return s


# ------------------------------------------------------------------ memory
def test_seen_keeps_what_is_still_in_the_feed():
    seen = radar.Seen(["a", "b", "c", "d"])
    assert "a" in seen          # "a" is still in the feed: it moves to the back
    seen.add("e")
    assert seen.tail(3) == ["d", "a", "e"]   # the cut drops b and c, the ones not seen for longest
    assert "zzz" not in seen


def test_warming_only_after_a_format_change():
    st = {"seen": ["x"]}
    assert radar.warming(st, T) is True
    assert radar.warming(st, T + dt.timedelta(minutes=25)) is False
    assert radar.warming({"seen": []}, T) is False     # a brand new install has nothing to protect
    assert radar.warming({"v": 2, "seen": ["x"]}, T) is False


# ------------------------------------------------------------------ dates
TECHPANA = """<html><head>
<meta property="article:published_time" content="2022-12-20T07:15:00+05:45">
<meta property="article:modified_time" content="2026-12-22T09:00:00+05:45">
</head><body><article><h1>Five 1xBet agents arrested</h1><p>Last updated: Dec 22, 2026</p></article></body></html>"""


def test_page_date_reads_published_not_updated():
    d = radar.page_date(TECHPANA, "https://techpana.com/en/2022/146949/five-1xbet-agents")
    assert d.year == 2022 and d.month == 12


def test_url_date_wins_over_a_redated_page():
    page = '<meta property="article:published_time" content="2026-12-22T09:00:00Z">'
    d = radar.page_date(page, "https://example.com/2023/04/17/old-story")
    assert (d.year, d.month, d.day) == (2023, 4, 17)
    assert radar.url_date("https://example.com/news/some-story") is None
    assert radar.page_date("<html>no dates here</html>", "https://example.com/a") is None


def test_parse_any_date():
    assert radar.parse_any_date("2026-12-23").day == 23
    assert radar.parse_any_date("Tue, 22 Dec 2026 10:00:00 GMT").day == 22
    assert radar.parse_any_date("soon") is None


def test_check_dates_marks_old_articles_and_remembers_the_outlet():
    link = "https://techpana.com/en/2022/146949/five-1xbet-agents"
    it = story("n:1", f"Five 1xBet agents arrested - TechPana · TechPana {link}", T, ai_score=80, ai_keep="urgent", urgent=True)
    state = {}
    radar.check_dates(CFG, FakeHttp({"techpana.com": TECHPANA}), [it], T, state)
    assert it.get("old_article") and it["ai_score"] <= 15 and it["urgent"] is False
    assert state.get("relisters"), "the outlet that re-listed an old story is remembered"


def test_check_dates_unknown_date_never_buzzes():
    it = story("n:2", "Casino X hacked for $5M - Some Blog · Some Blog https://blog.example/a", T, ai_score=92, ai_keep="urgent", urgent=True)
    radar.check_dates(CFG, FakeHttp({"blog.example": "<html><h1>Casino X hacked</h1><p>text</p></html>"}), [it], T, {})
    assert it.get("date_unsure") is True and it["urgent"] is False
    assert it["ai_score"] <= CFG["news"]["date_unsure_max_score"]


def test_check_dates_fresh_article_is_left_alone():
    page = '<meta property="article:published_time" content="2026-12-23T08:00:00Z"><h1>Stake fined</h1>'
    it = story("n:3", "Stake fined - Outlet · Outlet https://outlet.example/stake-fined", T, ai_score=88, ai_keep="urgent", urgent=True)
    radar.check_dates(CFG, FakeHttp({"outlet.example": page}), [it], T, {})
    assert not it.get("old_article") and not it.get("date_unsure") and it["ai_score"] == 88 and it["urgent"] is True


# ------------------------------------------------------------------ one event, one story
def test_event_twin_merges_the_same_event_only():
    old = story("n:a", "Five 1xBet agents arrested - A · A https://a.example/1", T - dt.timedelta(hours=30),
                facts={"story": "1xbet agents arrested nepal", "novelty": "new"}, ai_score=80)
    same = story("n:b", "Police hold five 1xBet agents - B · B https://b.example/2", T,
                 facts={"story": "nepal 1xbet agents arrested", "novelty": "repeat"})
    step = story("n:c", "1xBet agents charged - C · C https://c.example/3", T,
                 facts={"story": "1xbet agents arrested nepal", "novelty": "follow_up"})
    other = story("n:d", "Stake fined in UK - D · D https://d.example/4", T, facts={"story": "stake uk fine", "novelty": "new"})
    assert radar.event_twin([old], same, T) is old
    assert radar.event_twin([old], step, T) is None      # a real new step stays its own story
    assert radar.event_twin([old], other, T) is None
    stale = dict(old, first=radar.iso(T - dt.timedelta(days=12)))
    assert radar.event_twin([stale], same, T) is None


def test_digest_score_is_written_back_to_the_stored_story():
    a = story("n:a", "Stake.com fined £1m by the Gambling Commission - A · A https://a.example/1", T, ai_score=85)
    kept = radar.fold_brands(CFG, [a], per_brand=3)
    assert kept[0] is not a and kept[0]["_orig"] is a     # the digest works on a copy
    kept[0]["dfix"], kept[0]["shown"] = 85, radar.iso(T)
    radar.write_back(kept)
    assert a["dfix"] == 85 and a["shown"]                  # so the next digest shows 85 again, not a new guess


def test_fold_brands_keeps_three_lines_per_brand():
    items = [story(f"n:{i}", f"Stake.com story number {i} - A · A https://a.example/{i}", T, ai_score=90 - i) for i in range(5)]
    kept = radar.fold_brands(CFG, items, per_brand=3)
    assert len(kept) == 3 and len(kept[0]["_more"]) == 2


# ------------------------------------------------------------------ filters
def test_court_headlines_are_not_junk_anymore():
    s = story("n:v", "Kalshi v. Nevada Gaming Control Board: judge blocks state order - Outlet · Outlet https://o.example/k", T)
    assert not radar.junk(s)


def test_foreign_big_name_reaches_the_ai(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    it = {"check": "outlets", "key": "o:1", "text": "Polisi tangkap agen Stake.com di Jakarta - Kompas · Kompas https://k.example/1",
          "foreign": True, "level": "low"}
    assert radar.classify(CFG, it) == "major"


# ------------------------------------------------------------------ sources
def test_wallets_from_the_chain_node():
    a1, a2 = "0x" + "11" * 20, "0x" + "22" * 20

    def node(url, body):
        out = []
        for c in body:
            if c["method"] == "eth_getBalance":
                out.append({"id": c["id"], "result": hex(2 * 10 ** 18) if a1 in c["params"][0] else "0x0"})
            else:
                out.append({"id": c["id"], "result": "0x"})
        return Resp(data=out)

    res = radar.wallets_usd_rpc(FakeHttp({"publicnode": node}), "eth", [a1, a2], 3000.0)
    assert round(res[a1][0]) == 6000 and res[a2][0] == 0


def test_wallet_with_a_missing_answer_is_left_out_not_zeroed():
    a1 = "0x" + "33" * 20
    res = radar.wallets_usd_rpc(FakeHttp({"publicnode": lambda u, b: Resp(data=[])}), "eth", [a1], 3000.0)
    assert a1 not in res      # no reading is not the same as an empty wallet: never a false "drained"


def test_ninjastic_gives_new_threads_only():
    data = {"data": {"posts": [
        {"topic_id": 1, "title": "Re: Stake.com thread", "post_id": 10},
        {"topic_id": 2, "title": "BC.Game refuses $40k withdrawal", "post_id": 11},
        {"topic_id": 2, "title": "BC.Game refuses $40k withdrawal", "post_id": 12},
    ]}}
    assert radar.ninjastic_topics(FakeHttp({"ninjastic": data}), 81) == [("2", "BC.Game refuses $40k withdrawal")]


RECAP = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>KalshiEX LLC v. Example State Gaming Board</title><link href="https://www.courtlistener.com/docket/1/kalshi/"/>
<published>2026-12-23T09:00:00Z</published><updated>2026-12-23T09:00:00Z</updated></entry></feed>"""


def test_courts_first_read_only_records_then_alerts():
    cfg = {"courts": {"recap": ["Kalshi"], "recap_per_run": 1, "federal_register": []}}
    state = {}
    assert radar.check_courts(cfg, state, FakeHttp({"courtlistener": RECAP}), T) == []
    newer = RECAP.replace("docket/1/kalshi", "docket/2/kalshi-two").replace("Example State", "Second State")
    out = radar.check_courts(cfg, state, FakeHttp({"courtlistener": newer}), T + dt.timedelta(minutes=5))
    assert len(out) == 1 and "US FEDERAL COURT DOCKET" in out[0].text and "Second State" in out[0].text
    assert radar.check_courts(cfg, state, FakeHttp({"courtlistener": newer}), T + dt.timedelta(minutes=10)) == []


def test_feed_dates_prefer_published_over_updated():
    feed = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Old story</title><link href="https://x.example/a"/>
    <published>2023-01-05T10:00:00Z</published><updated>2026-12-22T10:00:00Z</updated></entry></feed>"""
    assert radar.parse_any_date(radar.parse_feed(feed)[0]["date"]).year == 2023


def test_config_is_complete():
    assert CFG["news"]["solo_names"] and CFG["news"]["bing_per_run"] >= 50
    pages = radar.load_pages(CFG, ROOT)
    assert len(pages) > 150 and len({p["name"] for p in pages}) == len(pages)
    assert all(p.get("url", "").startswith("https://") and p.get("link_pattern") for p in pages)
    for p in pages:
        radar.re.compile(p["link_pattern"]), radar.re.compile(p.get("text_pattern", "."))
    names = [a["name"] for a in CFG["x_accounts"]["list"]]
    assert len(names) == len(set(names))
    assert CFG["ai"]["monthly_budget_usd"] <= 20


# ------------------------------------------------------------------ the whole pipeline, with a scripted AI
def fake_ai(script):
    """Stands in for the AI: answers every numbered row by looking for a keyword in it. A row that comes
    with a "maybe:" story and whose script entry is not marked as a step is called another report of it."""
    def answer(url, body):
        tool = body["tools"][0]["name"]
        user = body["messages"][0]["content"]
        usage = {"input_tokens": 100, "output_tokens": 100}
        if tool == "edit":
            return Resp(data={"content": [{"type": "tool_use", "input": {"summary": "Test summary.", "fold": []}}], "stop_reason": "tool_use", "usage": usage})
        if tool == "gate":
            row = user.split("ITEM")[-1]
            f = next((v for k, v in script.items() if k.lower() in row.lower()), {"relevance": 0, "tier": 20})
            return Resp(data={"content": [{"type": "tool_use", "input": dict(
                {"gambling_link": "", "link": "new_event", "story": "", "nudge": 0, "line": "", "why": "test", "summary": "Two sentences.",
                 "details": ["a fact"]}, **{k: f[k] for k in ("relevance", "gambling_link", "tier") if k in f})}], "stop_reason": "tool_use", "usage": usage})
        if tool == "dates":
            rows = radar.re.findall(r"(?m)^(\d+)\. (.*)$", user)
            return Resp(data={"content": [{"type": "tool_use", "input": {"items": [{"id": int(n), "recency": "fresh", "event_date": ""} for n, _ in rows]}}],
                              "stop_reason": "tool_use", "usage": usage})
        quick, full = [], []
        for n, row, maybe in radar.re.findall(r"(?m)^(\d+)\. (.*)\n   maybe: (.*)$", user.split("\nITEMS\n")[-1]):
            ref = radar.re.match(r"<(r[0-9a-f]{5})> ", row).group(1)
            f = next((v for k, v in script.items() if k.lower() in row.lower()), None)
            if f is None:
                quick.append({"ref": ref, "verdict": "off_beat", "story": ""})
            elif maybe != "none" and not f.get("new_fact"):
                quick.append({"ref": ref, "verdict": "same_report", "story": maybe.split(", ")[0]})
            else:
                full.append(dict({"ref": ref, "relevance": 3, "gambling_link": "", "who": "", "who_kind": "online_casino_or_sportsbook", "act": "other",
                                  "obj": "", "when": "", "amount": "", "story": maybe.split(", ")[0] if f.get("new_fact") and maybe != "none" else "",
                                  "link": "new_step" if f.get("new_fact") and maybe != "none" else "new_event", "new_fact": "",
                                  "kind": "news_report", "unsure": False, "tier": 40, "nudge": 0, "line": row.split("] ", 1)[-1][:110], "why": "test"}, **f))
        return Resp(data={"content": [{"type": "tool_use", "input": {"quick": quick, "full": full}}], "stop_reason": "tool_use", "usage": usage})
    return answer


FRESH = '<meta property="article:published_time" content="2026-12-23T10:00:00Z"><article><h1>Story</h1><p>Published today.</p></article>'
SCRIPT = {
    "rainbet": {"relevance": 3, "gambling_link": "Rainbet", "who": "rainbet", "who_kind": "crypto_casino", "act": "licence_revoked_or_suspended",
                "obj": "curacao", "tier": 85, "kind": "news_report"},
    "1xbet": {"relevance": 3, "gambling_link": "1xBet", "who": "1xbet", "who_kind": "online_casino_or_sportsbook", "act": "arrest_or_raid",
              "obj": "nepal promoters", "tier": 70, "kind": "news_report"},
}


def run_cycle(state, alerts, t, monkeypatch, digest=False):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("RADAR_FORCE_DIGEST", "1" if digest else "0")
    monkeypatch.setattr(radar, "DEADLINE", [radar.time.time() + 600])
    sent = []
    monkeypatch.setattr(radar, "send_all", lambda cfg, http, out, dry: sent.extend(out), raising=False)
    http = FakeHttp({"api.anthropic.com": fake_ai(SCRIPT), "example": FRESH, "fairgambling.com": Resp("", 404)})
    radar.deliver(CFG, state, http, alerts, t, True)
    return state


def test_same_event_is_one_story_and_keeps_its_score(monkeypatch, capsys):
    A = radar.Alert
    state = {"digest_slot": radar.digest_due(CFG, {}, T)}   # the scheduled digest for this hour already went out
    t1 = T
    run_cycle(state, [A(radar.LOW, "news", "n:r1", "Rainbet licence suspended by Curaçao regulator - Curacao Daily · Curacao Daily https://curacao.example/rainbet"),
                      A(radar.LOW, "news", "n:x1", "Five 1xBet promoters detained in Kathmandu - Nepal Post · Nepal Post https://nepal.example/1xbet")], t1, monkeypatch)
    first = {s["key"]: s for s in state["stories"]}
    assert {"n:r1", "n:x1"} <= set(first)
    lead_txt = capsys.readouterr().out
    assert "New lead" in lead_txt and "Rainbet" in lead_txt          # a strong story goes out at once, quietly
    # ten minutes later two more outlets report the same arrests
    run_cycle(state, [A(radar.LOW, "news", "n:x2", "Police detain five promoters of 1xBet - Other Post · Other Post https://other.example/1xbet"),
                      A(radar.LOW, "outlets", "o:x3", "Nepal: 1xBet promoters held over illegal betting - Third · Third https://third.example/1xbet")],
              t1 + dt.timedelta(minutes=10), monkeypatch)
    xbet = [s for s in state["stories"] if "1xbet" in s["text"].lower()]
    assert len(xbet) == 1 and xbet[0]["sources"] >= 2, "three reports of one event are one story with more sources"
    assert "New lead" not in capsys.readouterr().out                 # and nobody is told twice
    # the alerts come round again (feeds keep listing them): nothing new
    n = len(state["stories"])
    run_cycle(state, [A(radar.LOW, "news", "n:x2", "Police detain five promoters of 1xBet - Other Post · Other Post https://other.example/1xbet")],
              t1 + dt.timedelta(minutes=20), monkeypatch)
    assert len(state["stories"]) == n
    # two digests in a row: a story is listed in the first one and not again in the second
    run_cycle(state, [], t1 + dt.timedelta(minutes=30), monkeypatch, digest=True)
    d1 = capsys.readouterr().out
    assert "Rainbet" in d1 and "1xBet" in d1 and "NEW SINCE THE LAST DIGEST" in d1
    assert radar.told_at(radar.led_get(state, first["n:r1"]["sid"]), ("digest",)), "what was sent is written down"
    run_cycle(state, [], t1 + dt.timedelta(hours=4), monkeypatch, digest=True)
    d2 = capsys.readouterr().out
    assert "Rainbet" not in d2 and "1xBet" not in d2 and "Nothing new that clears the bar" in d2


def test_page_links_patterns():
    page = """<a href="/news/article/fine-for-operator">Operator fined £2m</a> <a href='/about'>About us</a>
    <a class="x" href="https://www.cftc.gov/filings/1">Kalshi sports event contract self-certification</a>
    <a href="https://www.cftc.gov/filings/2">Wheat futures amendment</a>"""
    p = {"url": "https://www.gamblingcommission.gov.uk/news/latest", "link_pattern": "/news/article/"}
    assert [t for _, t in radar.page_links(p, page)] == ["Operator fined £2m"]
    p = {"url": "https://www.cftc.gov/x", "link_pattern": ".", "text_pattern": "kalshi|event"}
    assert [l for l, _ in radar.page_links(p, page)] == ["https://www.cftc.gov/filings/1"]


def test_host_that_refuses_is_left_alone():
    h = radar.Http()
    for _ in range(5):
        h._note("https://eth.blockscout.com/api/v2/x", 403)
    assert h.resting("https://base.blockscout.com/api/v2/y")
    try:
        h.get("https://eth.blockscout.com/api/v2/x")
        assert False, "a resting host must not be called"
    except radar.Resting:
        pass
    h._note("https://eth.blockscout.com/api/v2/x", 200)
    assert not h.resting("https://eth.blockscout.com/")
    assert not h.resting("https://www.bing.com/news")


def test_pages_first_read_and_pattern_change_never_flood():
    def cfg_for(pattern):
        return {"pages": {"file": None, "list": [{"name": "Reg", "url": "https://reg.example/news", "link_pattern": pattern, "high": True}]}}
    page1 = "<!-- " + "x" * 600 + ' --><a href="/news/a">Fine for operator A</a><a href="/about">About the board</a>'
    page2 = page1 + '<a href="/news/b">Licence of operator B suspended</a>'
    state = {}
    assert radar.check_pages(cfg_for("/news/"), state, FakeHttp({"reg.example": page1}), T) == []
    out = radar.check_pages(cfg_for("/news/"), state, FakeHttp({"reg.example": page2}), T + dt.timedelta(hours=1))
    assert len(out) == 1 and "operator B" in out[0].text
    # the pattern is widened in the config: links that were always there are not news
    assert radar.check_pages(cfg_for("."), state, FakeHttp({"reg.example": page2}), T + dt.timedelta(hours=2)) == []
    # a page that had no matching link yet still alerts on its first one
    state = {}
    assert radar.check_pages(cfg_for("/enforcement/"), state, FakeHttp({"reg.example": page1}), T) == []
    out = radar.check_pages(cfg_for("/enforcement/"), state, FakeHttp({"reg.example": page1 + '<a href="/enforcement/1">Order</a>'}), T + dt.timedelta(hours=1))
    assert len(out) == 1


def test_courts_name_search_needs_the_name_in_the_title_and_retries_a_timeout():
    cfg = {"courts": {"recap": ["Roobet"], "recap_per_run": 1, "federal_register": []}}
    state = {}

    def slow(url, body):
        raise TimeoutError("read timed out")
    assert radar.check_courts(cfg, state, FakeHttp({"courtlistener": slow}), T) == []
    assert state["courts"]["retry"]["q"] == "Roobet"          # asked again next cycle
    base = RECAP.replace("KalshiEX LLC v. Example State Gaming Board", "Old case")
    radar.check_courts(cfg, state, FakeHttp({"courtlistener": base}), T + dt.timedelta(minutes=5))   # first good read records
    two = base.replace("</feed>", """<entry><title>Doe v. Roobet and Raw Entertainment B.V.</title><link href="https://www.courtlistener.com/docket/7/doe-v-roobet/"/>
<published>2026-12-23T11:00:00Z</published></entry><entry><title>United States v. Smith</title><link href="https://www.courtlistener.com/docket/8/us-v-smith/"/>
<published>2026-12-23T11:00:00Z</published></entry></feed>""")
    out = radar.check_courts(cfg, state, FakeHttp({"courtlistener": two}), T + dt.timedelta(minutes=10))
    assert [("Roobet" in a.text.split("Found by")[0]) for a in out] == [True]     # the Smith case only mentions the name deep inside


def test_chain_node_that_wants_smaller_batches():
    addrs = ["0x" + f"{i:02x}" * 20 for i in range(1, 31)]
    sizes = []

    def node(url, body):
        sizes.append(len(body))
        if len(body) > 20:
            return Resp("too large", 413)
        return Resp(data=[{"id": c["id"], "result": hex(10 ** 18) if c["method"] == "eth_getBalance" else "0x"} for c in body])
    radar.RPC_BATCH.pop("eth", None)
    res = radar.wallets_usd_rpc(FakeHttp({"publicnode": node}), "eth", addrs, 2000.0)
    assert len(res) == 30 and all(round(v[0]) == 2000 for v in res.values())
    assert sizes[0] == 45 and max(sizes[1:]) <= 20
    radar.RPC_BATCH.pop("eth", None)


def test_general_bodies_only_count_gambling_items_in_any_language():
    page = """<a href="/prensa/1-desarticulada-red-apuestas-ilegales">Leer más</a>
    <a href="/prensa/2-detenido-por-robo-de-cobre">Detenido por robo de cobre en Sevilla, dos arrestados</a>
    <a href="/berita/3">Polisi bongkar jaringan judi online bernilai miliaran</a>
    <a href="https://twitter.com/share?u=x">Compartir en redes</a> <a href="/prensa/pagina/2">2</a>"""
    p = {"name": "Police", "url": "https://police.example/prensa", "link_pattern": ".", "beat": True}
    got = [t for _, t in radar.page_links(p, page)]
    assert got == ["1 desarticulada red apuestas ilegales", "Polisi bongkar jaringan judi online bernilai miliaran"]


# ------------------------------------------------------------------ 23 Dec 2026: what must not ring again
def test_a_wallet_balance_falling_is_not_news():
    s = story("w:eth:0xa26148", "WALLET DRAIN: Roobet 3 (eth 0xa26148…b521) fell 68% in 24h, $437,851 -> $139,960. Confirmed on a second read from the chain https://etherscan.io/address/0xa2",
              T, check="wallet", level="HIGH", ai_score=100, ai_keep="urgent", urgent=True)
    assert radar.junk(s) and not radar.instant_worthy(CFG, s) and not radar.still_urgent(CFG, s)


def test_small_onchain_moves_and_minor_site_alerts_do_not_ring():
    small = story("out:0x6cc5", "OUTFLOW: New wallet that got $300,000 from New wallet that got $366,248 from Duel.com sent $31,100 USDT to a FRESH address (0 txs) [SUSPECT WALLET MOVED]",
                  T, check="chain", level="HIGH", ai_score=100, ai_keep="urgent", urgent=True)
    big = dict(small, text=small["text"].replace("sent $31,100", "sent $2,400,000"))
    assert not radar.instant_worthy(CFG, small) and radar.instant_worthy(CFG, big)
    radar.apply_caps(CFG, [small])
    assert small["ai_score"] <= 55
    site = story("site:lottery.com:1", "lottery.com is down: DNS failure", T, check="sites", level="HIGH", ai_score=15, ai_keep="urgent", urgent=True)
    assert not radar.instant_worthy(CFG, site)


def test_commentary_and_content_farms_are_capped():
    a = story("o:1", "[technosports.co.in] Stake US Exit: What It Means for Kick and Streamers https://technosports.co.in/kick-stake-us-exit-creator-deals/",
              T, ai_score=87, ai_keep="update", facts={"novelty": "new"}, pub_checked="2026-12-23T19:48:37Z")
    b = story("n:2", "[en-US] Curaçao revokes licence of crypto casino Example - Reuters (23 Dec 2026) https://reuters.example/x",
              T, ai_score=88, ai_keep="urgent", urgent=True, facts={"novelty": "new"}, pub_checked="2026-12-23T10:00:00Z")
    radar.apply_caps(CFG, [a, b])
    assert a["analysis"] and a["low_trust"] and a["ai_score"] <= 55
    assert b["ai_score"] == 88 and not b.get("analysis") and radar.instant_worthy(CFG, b)
    unchecked = dict(b, pub_checked=None)
    assert not radar.instant_worthy(CFG, unchecked)      # no date verdict, no buzz


def test_a_repeat_never_ranks_like_news():
    base = {"event": "market_exit", "subject": "big_brand", "scale": "major"}
    assert radar.fact_score(dict(base, novelty="new")) >= 85
    assert radar.fact_score(dict(base, novelty="repeat")) < 50


def test_courts_many_documents_of_one_docket_are_one_alert():
    cfg = {"courts": {"recap": ["Kalshi"], "recap_per_run": 1, "federal_register": []}}
    state = {}
    radar.check_courts(cfg, state, FakeHttp({"courtlistener": RECAP}), T)
    docs = "".join(f"""<entry><title>People of the State of California v. KalshiEX LLC</title>
<link href="https://www.courtlistener.com/docket/75545801/{n}/people-v-kalshiex/"/><published>2026-12-23T11:00:00Z</published>
<summary>&lt;p&gt;&lt;/p&gt;&lt;br&gt; &lt;a href="/x"&gt;Order&lt;/a&gt;</summary></entry>""" for n in (14, 17, 18, 19))
    out = radar.check_courts(cfg, state, FakeHttp({"courtlistener": RECAP.replace("</feed>", docs + "</feed>")}), T + dt.timedelta(minutes=5))
    assert len(out) == 1 and "<" not in out[0].text and "/docket/75545801/people-v-kalshiex/" in out[0].text


def test_dates_are_stored_in_utc():
    assert radar.iso(radar.parse_any_date("2026-12-24T01:18:37+05:30")) == "2026-12-23T19:48:37Z"


def test_muted_story_is_dropped_everywhere(monkeypatch):
    monkeypatch.setattr(radar, "MUTE", ["agents of 1xbet arrested"])
    s = story("n:993", "[en-US] 5 agents of 1xBet arrested; over one billion in betting transactions - TechPana (22 Dec 2026) https://news.google.com/rss/articles/x",
              T, ai_score=100, ai_keep="urgent", urgent=True)
    assert radar.junk(s)
    assert CFG["digest"]["mute"] and "techpana.com" in CFG["news"]["relisters"]


def test_a_verdict_about_another_item_is_refused(monkeypatch):
    """23 Dec 2026: an obituary was stored with the summary and score of a wallet alert."""
    assert not radar.verdict_fits("[en-US] William Kennedy, Albany bard who won a Pulitzer for 'Ironweed', dies at 98 - The Washington Post (22 Dec 2026) https://x.example/a",
                                  "Pending USDT freeze on Tron submitted with 1 of 2 multisig signatures usdt tron freeze pending signature")
    assert radar.verdict_fits("WALLET DRAIN: Roobet 3 (eth 0xa26148…b521) fell 68% in 24h", "Roobet hot wallet fell 68% in a day roobet hot wallet drain")
    assert radar.verdict_fits("[th] ทลายเว็บพนันออนไลน์ จับ 11 คน", "Thai police dismantle gambling site, 11 arrested")

    def swapped(url, body):   # an AI that answers every row with the verdict meant for the other one
        rows = radar.re.findall(r"(?m)^(\d+)\. <(r[0-9a-f]{5})> (.*)$", body["messages"][0]["content"])
        items = [{"id": int(n), "ref": ref, "keep": "urgent", "topic": "hack", "event": "money_lost", "subject": "big_brand", "scale": "normal",
                  "novelty": "new", "line": "Pending USDT freeze on Tron with one multisig signature", "story": "usdt tron freeze pending"} for n, ref, _ in rows]
        return Resp(data={"content": [{"type": "tool_use", "input": {"items": items}}], "stop_reason": "tool_use", "usage": {"input_tokens": 1, "output_tokens": 1}})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(radar, "DEADLINE", [radar.time.time() + 600])
    it = {"check": "news", "key": "n:obit", "text": "[en-US] William Kennedy, Albany bard who won a Pulitzer, dies at 98 - The Washington Post (22 Dec 2026) https://x.example/a",
          "level": "low", "urgent": False, "minor": False, "big": True}
    radar.ai_review(CFG, FakeHttp({"api.anthropic.com": swapped}), [it], {})
    assert "ai_keep" not in it and "facts" not in it and it.get("ai_pending") == 1


def test_same_headline_and_place_conflicts():
    h = radar.head_stems
    fg = radar.head_stems("Swedish prosecutor opens investigation into rainbet")
    assert radar.same_headline(h("[en-US] Swedish prosecutors open Rainbet casino investigation - grafa.com (23 Dec 2026) https://g.example/a"), fg)
    assert radar.same_headline(h("[en-US] Swedish Prosecutors Target 'VPN-Friendly' Crypto Casino Rainbet - Decrypt (22 Dec 2026) https://d.example/a"), fg)
    assert not radar.same_headline(h("[en-GB] Rainbet Faces Scrutiny Over Underage Gambling Concerns - Times Of Casino (23 Dec 2026) https://t.example/a"), fg)
    lic = radar.head_stems("Stake secures licenses in serbia and paraguay")
    assert not radar.same_headline(h("[pt-BR] Stake secures betting license in Brazil - Outlet (23 Dec 2026) https://o.example/a"), lic)
    assert radar.same_headline(h("[en-US] 24 US States Sue CFTC to Block Prediction Market Rules - A (23 Dec 2026) https://a.example/1"),
                               h("[en-PH] 24 States Sue CFTC Over Sports Prediction Market Rule - B (23 Dec 2026) https://b.example/2"))


def test_news_already_on_fairgambling_is_not_news():
    state = {"fg_index": {"recent": ["Swedish prosecutor opens investigation into rainbet", "Stake secures licenses in serbia and paraguay"]}}
    late = story("n:1", "[en-US] Swedish prosecutors open Rainbet casino investigation - grafa.com (23 Dec 2026) https://g.example/a",
                 T, ai_score=84, ai_keep="urgent", urgent=True, facts={"novelty": "new"}, pub_checked="2026-12-23T10:00:00Z")
    step = story("n:2", "[en-US] Swedish prosecutors charge Rainbet executives after investigation - Outlet (23 Dec 2026) https://o.example/b",
                 T, ai_score=90, ai_keep="urgent", urgent=True, facts={"novelty": "follow_up"}, pub_checked="2026-12-23T10:00:00Z")
    radar.apply_caps(CFG, [late, step], state)
    assert late["fg_dup"] and late["ai_score"] <= 30 and late["ai_keep"] == "report" and not radar.instant_worthy(CFG, late)
    assert step["ai_score"] == 90 and "fg_dup" not in step      # a real new step still comes through


def test_real_stories_are_remembered_longer_than_noise():
    state = {"stories": [
        story("n:keep", "[en-US] Curaçao revokes licence of Example Casino - A (10 Dec 2026) https://a.example/1", T - dt.timedelta(days=5), ai_score=80, ai_keep="update"),
        story("n:noise", "[en-US] Ten Christmas slots to try - B (20 Dec 2026) https://b.example/2", T - dt.timedelta(days=3), ai_score=10, ai_keep="drop", minor=True),
    ]}
    for x in state["stories"]:
        x["sig"] = sorted(radar.story_sig(x)[1])
    radar.add_to_stories(state, [], T, keep_hours=14 * 24)
    assert [s["key"] for s in state["stories"]] == ["n:keep"]
    again = {"check": "news", "key": "n:late", "text": "[en-GB] Curaçao revokes the licence of Example Casino, regulator says - C (23 Dec 2026) https://c.example/3",
             "level": "low", "urgent": False, "minor": False, "ai_keep": "update", "ai_score": 78, "facts": {"novelty": "new", "story": "curacao example licence pulled"}}
    assert radar.add_to_stories(state, [again], T, keep_hours=14 * 24) == []      # a week later it is still the same story
    assert state["stories"][0]["sources"] == 2


def test_malformed_ai_answers_never_crash():
    assert radar.tool_items({"items": '[{"id": 1, "keep": "drop"}]'}) == {"items": [{"id": 1, "keep": "drop"}]}
    assert radar.tool_items({"items": ["oops", {"id": 2}, None]})["items"] == [{"id": 2}]
    assert radar.tool_items({"items": "not json"})["items"] == [] and radar.tool_items(None)["items"] == []
    assert radar.tool_items({"items": {"id": 3}})["items"] == [{"id": 3}]


# ------------------------------------------------------------------ final review (24 Dec)
def test_one_outlet_is_counted_once_whatever_its_spelling():
    s = story("n:1", "[en-US] Swedish prosecutors target Rainbet - Decrypt (22 Dec 2026) https://news.google.com/rss/articles/abc", T,
              also=["decrypt.co", "Yahoo", "Decrypt", "Trijo News"])
    assert radar.outlets(s) == 3
    assert "also Yahoo, Trijo News" in radar.disp(s)[1] and "decrypt.co" not in radar.disp(s)[1]


def test_a_later_source_settles_the_date_and_the_score_comes_back():
    a = {"key": "n:a", "check": "news", "level": "low", "urgent": False, "minor": False, "ai_keep": "update", "ai_score": 82,
         "text": "[en-US] CFTC sues California over Kalshi ban - Cryptonews (22 Dec 2026) https://news.google.com/rss/articles/x1",
         "facts": {"event": "lawsuit", "subject": "prediction_market", "scale": "major", "novelty": "new", "story": "cftc california kalshi lawsuit"},
         "pub_checked": "unknown"}
    radar.mark_unsure(a, 69)
    assert a["ai_score"] == 69 and a["ai_raw"] == 82 and a["date_unsure"]
    state = {}
    radar.add_to_stories(state, [a], T)
    b = dict(a, key="n:b", text="[en-GB] CFTC sues California over Kalshi legal action - CoinDesk (22 Dec 2026) https://www.coindesk.com/2026/12/22/cftc",
             pub_checked="2026-12-22T15:00:00Z", ai_score=82)
    b.pop("date_unsure"), b.pop("ai_raw")
    new = radar.add_to_stories(state, [b], T + dt.timedelta(minutes=5))
    s = state["stories"][0]
    assert not new and len(state["stories"]) == 1
    assert not s.get("date_unsure") and s["ai_score"] == 82 and s["pub_checked"] == "2026-12-22T15:00:00Z"


def test_three_outlets_settle_a_date_nobody_could_read():
    mk = lambda k, src: {"key": k, "check": "news", "level": "low", "urgent": False, "minor": False, "ai_keep": "update", "ai_score": 69,
                         "ai_raw": 80, "date_unsure": True, "pub_checked": "unknown",
                         "text": f"[en-US] Nebraska sues the companies behind Chumba and Stake.us - {src} (23 Dec 2026) https://news.google.com/rss/articles/{k}",
                         "facts": {"event": "lawsuit", "subject": "big_brand", "scale": "normal", "novelty": "new", "story": "nebraska sweepstakes casino lawsuit"}}
    state = {}
    radar.add_to_stories(state, [mk("a", "Squawka")], T)
    radar.add_to_stories(state, [mk("b", "Lincoln Journal")], T + dt.timedelta(minutes=5))
    assert state["stories"][0].get("date_unsure")
    radar.add_to_stories(state, [mk("c", "Omaha Herald")], T + dt.timedelta(minutes=10))
    s = state["stories"][0]
    assert not s.get("date_unsure") and s["ai_score"] == 80 and s["pub_checked"] == "sources"


def test_a_story_confirmed_later_still_becomes_a_lead(monkeypatch, capsys):
    A = radar.Alert
    state = {"digest_slot": radar.digest_due(CFG, {}, T)}
    # first seen through a link whose page cannot be opened: no date, so no lead yet
    http_table = {}
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("RADAR_FORCE_DIGEST", "0")
    monkeypatch.setattr(radar, "DEADLINE", [radar.time.time() + 600])
    monkeypatch.setattr(radar, "send_all", lambda *a, **k: None, raising=False)
    blocked = FakeHttp({"api.anthropic.com": fake_ai(SCRIPT), "fairgambling.com": Resp("", 404)})
    radar.deliver(CFG, state, blocked, [A(radar.LOW, "news", "n:r1", "Rainbet licence suspended by Curaçao regulator - Curacao Daily · Curacao Daily https://blocked.test/rainbet")], T, True)
    assert "New lead" not in capsys.readouterr().out
    s = state["stories"][0]
    assert s.get("date_unsure") and not s.get("lead")
    # ten minutes later another outlet, whose page opens and carries today's date
    run_cycle(state, [A(radar.LOW, "news", "n:r2", "Curaçao suspends the licence of Rainbet - Island Post · Island Post https://island.example/rainbet-licence")],
              T + dt.timedelta(minutes=10), monkeypatch)
    out = capsys.readouterr().out
    s = state["stories"][0]
    assert len([x for x in state["stories"] if "ainbet" in x["text"]]) == 1 and not s.get("date_unsure")
    assert "BREAKING" in out and s.get("instant") and s.get("gated"), "the story is sent once its date is settled"
    run_cycle(state, [], T + dt.timedelta(minutes=15), monkeypatch)
    again = capsys.readouterr().out
    assert "New lead" not in again and "BREAKING" not in again


def test_a_broken_step_never_stops_the_cycle(monkeypatch, capsys):
    A = radar.Alert
    state = {"digest_slot": radar.digest_due(CFG, {}, T)}
    monkeypatch.setattr(radar, "apply_caps", lambda *a, **k: 1 / 0)
    run_cycle(state, [A(radar.LOW, "news", "n:r1", "Rainbet licence suspended by Curaçao regulator - Curacao Daily · Curacao Daily https://curacao.example/rainbet")], T, monkeypatch)
    out = capsys.readouterr().out
    assert "stage caps failed: ZeroDivisionError at" in out and state["stories"], "the story is stored although one step failed"
    assert state["trouble"]["n"] == 1
    for i in (1, 2):
        run_cycle(state, [], T + dt.timedelta(minutes=5 * i), monkeypatch)
    assert "Radar needs a look" in capsys.readouterr().out and state["trouble"].get("told")
    monkeypatch.undo()
    run_cycle(state, [], T + dt.timedelta(minutes=20), monkeypatch)
    assert state["trouble"]["n"] == 0


def test_rejudging_ends_by_itself(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(radar, "DEADLINE", [radar.time.time() + 600])
    stories = [story(f"n:{i}", f"[en-US] Local council debates parking rules number {i} - Paper (23 Dec 2026) https://p.example/{i}", T) for i in range(5)]
    cleared = story("n:c", "[de] Stadtfest in Bautzen - Zeitung (23 Dec 2026) https://z.example/1", T, minor=True, ai_keep="drop", ai_score=0)
    state = {"stories": stories + [cleared]}
    assert len(radar.backfill_todo(CFG, state, T)) == 5, "noise that was cleared is not judged again"
    dead = FakeHttp({"api.anthropic.com": Resp("", 500)})
    assert radar.ai_backfill(CFG, dead, state, T, limit=80) == 5      # the AI did not answer: one more try
    assert radar.ai_backfill(CFG, dead, state, T, limit=80) == 0      # second failure: the stories keep the rule-based result
    assert radar.backfill_todo(CFG, state, T) == []


def test_telegram_message_that_cannot_be_formatted_goes_out_plain(monkeypatch):
    monkeypatch.setenv("TELEGRAM_TOKEN", "t"), monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    monkeypatch.setattr(radar.time, "sleep", lambda s: None)
    sent = []

    class H:
        def post(self, url, data=None, **kw):
            sent.append(dict(data))
            return Resp("", 400 if "parse_mode" in data else 200)
    radar.send_telegram(H(), "<b>Stake</b> &amp; Kick <a href=\"https://x.test\">link</a>", CFG, "updates", True)
    assert len(sent) == 2 and "parse_mode" not in sent[1] and sent[1]["text"] == "Stake & Kick link"


def test_chain_that_fell_behind_resumes_where_the_node_still_answers():
    head = 1_000_000

    def node(url, body):
        if body["method"] == "eth_blockNumber":
            return {"result": hex(head)}
        if body["method"] == "eth_getLogs":
            frm = int(body["params"][0]["fromBlock"], 16)
            if head - frm > 10000:
                return {"error": {"message": "Archive requests require a personal token"}}
            return {"result": []}
        return {"result": "0x0"}
    cfg = dict(CFG, wallets=[{"name": "Test hot", "chain": "bsc", "address": "0x" + "ab" * 20}], contracts=[], wallets_csv="none.csv")
    state = {"chainwatch": {"bsc": head - 1_600_000}}
    http = FakeHttp({"bsc-rpc.publicnode.com": node})
    radar.check_chains(cfg, state, http, T)
    assert head - 9500 <= state["chainwatch"]["bsc"] <= head, "the watch is back at the head after one cycle"
    assert state["chain_gaps"]["bsc"]["blocks"] > 1_500_000 and state["health"]["chain:bsc"]["ok"]
    assert radar.RPC_LOGS["arbitrum"] != radar.RPC["arbitrum"]


def chain_cfg(chain="bsc"):
    return dict(CFG, wallets=[{"name": "Test hot", "chain": chain, "address": "0x" + "ab" * 20}], contracts=[], wallets_csv="none.csv")


def test_chain_node_a_few_blocks_behind_is_not_a_fault():
    head, behind = 1_000_000, 25
    asked = []

    def node(url, body):
        if body["method"] == "eth_blockNumber":
            return {"result": hex(head)}
        if body["method"] == "eth_getLogs":
            to = int(body["params"][0]["toBlock"], 16)
            asked.append(to)
            if to > head - behind:
                return {"error": {"message": "block range extends beyond current head block"}}
            return {"result": []}
        return {"result": "0x0"}
    state = {"chainwatch": {"bsc": head - 700}}
    radar.check_chains(chain_cfg(), state, FakeHttp({"bsc-rpc.publicnode.com": node}), T)
    assert max(asked) <= head - behind, "the newest blocks are left for the next cycle"
    assert state["chainwatch"]["bsc"] == head - radar.CHAIN_LAG["bsc"] and "bsc" not in state.get("chain_step", {})
    assert "fail" not in state["health"]["chain:bsc"] and "chain_gaps" not in state
    # and when a node is further behind than that, the place is kept and nothing is made smaller or skipped
    behind = 200
    state = {"chainwatch": {"bsc": head - 5000}}
    radar.check_chains(chain_cfg(), state, FakeHttp({"bsc-rpc.publicnode.com": node}), T)
    assert state["chainwatch"]["bsc"] == head - behind, "read as far as that node has got, not nothing"
    assert "bsc" not in state.get("chain_step", {})
    assert "chain_gaps" not in state and "fail" not in state["health"]["chain:bsc"]


def test_chain_keeps_its_place_when_a_node_fails_half_way():
    head, calls = 1_000_000, [0]
    hot = "0x" + "ab" * 20

    def node(url, body):
        if body["method"] == "eth_blockNumber":
            return {"result": hex(head)}
        if body["method"] == "eth_getLogs":
            p = body["params"][0]
            frm = int(p["fromBlock"], 16)
            if frm > head - 3000:
                calls[0] += 1
                if calls[0] <= 2:
                    return {"error": {"message": "internal error"}}
            if p["topics"][1] is None:  # deposits: one $1,000 transfer in every span
                tok = p["address"][0]
                return {"result": [{"address": tok, "data": hex(1000 * 10 ** radar.MAJOR["bsc"][tok][1]), "topics": [radar.TOPIC["Transfer"], radar.pad("0x" + "cd" * 20), radar.pad(hot)],
                                    "transactionHash": "0x1", "logIndex": "0x0"}]}
            return {"result": []}
        return {"result": "0x0"}
    state = {"chainwatch": {"bsc": head - 9000}}
    http = FakeHttp({"bsc-rpc.publicnode.com": node})
    radar.check_chains(chain_cfg(), state, http, T)
    mid = state["chainwatch"]["bsc"]
    assert head - 9000 < mid < head - 2000 and state["health"]["chain:bsc"].get("fail"), "everything before the failure is kept"
    first = sum(state["flows"][f"bsc:{hot}"].values())
    radar.check_chains(chain_cfg(), state, http, T)
    radar.check_chains(chain_cfg(), state, http, T)
    assert state["chainwatch"]["bsc"] == head - radar.CHAIN_LAG["bsc"]
    spans = -(-(9000 - radar.CHAIN_LAG["bsc"]) // 2000)
    total = sum(state["flows"][f"bsc:{hot}"].values())
    assert first > 0 and round(total) == spans * 1000, "no deposit is counted twice"
    assert "bsc" not in state.get("chain_step", {})


def test_chain_node_that_is_busy_is_asked_again(monkeypatch):
    monkeypatch.setattr(radar.time, "sleep", lambda s: None)
    head, n = 1_000_000, [0]

    def node(url, body):
        if body["method"] == "eth_blockNumber":
            return {"result": hex(head)}
        if body["method"] == "eth_getLogs":
            n[0] += 1
            if n[0] % 3 == 1:
                return Resp("", 429)
            if n[0] % 3 == 2:
                return Resp("<html>busy</html>", 200)
            return {"result": []}
        return {"result": "0x0"}
    state = {"chainwatch": {"bsc": head - 3000}}
    radar.check_chains(chain_cfg(), state, FakeHttp({"bsc-rpc.publicnode.com": node}), T)
    assert state["chainwatch"]["bsc"] == head - radar.CHAIN_LAG["bsc"] and "fail" not in state["health"]["chain:bsc"]


def ledger_node(head, events, keep_state=10 ** 9):
    """A chain node over a list of (block, from, to, amount) transfers of one token."""
    def node(url, body):
        m, p = body["method"], body["params"]
        if m == "eth_blockNumber":
            return {"result": hex(head)}
        if m == "eth_getLogs":
            f, to, tp = int(p[0]["fromBlock"], 16), int(p[0]["toBlock"], 16), p[0]["topics"]
            out = []
            for i, (b, src, dst, amt) in enumerate(events):
                if not f <= b <= to or len(tp) < 2:
                    continue
                want_src = tp[1] if isinstance(tp[1], list) or tp[1] is None else [tp[1]]
                want_dst = tp[2] if len(tp) > 2 else None
                want_dst = want_dst if isinstance(want_dst, list) or want_dst is None else [want_dst]
                if (want_src is None or radar.pad(src) in want_src) and (want_dst is None or radar.pad(dst) in want_dst):
                    out.append({"address": TOK, "data": hex(amt), "blockNumber": hex(b), "transactionHash": f"0x{i:064x}", "logIndex": "0x0",
                                "topics": [radar.TOPIC["Transfer"], radar.pad(src), radar.pad(dst)]})
            return {"result": out}
        if m == "eth_call":
            who = "0x" + p[0]["data"][-40:]
            at = head if p[1] == "latest" else int(p[1], 16)
            if head - at > keep_state:
                return {"error": {"message": "missing trie node"}}
            return {"result": hex(sum(a for b, s_, d_, a in events if b <= at and d_ == who) - sum(a for b, s_, d_, a in events if b <= at and s_ == who))}
        return {"result": "0x0"}
    return node


TOK = "0x" + "70" * 20
BANK, SAFE, POOL = "0x" + "ba" * 20, "0x" + "5a" * 20, "0x" + "c0" * 20
BOTS = ["0x" + f"b{i}" * 20 for i in (1, 2, 3)]


def drain_alerts(head, events, start, **kw):
    cfg = dict(CFG, wallets=[], wallets_csv="none.csv", contracts=[{"name": "Test bank", "chain": "etherlink", "address": BANK, "tokens": [TOK]}])
    state = {"chainwatch": {"etherlink": start}}
    host = radar.RPC["etherlink"].split("//")[1].split("/")[0]
    got = radar.check_chains(cfg, state, FakeHttp({host: ledger_node(head, events, **kw)}), T)
    return [a for a in got if a.key.startswith("drain:")], state


def test_contract_topped_up_and_paid_out_is_not_a_drain():
    """24 Dec 2026: a treasury sent a bank contract $550,000 and it paid it out in four chunks to its
    usual three wallets, as it had done five times that month. It rang twice as a hack."""
    head = 1_000_000
    cycle = [(head - 700, SAFE, BANK, 550_000), (head - 699, BANK, BOTS[0], 150_075), (head - 630, BANK, BOTS[1], 150_075),
             (head - 560, BANK, BOTS[2], 150_075), (head - 490, BANK, BOTS[0], 99_775)]
    got, state = drain_alerts(head, cycle, head - 900)
    assert got == [] and state["chainwatch"]["etherlink"] == head - radar.CHAIN_LAG["etherlink"]
    # the same cycle read seven hours late (the watch had been down) is still not a drain
    old = [(b - 18_000, s_, d_, a) for b, s_, d_, a in cycle]
    got, _ = drain_alerts(head, old, head - 19_500)
    assert got == []


def test_contract_really_drained_rings_once():
    head = 1_000_000
    # the pool filled up over weeks; then everything leaves in three transfers within minutes
    drained = [(head - 400_000, POOL, BANK, 900_000), (head - 300, BANK, BOTS[0], 400_000), (head - 290, BANK, BOTS[0], 300_000),
               (head - 280, BANK, BOTS[1], 200_000)]
    got, _ = drain_alerts(head, drained, head - 900)
    assert len(got) == 1 and "CONTRACT DRAINED" in got[0].text and got[0].level == radar.HIGH


def test_busy_contract_costs_a_handful_of_lookups_not_one_per_payout():
    head = 1_000_000
    calls = [0]
    busy = [(head - 400_000, POOL, BANK, 5_000_000)] + [(head - 800 + i, BANK, BOTS[i % 3], 100 + i) for i in range(600)]
    inner = ledger_node(head, busy)

    def node(url, body):
        calls[0] += 1
        return inner(url, body)
    cfg = dict(CFG, wallets=[], wallets_csv="none.csv", contracts=[{"name": "Test bank", "chain": "etherlink", "address": BANK, "tokens": [TOK]},
                                                                   {"name": "Other", "chain": "etherlink", "address": POOL, "tokens": [TOK]}])
    host = radar.RPC["etherlink"].split("//")[1].split("/")[0]
    got = radar.check_chains(cfg, {"chainwatch": {"etherlink": head - 900}}, FakeHttp({host: node}), T)
    assert not [a for a in got if a.key.startswith("drain:")] and calls[0] < 40


def test_old_payout_is_not_measured_against_todays_balance():
    head = 1_000_000
    # read hours late: the contract paid out a third of what it held, and is empty today for other reasons
    late = [(head - 400_000, POOL, BANK, 900_000), (head - 15_000, BANK, BOTS[0], 300_000), (head - 14_000, BANK, SAFE, 600_000)]
    got, _ = drain_alerts(head, late, head - 16_000, keep_state=128)
    assert got == [], "the node has forgotten the balance of that moment: no guess"
    got, _ = drain_alerts(head, late[:2], head - 16_000)
    assert got == [], "a third of the balance is a payout, whatever the contract holds today"


def test_chain_reads_on_next_cycle_when_time_runs_out():
    head = 1_000_000

    class Short:
        n = 0

        def ok(self, need=0):
            self.n += 1
            return self.n <= 2

    def node(url, body):
        if body["method"] == "eth_blockNumber":
            return {"result": hex(head)}
        return {"result": [] if body["method"] == "eth_getLogs" else "0x0"}
    state = {"chainwatch": {"bsc": head - 9000}, "chain_step": {"bsc": 250, "polygon": {"n": 500, "at": radar.iso(T - dt.timedelta(hours=30))}}}
    radar.check_chains(chain_cfg(), state, FakeHttp({"bsc-rpc.publicnode.com": node}), T, budget=Short())
    assert state["chainwatch"]["bsc"] == head - 9000 + 4000, "two spans read, place kept"
    assert "bsc" not in state["chain_step"], "a size lowered by the old code is forgotten"
    assert radar.chain_step(state, "polygon", T) == 2000 and radar.chain_step(state, "etherlink", T) == 500
    state["chain_step"]["bsc"] = {"n": 250, "at": radar.iso(T)}
    assert radar.chain_step(state, "bsc", T) == 250


def test_date_verdicts_are_matched_by_code(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(radar, "DEADLINE", [radar.time.time() + 600])
    rows = [("Old story about a raid", None, "text a"), ("Fresh story about a licence", None, "text b")]

    def swapped(url, body):
        user = body["messages"][0]["content"]
        refs = radar.re.findall(r"<(d[0-9a-f]{5})>", user)
        # the model answers in the wrong order and numbers them wrongly, but echoes the codes
        items = [{"id": 1, "ref": refs[1], "recency": "fresh"}, {"id": 2, "ref": refs[0], "recency": "old", "event_date": "2024-01-01"}]
        return Resp(data={"content": [{"type": "tool_use", "input": {"items": items}}], "stop_reason": "tool_use", "usage": {}})
    got = radar.ai_verify_dates(CFG, FakeHttp({"api.anthropic.com": swapped}), rows, T, {})
    assert got == {0: ("old", "2024-01-01"), 1: ("fresh", "")}


def test_the_ai_calling_a_rereport_a_new_step_does_not_lift_it():
    state = {"fg_index": {"recent": ["Swedish prosecutor opens investigation into rainbet"]}}
    mk = lambda head, nov: story("n:" + head[:8], f"[en-US] {head} - Decrypt (23 Dec 2026) https://d.example/x", T, ai_score=80, ai_keep="update",
                                 facts={"novelty": nov}, pub_checked="2026-12-23T10:00:00Z")
    late = mk("Swedish prosecutors target Rainbet, the VPN-friendly crypto casino", "follow_up")
    step = mk("Swedish prosecutors charge Rainbet executives after investigation", "follow_up")
    expl = mk("Stake US Exit: What It Means for Kick and Streamers", "follow_up")
    radar.apply_caps(CFG, [late, step, expl], state)
    assert late["fg_dup"] and late["ai_score"] == 55 and late["ai_keep"] == "update"   # listed low, never a lead
    assert step["ai_score"] == 80 and "fg_dup" not in step                              # "charge" is a step our headline does not have
    assert expl.get("analysis") and expl["ai_score"] <= 55                              # "what it means" is commentary whatever the AI calls it
    assert radar.story_cap(dict(late, date_unsure=True), 65, 69) == 55


def test_digest_ranks_the_best_stories_not_the_ones_marked_urgent(monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(radar, "DEADLINE", [radar.time.time() + 600])
    stories = []
    for i in range(30):   # a register changing thirty small licences in one morning, each marked urgent
        stories.append(story(f"reg:anjouan:exp:{i}", f"Anjouan licence ALSI-20251{i:04d} for smallsite{i}.bet moved from valid to expired", T, check="register",
                             level="HIGH", urgent=True, ai_keep="update", ai_score=53, line=f"Anjouan licence for smallsite{i}.bet expired", rubric=radar.RUBRIC,
                             facts={"event": "regulator_action", "subject": "known_online", "scale": "minor", "novelty": "new", "story": f"anjouan smallsite{i} licence expired"}))
    stories.append(story("n:big", "[en-US] Rainbet licence suspended by Curaçao regulator - Curacao Daily (23 Dec 2026) https://curacao.example/rainbet", T,
                         ai_keep="update", ai_score=83, line="Rainbet licence suspended by Curaçao regulator", pub_checked="2026-12-23T10:00:00Z", rubric=radar.RUBRIC,
                         facts={"event": "regulator_action", "subject": "big_brand", "scale": "normal", "novelty": "new", "story": "rainbet curacao licence suspended"}))
    state = {"stories": stories, "fg_index": {"recent": [], "slugs": [], "at": "2099-01-01T00:00:00Z"}}
    http = FakeHttp({"api.anthropic.com": fake_ai({})})
    text = radar.format_digest(CFG, state, http, T + dt.timedelta(minutes=30))
    assert text.index("Rainbet licence suspended") < text.index("Anjouan licence"), "the real story leads the digest"
    assert text.count("Anjouan licence for smallsite") <= 2, "thirty small licence notices are a line or two, not the digest"


FG_SITEMAP = "<urlset>" + "".join(
    f"<url><loc>https://www.fairgambling.com/{k}/{s}</loc><lastmod>{d}T04:00:00.000Z</lastmod></url>" for k, s, d in
    [("news", "editorial-policy", "2026-12-15"), ("news", "kinguin-pulls-rainbet-gift-cards-after-guardian-test", "2026-12-22")]
    + [("news", f"filler-story-number-{i}-about-nothing", "2026-12-10") for i in range(45)]
    + [("news", "california-sues-to-shut-down-kalshi-s-sports-markets", "2026-12-03"),
       ("news", "rollbit-plans-close-to-10m-payout-over-plinko-house-edge", "2026-12-01"),
       ("guides", "check-crypto-casino-license", "2026-08-13"),
       ("spotlight", "the-gambling-industry-is-moving-online", "2026-12-23"),
       ("spotlight", "why-inflation-turns-everyone-into-a-gambler", "2026-08-31"),
       ("pulse", "igaming-weekly-rollbit-s-10m-plinko-payout-cftc-backs-sports-contracts", "2026-12-07")]) + "</urlset>"


def fg_state():
    state = {}
    radar.fg_index(CFG, FakeHttp({"sitemap-editorial": Resp(FG_SITEMAP)}), state, T)
    return state


def test_every_fairgambling_article_is_indexed_from_the_sitemap():
    fg = fg_state()["fg_index"]
    assert fg["recent"][0] == "The gambling industry is moving online"  # a fresh spotlight leads
    assert fg["recent"][1].startswith("Kinguin pulls rainbet")  # then news, in the order it was published
    assert "Rollbit plans close to 10m payout over plinko house edge" in fg["all"]
    assert fg["all"][-1] == "Why inflation turns everyone into a gambler"  # an old spotlight goes last
    assert not any(x.lower().startswith(("editorial", "check crypto", "igaming weekly")) for x in fg["all"])  # pages, guides, recaps
    assert "rollbit-plans-close-to-10m-payout-over-plinko-house-edge" in fg["slugs"]
    assert fg["fresh"] == ["The gambling industry is moving online", "Kinguin pulls rainbet gift cards after guardian test"]


def test_sitemap_down_falls_back_to_the_news_page():
    state = {}
    page = '<a href="/news/kinguin-pulls-rainbet-gift-cards-after-guardian-test">x</a>'
    radar.fg_index(CFG, FakeHttp({"sitemap-editorial": Resp("", 500), "/news": Resp(page), "/spotlight": Resp("")}), state, T)
    assert state["fg_index"]["recent"] == ["Kinguin pulls rainbet gift cards after guardian test"] and "all" not in state["fg_index"]


def test_an_old_story_of_ours_told_again_weeks_later_is_not_news():
    """23 Dec 2026: a forum thread on the Rollbit Plinko payout led the digest at 89, three weeks after
    FairGambling had published it. The AI called it new: the headline was no longer on the news page."""
    state = fg_state()
    it = {"check": "forum", "key": "f:1", "ai_score": 89, "ai_keep": "urgent", "urgent": True,
          "text": "BitcoinTalk: Rollbit Plinko RTP Investigation: Close to $10M in Compensation Planned https://bitcointalk.org/x",
          "facts": {"event": "operator_fault", "subject": "big_brand", "scale": "major", "novelty": "new"}}
    radar.apply_caps(CFG, [it], state)
    assert it["ai_score"] == 30 and it["ai_keep"] == "report" and not it["urgent"] and it["fg_dup"].startswith("Rollbit plans")
    assert "Rollbit plans close to 10m payout over plinko house edge" in radar.fg_related(
        state, ["Rollbit to refund players after Plinko error"])  # and the AI is shown our old headline


def test_an_old_headline_of_ours_does_not_bury_new_news_with_the_same_words():
    """California sued Kalshi (our story, weeks old). The CFTC suing California later is a new event."""
    state = fg_state()
    new = {"check": "news", "key": "n:1", "ai_score": 73, "ai_keep": "update", "urgent": False,
           "text": "CFTC Sues California Over Attempt to Block Kalshi Sports Markets - TokenPost https://tokenpost.com/x",
           "facts": {"event": "lawsuit", "subject": "prediction_market", "scale": "normal", "novelty": "new"}}
    radar.apply_caps(CFG, [new], state)
    assert new["ai_score"] == 73 and "fg_dup" not in new
    late = dict(new, text="California sues Kalshi to shut down its sports markets - Example https://example.com/x",
                facts=dict(new["facts"], novelty="repeat", fg_covered=True))
    radar.apply_caps(CFG, [late], state)  # the AI saw the same event as ours: a late re-report
    assert late["ai_score"] == 30 and late["fg_dup"].startswith("California sues")


def test_a_crypto_exchange_hack_is_not_an_online_casino_story():
    """24 Dec 2026: sixteen reports on the Paribu exchange hack scored 42, one was filed under
    "online gambling operator" and scored 87."""
    d = {"event": "money_lost", "subject": "known_online", "scale": "major", "novelty": "follow_up",
         "story": "paribu exchange hack", "line": "Paribu to cover all losses after its hot wallet incident"}
    it = {"check": "news", "key": "n:2", "text": "Crypto Exchange Paribu Aims to Cover All Losses After Hot Wallet Security Incident"
                                                 " - Crowdfund Insider https://example.com/p"}
    radar.subject_guard(CFG, it, d)
    assert d["subject"] == "crypto_other" and 55 <= radar.fact_score(d) <= 65
    assert radar.fact_score(dict(d, novelty="new", origin="official_document")) <= 65  # never a lead
    casino = {"event": "money_lost", "subject": "known_online", "scale": "major", "novelty": "new", "story": "dope casino hack",
              "line": "Nine crypto casinos offline as $5.3M bankroll is drained"}
    radar.subject_guard(CFG, {"check": "news", "key": "n:3", "text": casino["line"] + " - Example https://example.com/c"}, casino)
    assert casino["subject"] == "known_online" and radar.fact_score(casino) >= 85
    brand = {"event": "money_lost", "subject": "known_online", "scale": "normal", "novelty": "new", "story": "duelbits wallet hack",
             "line": "Duelbits hot wallet drained of $7M"}
    radar.subject_guard(CFG, {"check": "news", "key": "n:4", "text": brand["line"] + " - Example https://example.com/d"}, brand)
    assert brand["subject"] == "known_online"  # a watched brand needs no gambling word next to it


def test_one_event_gets_one_subject():
    state = {"stories": [{"check": "news", "first": radar.iso(T), "last": radar.iso(T), "text": "x",
                          "facts": {"story": "paribu exchange hack", "subject": "crypto_other"}} for _ in range(3)]}
    stray = {"check": "news", "key": "n:5", "text": "Paribu betting on a quick recovery after the hack - Example https://example.com/q",
             "ai_score": 87, "facts": {"event": "money_lost", "subject": "known_online", "scale": "major", "novelty": "follow_up",
                                       "story": "paribu exchange hack"}}
    other = {"check": "news", "key": "n:6", "text": "Casino hacked", "ai_score": 87,
             "facts": {"event": "money_lost", "subject": "known_online", "scale": "major", "novelty": "new", "story": "dope casino hack"}}
    radar.settle_subjects(state, [stray, other], T)
    assert stray["facts"]["subject"] == "crypto_other" and stray["ai_score"] <= 65
    assert other["facts"]["subject"] == "known_online" and other["ai_score"] == 87


def test_a_site_that_flaps_with_the_same_notice_is_told_once(monkeypatch):
    """vismund.casino showed "Withdrawals are temporarily paused", came back, showed it again a day later:
    two BREAKING alerts for one fact."""
    notice = ("notice", 'page says: "Withdrawals are temporarily paused"')
    state = {"sites": {"flap.casino": {"s": "up", "n": 5, "r": "up", "w": "", "at": radar.iso(T)}}}
    seq = iter([notice, notice, ("up", ""), ("up", ""), notice, notice, ("up", ""), ("up", ""), ("down", "timeout"), ("down", "timeout")])
    monkeypatch.setattr(radar, "classify_site", lambda http, d: next(seq))
    cfg, told = dict(CFG, sites=["flap.casino"]), []
    for i in range(10):
        told += [a.text for a in radar.check_sites(cfg, state, FakeHttp({}), T + dt.timedelta(hours=6 * i)) if a.key.startswith("site:")]
    assert len([x for x in told if "notice" in x]) == 1 and len([x for x in told if "down" in x]) == 1


def test_a_routine_wallet_transfer_is_never_a_lead():
    big = {"check": "chain", "key": "out:0xabc:0x1", "ai_score": 100, "ai_keep": "urgent", "urgent": True,
           "text": "OUTFLOW: Duel.com sent $600,000 USDC on eth. https://etherscan.io/tx/0xabc"}
    parked = dict(big, key="out:0xdef:0x1", text="OUTFLOW: Duel.com sent $600,000 USDC to a new wallet [PARKED] on eth. https://etherscan.io/tx/0xdef")
    radar.apply_caps(CFG, [big, parked], {})
    assert big["ai_score"] == 65 and big["ai_keep"] == "update" and not big["urgent"]
    assert parked["ai_score"] == 100 and parked["ai_keep"] == "urgent"


# ---------------------------------------------------------------- the ledger and the new judge
def judged(state, alerts, t, monkeypatch, script):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("RADAR_FORCE_DIGEST", "0")
    monkeypatch.setattr(radar, "DEADLINE", [radar.time.time() + 600])
    http = FakeHttp({"api.anthropic.com": fake_ai(script), "example": FRESH, "fairgambling.com": Resp("", 404)})
    radar.deliver(CFG, state, http, alerts, t, True)
    return state


CASE = {"kestrel": {"relevance": 3, "gambling_link": "online operator", "who": "kestrel", "who_kind": "crypto_exchange", "act": "hack_or_theft",
                    "obj": "hot wallet", "tier": 95, "kind": "news_report"},
        "orbit casino hacked": {"relevance": 3, "gambling_link": "Orbit casino", "who": "orbit", "who_kind": "crypto_casino", "act": "hack_or_theft",
                                "obj": "hot wallet", "tier": 85, "kind": "news_report"},
        "orbit charged": {"relevance": 3, "gambling_link": "Orbit casino", "who": "orbit", "who_kind": "crypto_casino", "act": "charge_or_indictment",
                          "obj": "founders", "tier": 85, "kind": "news_report", "new_fact": "Prosecutors charged two Orbit founders with fraud"},
        "orbit explained": {"relevance": 3, "gambling_link": "Orbit casino", "who": "orbit", "who_kind": "crypto_casino", "act": "hack_or_theft",
                            "obj": "hot wallet", "tier": 85, "kind": "opinion_or_explainer"}}


def test_the_proof_of_gambling_must_be_in_the_item(monkeypatch, capsys):
    """An exchange hack the AI files as casino news with top marks: its proof words are not in the item,
    so it is adjacent news, capped at 60, and never rings."""
    state = {"digest_slot": radar.digest_due(CFG, {}, T)}
    judged(state, [radar.Alert(radar.LOW, "news", "n:k1", "Kestrel freezes withdrawals after $14M hot wallet hack - Daily · Daily https://d.example/kestrel")],
           T, monkeypatch, CASE)
    s = state["stories"][0]
    assert s["v"]["rel"] == 1 and s["ai_score"] == 60 and s["ai_keep"] == "update"
    out = capsys.readouterr().out
    assert "BREAKING" not in out and "New lead" not in out


def test_a_story_is_told_once_and_a_real_step_once_more(monkeypatch, capsys):
    A = radar.Alert
    state = {"digest_slot": radar.digest_due(CFG, {}, T)}
    judged(state, [A(radar.LOW, "news", "n:o1", "Orbit casino hacked for $3M, withdrawals paused - Wire · Wire https://w.example/orbit-hack")], T, monkeypatch, CASE)
    assert "BREAKING" in capsys.readouterr().out
    sid = state["stories"][0]["sid"]
    rec = radar.led_get(state, sid)
    assert rec["who"] == "orbit" and radar.told_at(rec, ("instant",))
    # the same hack under another headline, and an explainer about it: sources, never sent
    judged(state, [A(radar.LOW, "news", "n:o2", "Hackers take $3M from Orbit casino hot wallet - Other · Other https://o.example/orbit"),
                   A(radar.LOW, "news", "n:o3", "Orbit explained: what the casino hack means for players - Blog · Blog https://b.example/orbit")],
           T + dt.timedelta(minutes=10), monkeypatch, dict(CASE, **{"orbit casino hot": CASE["orbit explained"]}))
    out = capsys.readouterr().out
    assert "BREAKING" not in out and "New lead" not in out
    assert len([s for s in state["stories"] if s.get("sid") == sid and s.get("ai_score", 0) >= 40]) == 1 and radar.led_get(state, sid)["n"] >= 2
    # a real new step: charges. It is sent, but not twice within six hours of the first push
    judged(state, [A(radar.LOW, "news", "n:o4", "Orbit charged: prosecutors indict two founders of the casino - Wire · Wire https://w.example/orbit-charged")],
           T + dt.timedelta(hours=1), monkeypatch, CASE)
    step = next(s for s in state["stories"] if s.get("step"))
    assert step["sid"] == sid and radar.led_get(state, sid)["steps"][-1][1] == "charge_or_indictment"
    assert "BREAKING" not in capsys.readouterr().out and not step.get("instant")
    # nothing clears what was told: not even wiping the flags on the stories
    for s in state["stories"]:
        for f in ("instant", "lead", "shown"):
            s.pop(f, None)
    assert not radar.may_push(state, state["stories"][0], T + dt.timedelta(hours=2))
    assert radar.may_push(state, step, T + dt.timedelta(hours=8))   # the step may go out once the six hours are over


def test_finder_proposes_the_same_event_under_other_words():
    f = radar.Finder()
    f.add("s1", "Federal regulator sues the state of Nevaria over its ban on Foresight event contracts")
    f.add("s2", "Port Alba police arrest 7 foreigners over an online betting site")
    for i in range(40):
        f.add(f"x{i}", f"Unrelated company number {i} announces quarterly results in sector {i}")
    assert f.candidates("Nevaria taken to court by federal regulator in Foresight contracts fight")[0][0] == "s1"
    assert f.candidates("Seven foreigners held by Port Alba police for running gambling website")[0][0] == "s2"
    assert not f.candidates("Football club signs new striker from rival")


def test_a_new_step_needs_a_fact_that_is_new():
    rec = {"id": "s1", "line": "Orbit casino hacked for $3M", "head": "", "act": "hack_or_theft", "who": "orbit", "steps": []}
    assert radar.step_ok(rec, {"new_fact": "Prosecutors charged two founders with fraud", "act": "charge_or_indictment", "who": "orbit"})
    assert not radar.step_ok(rec, {"new_fact": "The casino was hacked for $3M", "act": "hack_or_theft", "who": "orbit"})
    assert radar.step_ok(rec, {"new_fact": "The loss is now put at $9M", "act": "hack_or_theft", "who": "orbit"})
    assert not radar.step_ok(rec, {"new_fact": "", "act": "court_ruling"})


def test_the_system_prompt_is_the_same_for_every_batch(monkeypatch):
    """Anything that changes per batch in the system text would make every call write the prompt cache again."""
    seen = []
    monkeypatch.setattr(radar, "ai_call_tool", lambda http, key, acfg, system, user, tool, **k: seen.append(system) or {"quick": [], "full": []})
    monkeypatch.setattr(radar, "DEADLINE", [radar.time.time() + 600])
    mk = lambda i: {"check": "news", "key": f"n:{i}", "text": f"Casino story {i} - Wire https://w.example/{i}", "urgent": False, "minor": False, "level": radar.LOW}
    state = {"fg_index": {"recent": ["Our own headline one"], "all": ["Our own headline one"]}}
    radar.judge2(CFG, None, [mk(1)], state, "k", CFG.get("ai", {}))
    state["fg_index"]["recent"] = ["Another headline"]
    radar.judge2(CFG, None, [mk(2), mk(3)], state, "k", CFG.get("ai", {}))
    assert len(seen) == 2 and seen[0] == seen[1] and "{tier1}" not in seen[0]


def test_the_story_the_ai_names_must_look_like_the_item():
    """A licence application was hung on a ban in another country, a trial in one region on a verdict in another."""
    f = radar.Finder()
    f.add("s1", "Dutch Gaming Commission keeps ban on an online casino and sportsbook on one domain")
    f.add("s2", "Kamchatka court convicts six members of a crime group over an underground casino")
    f.add("s3", "Seven Chinese and Indonesian nationals held over a transnational online gambling website network")
    for i in range(40):
        f.add(f"x{i}", f"Unrelated company number {i} announces quarterly results in sector {i}")
    item = lambda text: {"check": "news", "key": "n:1", "text": text + " - Outlet (24 Dec 2026) https://o.example/a"}
    assert not radar.plausible(f, item("Hard Rock Bet Applies For Online Casino, Sportsbook License In Pennsylvania"), "s1")
    assert not radar.plausible(f, item("Six residents of the Samara region will be tried for an underground casino"), "s2")
    assert radar.plausible(f, item("7 Indonesian and Chinese men held in online gambling website network to be handed over"), "s3")


def pacer_feed(*entries):
    return "<rss><channel>" + "".join(
        f"<item><title><![CDATA[{title}]]></title><pubDate>Wed, 23 Dec 2026 11:00:00 GMT</pubDate><link>https://ecf.nysd.uscourts.gov/cgi-bin/DktRpt.pl?{n}</link>"
        f"<description><![CDATA[[{doc}] (<a href=\"https://ecf.nysd.uscourts.gov/doc1/{n}\">{n}</a>)]]></description></item>"
        for n, (title, doc) in enumerate(entries, 1)) + "</channel></rss>"


def test_court_filing_feeds_raise_real_filings_in_watched_cases():
    ccfg = {"pacer_courts": ["nysd"], "pacer_names": ["Kalshi", "KalshiEX", "Stake.us"], "pacer_per_run": 1}
    st, cur = {}, {}
    old = [("1:26-cv-00001 KalshiEX LLC v. Hendrick", "Complaint"), ("1:26-cv-00002 Smith v. Jones", "Complaint")]
    run = lambda entries: radar.pacer_feeds(ccfg, st, seen, FakeHttp({"ecf.nysd": Resp(pacer_feed(*entries))}), T, cur)
    seen = radar.Seen([])
    assert run(old) == []                                     # the first reading of a court only records what is there
    got = run(old + [("1:26-cv-00001 KalshiEX LLC v. Hendrick", "Order on Motion for Preliminary Injunction"),
                     ("1:26-cv-00001 KalshiEX LLC v. Hendrick", "Notice of Appearance"),
                     ("1:26-cv-00009 Doe v. Sweepsteaks Limited d/b/a Stake.us", "Complaint"),
                     ("1:26-cv-00010 Mistake.us Holdings v. Roe", "Complaint"),
                     ("1:26-cv-00011 Brown v. Green", "Order")])
    texts = [a.text for a in got]
    assert len(texts) == 2 and "Preliminary Injunction" in texts[0] and "Stake.us" in texts[1] and all(a.check == "pages" for a in got)
    assert run(old) == [] and "NYSD" in texts[0]


def test_a_lookalike_telegram_channel_is_never_believed():
    post = lambda ch, n, text: (f'<div class="tgme_widget_message_wrap"><div class="tgme_widget_message" data-post="{ch}/{n}">'
                                f'<div class="tgme_widget_message_text js-message_text" dir="auto">{text}</div>'
                                f'<a class="tgme_widget_message_date" href="https://t.me/{ch}/{n}"><time datetime="2026-12-23T11:00:00+00:00"></time></a></div></div>')
    page = lambda ch, subs, n, text: (f'<div class="tgme_channel_info_counter"><span class="counter_value">{subs}</span> <span class="counter_type">subscribers</span></div>'
                                      + post(ch, n, text))
    cfg = dict(CFG, telegram_channels={"per_run": 5, "list": [{"name": "fakecasino", "kind": "casino"}, {"name": "realcasino", "kind": "casino"}]})
    state = {}
    table = {"t.me/s/fakecasino": Resp(page("fakecasino", "425", 1, "hello")), "t.me/s/realcasino": Resp(page("realcasino", "41.2K", 1, "hello"))}
    radar.check_telegram(cfg, state, FakeHttp(table), T)
    table = {"t.me/s/fakecasino": Resp(page("fakecasino", "425", 2, "Withdrawals are paused, verify now to release your funds")),
             "t.me/s/realcasino": Resp(page("realcasino", "41.2K", 2, "Withdrawals are paused while we investigate a hot wallet incident"))}
    got = radar.check_telegram(cfg, state, FakeHttp(table), T)
    assert len(got) == 1 and "realcasino" in got[0].text and state["tg"]["small"] == {"fakecasino": 425}


def test_no_credit_holds_the_news_and_says_so_once(monkeypatch, capsys):
    """24 Dec 2026: the API account ran out of credit. News must wait for it, not go out unjudged by keyword
    rules, and the reader is told what to do, once."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("RADAR_FORCE_DIGEST", "0")
    monkeypatch.setattr(radar, "DEADLINE", [radar.time.time() + 600])
    monkeypatch.setattr(radar.time, "sleep", lambda s: None)
    broke = Resp(status=400, data={"error": {"message": "Your credit balance is too low to access the Anthropic API."}})
    state = {"digest_slot": radar.digest_due(CFG, {}, T)}
    A = radar.Alert
    http = FakeHttp({"api.anthropic.com": broke, "fairgambling.com": Resp("", 404)})
    for i in range(5):  # more cycles than the three tries after which an item used to go out by rule
        radar.deliver(CFG, state, http, [A(radar.HIGH, "news", "n:h1", "Orbit casino hacked for $3M, police raid its office - Wire · Wire https://w.example/orbit")] if i == 0 else [],
                      T + dt.timedelta(minutes=5 * i), True)
    out = capsys.readouterr().out
    assert state["ai_error"] == radar.NO_CREDIT and len(state["ai_queue"]) == 1 and not state.get("stories")
    assert out.count("no credit left") == 1 and "BREAKING" not in out
    # credit is back: the waiting item is judged and sent
    http = FakeHttp({"api.anthropic.com": fake_ai({"orbit": CASE["orbit casino hacked"]}), "example": FRESH, "fairgambling.com": Resp("", 404)})
    radar.deliver(CFG, state, http, [], T + dt.timedelta(minutes=30), True)
    assert not state.get("ai_error") and not state["ai_queue"] and "BREAKING" in capsys.readouterr().out and "credit_told" not in state


def test_poland_blocklist_tells_the_first_time_a_brand_is_blocked():
    reg = lambda doms: "<Rejestr>" + "".join(f"<PozycjaRejestru><Lp>{i}</Lp><AdresDomeny>{d}</AdresDomeny><DataWpisu>2026-12-09T10:00:00</DataWpisu></PozycjaRejestru>"
                                             for i, d in enumerate(doms)) + "</Rejestr>"
    filler = [f"randomsite{i}.com" for i in range(1200)]
    regs = {}
    assert radar.poland_blocklist(CFG, regs, FakeHttp({"hazard.mf.gov.pl": Resp(reg(filler + ["stake360.org", "mistakes.net"]))}), T) == []
    assert regs["poland"]["brands"] == ["stake"]
    got = radar.poland_blocklist(CFG, regs, FakeHttp({"hazard.mf.gov.pl": Resp(reg(filler + ["stake360.org", "stake777.com", "roobet-pl.com"]))}), T)
    assert len(got) == 1 and "ROOBET" in got[0].text and "roobet-pl.com" in got[0].text


def test_another_outlet_writing_up_our_own_reporting_is_not_a_lead():
    """24 Dec 2026: "Curaçao Casino Files leak shows Stake paid $387.7m to affiliates" went out as a lead. It was our own story."""
    it = {"check": "news", "key": "n:own", "ai_score": 75, "ai_keep": "update", "urgent": False,
          "text": "[en-US] Curaçao Casino Files leak shows Stake paid $387.7m to affiliates in 2025 - Tribuna.com (24 Dec 2026) https://t.example/x",
          "facts": {"novelty": "follow_up"}}
    other = dict(it, key="n:o2", text="[en-US] Stake fined $2m by Curaçao regulator - Tribuna.com (24 Dec 2026) https://t.example/y")
    radar.apply_caps(CFG, [it, other], {})
    assert it["ai_score"] == 30 and it["fg_dup"] and other["ai_score"] == 75 and "fg_dup" not in other


def test_our_articles_are_described_to_the_judge():
    state = {}
    radar.led_fg(state, [("spotlight", "top-10-findings-from-the-leaked-cura-ao-casino-files", "2026-12-18")], T)
    page = '<html><head><meta property="og:description" content="Stake paid $387.7M to affiliates in 2025, and nine other findings from 40,000 leaked filings."></head></html>'
    assert radar.fg_describe(FakeHttp({"fairgambling.com/spotlight/top-10": Resp(page)}), state, T) == 1
    rec = state["ledger"][0]
    assert "387.7M" in rec["desc"] and "387.7M" in radar.known_line(rec, T) and "published by us" in radar.known_line(rec, T)
    assert radar.fg_describe(FakeHttp({}), state, T) == 0     # read once
    assert radar.led_finder(state).candidates("Curacao leak shows Stake paid $387.7m to affiliates", floor=0.05)[0][0] == rec["id"]


def test_a_story_scored_by_older_rules_is_never_sent_late(monkeypatch, capsys):
    """24 Dec 2026, an hour after the new judge went live: two stories still carrying scores from the old table
    (79 and 75) were sent as leads by the rule that looks again at recent unsent stories."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("RADAR_FORCE_DIGEST", "0")
    monkeypatch.setattr(radar, "DEADLINE", [radar.time.time() + 600])
    mk = lambda key, rubric: story(key, f"[en-US] Lawyer says his client knew nothing of the gambling website {key[-1]} - Outlet (23 Dec 2026) https://o.example/{key[-1]}",
                                   T, ai_keep="update", ai_score=79, line=f"Lawyer says his client knew nothing of the gambling website {key[-1]}", rubric=rubric,
                                   pub_checked="2026-12-23T10:00:00Z", facts={"novelty": "follow_up"})
    state = {"digest_slot": radar.digest_due(CFG, {}, T), "ripe_from": radar.iso(T - dt.timedelta(hours=1)), "ledger_v": 1, "once_v": 1,
             "stories": [mk("n:a", "5"), mk("n:b", radar.RUBRIC)]}
    radar.deliver(CFG, state, FakeHttp({"api.anthropic.com": fake_ai({}), "fairgambling.com": Resp("", 404)}), [], T + dt.timedelta(minutes=5), True)
    out = capsys.readouterr().out
    assert "website b" in out and "website a" not in out


def test_known_stories_file_and_the_leak_by_any_name(tmp_path, monkeypatch):
    (tmp_path / "known_stories.txt").write_text("# note\n2026-04-15 | The Curaçao Casino Files: 40,000 leaked filings\n", encoding="utf-8")
    state = {}
    monkeypatch.setattr(radar, "KNOWN_FILE", "known_stories.txt")
    assert radar.led_known(state, str(tmp_path), T) == 1 and radar.led_known(state, str(tmp_path), T) == 0
    rec = state["ledger"][0]
    assert rec["fg"] and "published by us 15 Apr" in radar.known_line(rec, T)
    for head in ("Leaked Curaçao filings show Shuffle paid streamers $40M", "Curacao leak: what Rollbit earned", "Stake numbers in the Curaçao Casino Files"):
        it = {"check": "news", "key": "n:1", "ai_score": 75, "ai_keep": "update", "urgent": False, "text": f"[en-US] {head} - Outlet (24 Dec 2026) https://o.example/x"}
        radar.apply_caps(CFG, [it], state)
        assert it["ai_score"] == 30 and it["fg_dup"], head
