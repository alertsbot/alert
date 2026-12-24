"""The reader's verdicts: buttons under alerts, what a tap changes, what the judge reads, the scorecard, and the
merging of two records of one story. Every name and headline here is invented. Nothing touches the internet."""
import datetime as dt
import json
import os
import sys

RADAR_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RADAR_DIR)
import yaml  # noqa: E402

import radar  # noqa: E402

radar.KNOWN_FILE = ""
T = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone.utc)
CFG = yaml.safe_load(open(os.path.join(RADAR_DIR, "config.yaml"), encoding="utf-8"))
H = dt.timedelta(hours=1)


class Resp:
    def __init__(self, data=None, status=200):
        self._data, self.status_code = data, status

    def json(self):
        return self._data

    def raise_for_status(self):
        pass


class Tg:
    """Telegram stand-in: hands out the queued updates once and records every call."""

    def __init__(self, updates=()):
        self.updates, self.calls = list(updates), []

    def post(self, url, data=None, json=None, **kw):
        method = url.rsplit("/", 1)[-1]
        self.calls.append((method, data or json))
        if method == "getUpdates":
            ups, self.updates = self.updates, []
            return Resp({"ok": True, "result": [u for u in ups if u["update_id"] >= int(data["offset"])]})
        if method == "sendMessage":
            return Resp({"ok": True, "result": {"message_id": 900 + len(self.calls)}})
        if "anthropic" in url:
            return Resp(self.ai(json))
        return Resp({"ok": True, "result": True})


def state_with(*lines):
    st = {"ledger": [], "stories": []}
    for i, (line, told) in enumerate(lines):
        rec = radar.led_new(st, T - (len(lines) - i) * H, line, line, {"who": "", "act": ""}, 78, seed=f"k{i}")
        if told:
            radar.led_told(st, rec["id"], T - (len(lines) - i) * H, "lead", 78, line)
        st["stories"].append({"check": "news", "key": f"k{i}", "text": line + " · Wire · https://example.test/" + str(i), "sid": rec["id"],
                              "ai_score": 78, "ai_keep": "update", "first": radar.iso(T), "last": radar.iso(T), "sig": []})
    return st


def tap(uid, data, chat="42", mid=7):
    return {"update_id": uid, "callback_query": {"id": "c" + str(uid), "data": data, "message": {"message_id": mid, "chat": {"id": int(chat)}}}}


def env(monkeypatch):
    monkeypatch.setenv("TELEGRAM_TOKEN", "x")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")


def test_too_high_caps_the_story_and_a_later_report_of_it(monkeypatch):
    env(monkeypatch)
    st = state_with(("Lawyer of the arrested site owner says the case is political", True))
    tok = radar.fb_open(st, st["stories"][0], T, "lead")
    http = Tg([tap(5, f"fb|{tok}|high")])
    radar.fb_read(CFG, st, http, T)
    rec = st["ledger"][0]
    assert rec["cap"] == 55 and st["stories"][0]["ai_score"] == 55 and st["tg_offset"] == 6
    assert any(m == "editMessageReplyMarkup" for m, _ in http.calls)
    it = {"check": "news", "key": "n2", "text": "Another report · Wire · https://example.test/9", "sid": rec["id"], "ai_score": 80, "ai_keep": "urgent", "urgent": True}
    radar.apply_caps(CFG, [it], st)
    assert it["ai_score"] == 55 and it["ai_keep"] == "update" and not it["urgent"]


def test_a_tap_from_another_chat_changes_nothing(monkeypatch):
    env(monkeypatch)
    st = state_with(("Casino X loses its licence", True))
    tok = radar.fb_open(st, st["stories"][0], T, "lead")
    radar.fb_read(CFG, st, Tg([tap(5, f"fb|{tok}|off", chat="99")]), T)
    assert "cap" not in st["ledger"][0] and not st.get("feedback")


