"""Offline tests: nothing here touches the internet. Run with:  python -m pytest tests -q"""
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("ANTHROPIC_API_KEY", None)
import yaml  # noqa: E402

import radar  # noqa: E402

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
    stale = dict(old, first=radar.iso(T - dt.timedelta(days=9)))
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
    assert len(out) == 1 and "NEW US FEDERAL COURT CASE" in out[0].text and "Second State" in out[0].text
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
    """Stands in for the AI: answers every numbered row by looking for a keyword in it."""
    def answer(url, body):
        tool = body["tools"][0]["name"]
        user = body["messages"][0]["content"]
        rows = radar.re.findall(r"(?m)^(\d+)\. (.*)$", user if isinstance(user, str) else json.dumps(user))
        items = []
        for n, row in rows:
            if tool == "dates":
                items.append({"id": int(n), "recency": "fresh", "event_date": ""})
                continue
            f = next((v for k, v in script.items() if k.lower() in row.lower()), None) or \
                {"event": "other", "subject": "not_gambling", "scale": "minor", "novelty": "new", "story": "unrelated item " + n}
            d = dict(f, id=int(n), why="test")
            if tool != "rank":
                sc = radar.fact_score(d) or 0
                d.update(keep="urgent" if sc >= 85 else ("update" if sc >= 40 else "drop"), line=row[:120], topic="police", score=sc)
            items.append(d)
        return Resp(data={"content": [{"type": "tool_use", "input": {"items": items}}], "stop_reason": "tool_use",
                          "usage": {"input_tokens": 100, "output_tokens": 100}})
    return answer


FRESH = '<meta property="article:published_time" content="2026-12-23T10:00:00Z"><article><h1>Story</h1><p>Published today.</p></article>'
SCRIPT = {
    "rainbet": {"event": "regulator_action", "subject": "big_brand", "scale": "normal", "novelty": "new",
                "story": "rainbet curacao licence suspended", "origin": "local_outlet"},
    "1xbet": {"event": "criminal", "subject": "known_online", "scale": "normal", "novelty": "new",
              "story": "nepal 1xbet agents arrested", "origin": "local_outlet"},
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
                      A(radar.LOW, "news", "n:x1", "Five 1xBet agents arrested in Kathmandu - Nepal Post · Nepal Post https://nepal.example/1xbet")], t1, monkeypatch)
    first = {s["key"]: s for s in state["stories"]}
    assert {"n:r1", "n:x1"} <= set(first)
    lead_txt = capsys.readouterr().out
    assert "New lead" in lead_txt and "Rainbet" in lead_txt          # a strong story goes out at once, quietly
    # ten minutes later two more outlets report the same arrests
    run_cycle(state, [A(radar.LOW, "news", "n:x2", "Police arrest five agents of 1xBet - Other Post · Other Post https://other.example/1xbet"),
                      A(radar.LOW, "outlets", "o:x3", "Nepal: 1xBet agents held over illegal betting - Third · Third https://third.example/1xbet")],
              t1 + dt.timedelta(minutes=10), monkeypatch)
    xbet = [s for s in state["stories"] if "1xbet" in s["text"].lower()]
    assert len(xbet) == 1 and xbet[0]["sources"] >= 2, "three reports of one event are one story with more sources"
    assert "New lead" not in capsys.readouterr().out                 # and nobody is told twice
    # the alerts come round again (feeds keep listing them): nothing new
    n = len(state["stories"])
    run_cycle(state, [A(radar.LOW, "news", "n:x2", "Police arrest five agents of 1xBet - Other Post · Other Post https://other.example/1xbet")],
              t1 + dt.timedelta(minutes=20), monkeypatch)
    assert len(state["stories"]) == n
    # two digests in a row: the score a story was shown with stays the same
    run_cycle(state, [], t1 + dt.timedelta(minutes=30), monkeypatch, digest=True)
    d1 = capsys.readouterr().out
    pins = {s["key"]: s.get("dfix") for s in state["stories"]}
    assert all(v is not None for k, v in pins.items() if k in ("n:r1", "n:x1")), "digest scores are saved with the story"
    run_cycle(state, [], t1 + dt.timedelta(hours=4), monkeypatch, digest=True)
    d2 = capsys.readouterr().out
    assert pins == {s["key"]: s.get("dfix") for s in state["stories"]}
    score_of = lambda txt, word: radar.re.findall(r"(\d+)/100[^\n]*\n?[^\n]*" + word, txt, radar.re.I)[:1]
    assert score_of(d1, "rainbet") == score_of(d2, "rainbet") != []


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