def test_not_gambling_is_never_pushed_again(monkeypatch):
    env(monkeypatch)
    st = state_with(("Supermarket group Casino sells its stores", True))
    tok = radar.fb_open(st, st["stories"][0], T, "lead")
    radar.fb_read(CFG, st, Tg([tap(1, f"fb|{tok}|off")]), T)
    s = dict(st["stories"][0], step="a new buyer")
    assert st["ledger"][0]["cap"] == 20 and radar.may_push(st, s, T + 30 * H) is False


def test_repeat_joins_the_story_already_told_and_goes_quiet(monkeypatch):
    env(monkeypatch)
    st = state_with(("Thai police arrest the owner of gambling site Jom Phalang in Bangkok", True),
                    ("Owner of Thai gambling site Jom Phalang arrested by police in Bangkok raid", True))
    first, second = st["ledger"]
    tok = radar.fb_open(st, st["stories"][1], T, "lead")
    radar.fb_read(CFG, st, Tg([tap(1, f"fb|{tok}|rep")]), T)
    assert [r["id"] for r in st["ledger"]] == [first["id"]]          # one record left
    assert len(first["told"]) == 2 and first["quiet"] > radar.iso(T + 40 * H)
    assert all(s["sid"] == first["id"] for s in st["stories"])
    assert radar.may_push(st, dict(st["stories"][1], step="x"), T + 7 * H) is False
    assert st["feedback"][-1]["sid"] == first["id"]


def test_we_covered_it_makes_it_a_known_story_and_can_be_taken_back(monkeypatch):
    env(monkeypatch)
    st = state_with(("Leaked filings show Casino Y paid 300M to affiliates", True))
    tok = radar.fb_open(st, st["stories"][0], T, "lead")
    radar.fb_read(CFG, st, Tg([tap(1, f"fb|{tok}|cov")]), T)
    rec = st["ledger"][0]
    assert rec["fg"] and "published by us" in radar.known_line(rec, T)
    radar.fb_read(CFG, st, Tg([tap(2, f"fb|{tok}|ok")]), T)
    assert not rec.get("fg") and "published by us" not in radar.known_line(rec, T)
    assert [x["code"] for x in st["feedback"]] == ["ok"]             # the second tap replaced the first


def test_a_thumb_down_under_a_digest_asks_why(monkeypatch):
    env(monkeypatch)
    st = state_with(("Story one about a casino", True), ("Story two about a sportsbook", True))
    toks = [radar.fb_open(st, s, T, "digest", i) for i, s in enumerate(st["stories"], 1)]
    keys = radar.fb_digest_keys(toks)
    assert [b["text"] for row in keys["inline_keyboard"] for b in row] == ["👎 1", "👎 2"]
    back = radar.fb_read(CFG, st, Tg([tap(1, f"fq|{toks[1]}")]), T)
    assert len(back) == 1 and "Story two" in back[0][0] and back[0][3]["markup"]["inline_keyboard"][0][0]["callback_data"].startswith(f"fb|{toks[1]}|")
    assert st["ledger"][1]["cap"] == 20 and "cap" not in st["ledger"][0]


def test_a_reply_in_words_is_read_and_kept(monkeypatch):
    env(monkeypatch)
    st = state_with(("Story one about a casino", True), ("Old leak story about casino payments", True))
    toks = [radar.fb_open(st, s, T, "digest", i) for i, s in enumerate(st["stories"], 1)]
    for tok in toks:
        st["fb_open"][tok]["mids"] = [77]
    msg = {"update_id": 3, "message": {"message_id": 80, "chat": {"id": 42}, "text": "2 we covered this in April, why is it here",
                                       "reply_to_message": {"message_id": 77}}}
    chatter = {"update_id": 4, "message": {"message_id": 81, "chat": {"id": 42}, "text": "lunch at two?"}}
    radar.fb_read(CFG, st, Tg([msg, chatter]), T)
    assert st["ledger"][1].get("fg") and not st["ledger"][0].get("fg")
    notes = radar.fb_notes(st, T)
    assert "Old leak story" in notes and "already covered by his own outlet" in notes and "we covered this in April" in notes
    assert "lunch" not in json.dumps(st["feedback"])


def test_the_judge_reads_the_verdicts(monkeypatch):
    env(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(radar, "DEADLINE", [radar.time.time() + 600])
    st = state_with(("Supermarket group Casino sells its stores", True))
    tok = radar.fb_open(st, st["stories"][0], T, "lead")
    radar.fb_apply(st, tok, "off", T)
    seen = {}

    class Ai(Tg):
        def ai(self, body):
            seen["system"] = body["system"][0]["text"]
            return {"content": [{"type": "tool_use", "input": {"quick": [], "full": []}}], "stop_reason": "tool_use", "usage": {"input_tokens": 1, "output_tokens": 1}}
    batch = [{"key": "n9", "check": "news", "level": radar.LOW, "text": "Casino group to close 20 hypermarkets · Wire · https://example.test/h", "t": radar.iso(T)}]
    radar.judge2(CFG, Ai(), batch, st, "test", CFG.get("ai", {}))
    assert "THE READER'S OWN VERDICTS" in seen["system"] and "Supermarket group Casino" in seen["system"] and "not on his beat" in seen["system"]


def test_two_records_of_one_story_are_merged_once_the_ai_agrees(monkeypatch):
    env(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(radar, "DEADLINE", [radar.time.time() + 600])
    st = state_with(("Thai police arrest the owner of gambling site Jom Phalang in Bangkok", True),
                    ("Owner of Thai gambling site Jom Phalang arrested by police in Bangkok raid", True),
                    ("Dutch regulator fines a sportsbook 2M euros over bonus adverts", False))
    asked = []

    class Ai(Tg):
        def ai(self, body):
            rows = [x for x in body["messages"][0]["content"].split("\n") if x.startswith("p")]
            asked.append(rows)
            return {"content": [{"type": "tool_use", "input": {"items": [{"pair": r.split(" |")[0], "same_story": "Jom Phalang" in r.split("| B:")[1]} for r in rows]}}],
                    "stop_reason": "tool_use", "usage": {"input_tokens": 1, "output_tokens": 1}}
    http = Ai()
    assert radar.led_consolidate(CFG, http, st, T) == 1
    assert len(st["ledger"]) == 2 and len(st["ledger"][0]["told"]) == 2
    assert {s["sid"] for s in st["stories"]} == {r["id"] for r in st["ledger"]}
    assert radar.led_consolidate(CFG, http, st, T) == 0 and len(asked) == 1   # every pair is asked once


def test_our_own_article_keeps_its_record_and_remembers_when_the_radar_had_it():
    st = state_with(("Regulator revokes the licence of Casino Z", True))
    ev = st["ledger"][0]
    radar.led_fg(st, [("news", "regulator-revokes-casino-z-licence", "2026-12-23")], T)
    fg = st["ledger"][1]
    kept = radar.led_merge(st, ev, fg)
    assert kept is fg and kept["seen"] == ev["first"] and kept["slug"] and st["ledger"] == [fg]
    card = radar.fb_scorecard(CFG, st, T)
    assert "published 1 news" in card and "had an item on 1" in card


def test_buttons_go_out_under_the_last_part_and_the_message_id_comes_back(monkeypatch):
    env(monkeypatch)
    monkeypatch.setattr(radar.time, "sleep", lambda s: None)
    http, mids = Tg(), []
    assert radar.send_telegram(http, "para\n\n" * 1500, CFG, "updates", True, markup=radar.fb_keys("abc"), sink=mids)
    sends = [d for m, d in http.calls if m == "sendMessage"]
    assert len(sends) > 1 and "reply_markup" in sends[-1] and all("reply_markup" not in d for d in sends[:-1])
    assert len(mids) == len(sends)
    assert all(len(b["callback_data"].encode()) <= 64 for row in radar.fb_keys("a" * 10)["inline_keyboard"] for b in row)


def test_scorecard_counts_taps_and_what_was_sent(monkeypatch):
    env(monkeypatch)
    st = state_with(("Story one about a casino", True), ("Story two about a sportsbook", True), ("Story three", True))
    toks = [radar.fb_open(st, s, T, "lead") for s in st["stories"]]
    radar.fb_apply(st, toks[0], "ok", T)
    radar.fb_apply(st, toks[1], "ok", T)
    radar.fb_apply(st, toks[2], "old", T)
    card = radar.fb_scorecard(CFG, st, T + H)
    assert "3 leads" in card and "You rated 3" in card and "2 good (67%)" in card and "1 old news" in card


def test_a_measurement_and_a_report_on_one_brand_name_each_other():
    drain = {"check": "wallet", "key": "w:eth:0xabc", "text": "WALLET DRAIN: Roobet 3 (eth 0xa26148…b521) fell 72% in 24h, $450K -> $126K. https://etherscan.io/x",
             "first": radar.iso(T - H), "last": radar.iso(T - H), "ai_score": 55, "ai_keep": "update", "sig": []}
    routine = {"check": "chain", "key": "out:0x1", "text": "Rollbit 2 sent $300K USDT, 40% of what the wallet held (Ethereum). https://etherscan.io/y",
               "first": radar.iso(T - H), "last": radar.iso(T - H), "ai_score": 30, "ai_keep": "report", "sig": []}
    news = {"check": "news", "key": "n1", "text": "Roobet players report withdrawals stuck for two days · Wire · https://example.test/r", "line": "Roobet players report withdrawals stuck for two days",
            "first": radar.iso(T), "last": radar.iso(T), "ai_score": 72, "ai_keep": "update", "sig": [], "rubric": radar.RUBRIC}
    st = {"stories": [drain, routine, news]}
    radar.OWN["cfg"] = CFG
    assert radar.own_board(CFG, st, T) == 1                       # the routine payout is not a signal
    row = radar.judge_row(1, "r00001", news, [])
    assert "own checks: WALLET DRAIN: Roobet 3" in row and row.endswith("maybe: none")
    assert "own checks" not in radar.judge_row(1, "r00002", dict(news, text="Rollbit adds a new slot · Wire · https://example.test/s", line=""), [])
    assert "The radar's own check on this brand: WALLET DRAIN: Roobet 3" in radar.digest_item(CFG, news, [])
    assert "In the news on the same brand: Roobet players report withdrawals stuck" in radar.format_urgent(CFG, drain, T)
    radar.OWN.update(facts={}, news={})


class Page:
    def __init__(self, text="", data=None, status=200, content=b""):
        self.text, self._data, self.status_code, self.content = text, data, status, content

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("http")


class Site:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url, **kw):
        self.calls.append(url)
        v = next((v for k, v in self.pages.items() if k in url), None)
        return v() if callable(v) else v if v is not None else Page(status=404)


def test_a_country_starting_to_block_a_watched_brand_is_told_once():
    doms = [f"casino{i}.example-bet.com" for i in range(400)]
    lst = [{"id": "zz", "country": "Ruritania", "body": "the gaming board", "kind": "text", "min": 300, "url": "https://lists.test/block.txt"}]
    regs = {}
    http = Site({"lists.test": lambda: Page("\n".join(doms))})
    assert radar.blocklists(CFG, regs, http, T, lst) == []          # the first read only records
    doms += ["roobet77.com", "sportsbetting-tips.com"]
    got = radar.blocklists(CFG, regs, http, T + H, lst)
    assert len(got) == 1 and "RURITANIA BLOCKS A ROOBET DOMAIN: roobet77.com" in got[0].text and got[0].key == "reg:zz:roobet"
    assert radar.blocklists(CFG, regs, http, T + 2 * H, lst) == []
    http.pages["lists.test"] = lambda: Page("<html>moved</html>")
    assert radar.blocklists(CFG, regs, http, T + 3 * H, lst) == [] and regs["block_zz"]["n"] == 402   # a page that is not the list changes nothing


def test_a_disputed_market_with_real_money_is_told_once():
    row = lambda i, vol, st="disputed": {"id": str(i), "question": f"Will thing {i} happen?", "slug": f"thing-{i}", "volumeNum": vol,
                                          "umaResolutionStatus": st, "umaResolutionStatuses": '["proposed", "disputed"]'}
    rows = [row(1, 5e6)]
    http, st = Site({"gamma-api": lambda: Page(data=list(rows))}), {}
    assert radar.check_markets(CFG, st, http, T) == []              # what is already disputed on the first read is not news
    rows += [row(2, 2.5e6), row(3, 900)]
    got = radar.check_markets(CFG, st, http, T + H)
    assert [a.key for a in got] == ["pm:dispute:2"] and "$2.5M traded" in got[0].text and got[0].check == "pages"
    assert radar.check_markets(CFG, st, http, T + 2 * H) == []
    assert radar.check_markets(CFG, st, http, T + 2 * H + dt.timedelta(minutes=5)) == [] and len(http.calls) == 3   # not asked more often than set


def test_three_new_complaints_about_one_watched_brand_make_one_alert():
    link = lambda slug, title: f'<a href="/casino-complaints/{slug}-{"x" * 25}">{title}</a>'
    old = [link("a1", "Some Casino - Bonus not credited"), link("a2", "Roobet Casino - Old delayed withdrawal Resolved")]
    page = [old[:]]
    http, st = Site({"askgamblers": lambda: Page("<html>" + "".join(page[0]) + "</html>")}), {}
    assert radar.check_complaints(CFG, st, http, T) == []
    page[0] = old + [link("b1", "Roobet Casino - Withdrawal pending for 9 days $4,000"), link("b2", "Roobet Casino - Account closed after a win"),
                     link("b3", "Unknownbrandxyz Casino - Withdrawal refused"), link("b4", "Roobet Casino - Great new slots")]
    assert radar.check_complaints(CFG, st, http, T + H) == []       # two about money: not yet a cluster
    page[0] += [link("b5", "Roobet Casino - Payout refused, KYC loop")]
    got = radar.check_complaints(CFG, st, http, T + 2 * H)
    assert len(got) == 1 and "3 new player complaints about Roobet" in got[0].text and "Payout refused" in got[0].text and got[0].check == "forum"
    page[0] += [link("b6", "Roobet Casino - Withdrawal delayed again")]
    assert radar.check_complaints(CFG, st, http, T + 3 * H) == []   # one cluster alert a week per brand


def test_appeals_courts_are_read_from_their_own_feed():
    feed = ("<rss><channel><item><title>26-1234 KalshiEX LLC v. State Gaming Board</title><link>https://ecf.ca4.uscourts.gov/x</link>"
            "<description>[Opinion filed] (doc)</description><pubDate>Wed, 23 Dec 2026 10:00:00 EST</pubDate></item></channel></rss>")
    http = Site({"ecf.ca4.uscourts.gov/cmecf/servlet/TransportRoom": lambda: Page(feed)})
    ccfg = {"pacer_names": ["KalshiEX"], "pacer_courts": ["ca4"], "pacer_per_run": 1}
    st = {"queries": ["pacer:ca4"]}
    got = radar.pacer_feeds(ccfg, st, radar.Seen([]), http, T, {})
    assert len(got) == 1 and "(CA4)" in got[0].text and "Opinion filed" in got[0].text
    http2 = Site({})
    radar.pacer_feeds(dict(ccfg, pacer_courts=["cand"]), {"queries": []}, radar.Seen([]), http2, T, {})
    assert http2.calls == ["https://ecf.cand.uscourts.gov/cgi-bin/rss_outside.pl"]   # a district court keeps its own address
