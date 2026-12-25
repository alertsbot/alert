"""Bugs found in the review of 24 Dec 2026, one failing test each. Every name and headline here is invented.

    RADAR_DIR=/home/claude/alert              python3 -m pytest tests -q   # today's code: these fail
    RADAR_DIR=/home/claude/tools/radar_review/work python3 -m pytest tests -q   # with the patches: they pass

Nothing here touches the internet.
"""
import datetime as dt
import json
import os
import sys

RADAR_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RADAR_DIR)
os.environ.pop("ANTHROPIC_API_KEY", None)
import yaml  # noqa: E402

import radar  # noqa: E402

radar.KNOWN_FILE = ""
T = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone.utc)
CFG = yaml.safe_load(open(os.path.join(RADAR_DIR, "config.yaml"), encoding="utf-8"))
A = radar.Alert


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


def news(key, head, src="Wire", **kw):
    return dict({"check": "news", "key": key, "level": radar.LOW, "urgent": False, "minor": False,
                 "text": f"{head} - {src} · {src} https://{src.lower()}.example/{key[2:]}"}, **kw)


def verdict(**kw):
    return dict({"relevance": 3, "gambling_link": "casino", "who": "orbit", "who_kind": "crypto_casino", "act": "other", "obj": "", "when": "",
                 "amount": "", "kind": "news_report", "unsure": False, "tier": 70, "nudge": 0, "link": "new_event"}, **kw)


def stored(key, head, first, **kw):
    it = news(key, head)
    s = {"check": "news", "sig": sorted(radar.story_sig(it)[1]), "text": it["text"], "key": key, "urgent": False, "minor": False,
         "level": radar.LOW, "first": radar.iso(first), "last": radar.iso(first), "sources": 1, "ai_keep": "update", "rubric": radar.RUBRIC,
         "pub_checked": radar.iso(first)}
    s.update(kw)
    return s


# ---------------------------------------------------------------- 1. the supermarket called Casino
def test_the_french_supermarket_group_is_never_gambling_news():
    """Complaint 7, again on 24 Dec at 16:32 UTC: the judge answered relevance 3 with the proof "X (formerly Casino)"
    and the link test let it through because the word casino is in the item. It scored 70, the lead threshold."""
    for head, link in (("Billionaire Novak set to take near-total control of Plesio (formerly Casino), to leave the stock exchange in 2027", "Plesio (formerly Casino)"),
                       ("Casino Guichard sells 120 supermarkets to pay down its debt", "Casino Guichard"),
                       ("Groupe Casino shareholders approve the Monoprix restructuring plan", "Groupe Casino")):
        it = news("n:fr1", head, "Lefigaro")
        v = verdict(gambling_link=link, who="novak", who_kind="other_person", act="ownership_or_acquisition", tier=70)
        score, rel = radar.judge_score(CFG, v, it, T)
        assert rel == 0 and score <= 15, (head, score, rel)
    # a story stored at 70 before the rule existed is not shown either
    old = stored("n:fr0", "Billionaire Novak set to take near-total control of Plesio (formerly Casino), to leave the stock exchange in 2027", T, ai_score=70)
    assert not radar.visible(old)
    # a real casino group keeps its score
    it = news("n:fr2", "Casino group Partouche fined EUR 2M by the French gambling regulator ANJ", "Lefigaro")
    assert radar.judge_score(CFG, verdict(gambling_link="Casino group Partouche", tier=70), it, T)[0] >= 70


# ---------------------------------------------------------------- 2. a record without an act makes every act new
def test_a_step_on_a_record_without_an_act_still_needs_a_new_fact():
    """Six of the eight new steps accepted on 24 Dec were another report: records made from older stories and
    from our own articles carry no act, so the act of ANY follow-up counted as "a new kind of act"."""
    state = {}
    rec = radar.led_new(state, T, "Harbor police arrest 6 over laundering 230 billion in gambling funds",
                        "Harbor police arrest 6 people for laundering 230 billion in gambling funds")   # as led_boot makes it: no act
    assert not radar.step_ok(rec, {"new_fact": "Police arrest a ring laundering 230 billion via mule bank accounts", "act": "arrest_or_raid", "kind": "news_report"})
    ours = radar.led_new(state, T, "Orbit secures licenses in Westland and Eastland", fg=True)
    assert not radar.step_ok(ours, {"new_fact": "Russian-language outlet repeats the Westland and Eastland licences", "act": "licence_granted", "kind": "news_report"})
    assert not radar.step_ok(rec, {"new_fact": "A second outlet confirms the arrests and adds detail", "act": "charge_or_indictment", "kind": "news_report"})
    # a real next step still counts: the word that names it is not in the record
    assert radar.step_ok(rec, {"new_fact": "Prosecutors charge the six with money laundering", "act": "charge_or_indictment", "kind": "news_report"})
    assert radar.step_ok(ours, {"new_fact": "Westland regulator revokes the Orbit licence", "act": "licence_revoked_or_suspended", "kind": "news_report"})


# ---------------------------------------------------------------- 3. bonuses added after the caps
def test_a_bonus_never_lifts_a_capped_score_over_its_cap():
    """"Unsure" is capped at 69 so that it can never be a lead (70). The +2 for a tier 1 name and the +2 for an
    official source were added after the caps: 69 became 73."""
    it = news("n:b1", "Orbit casino withdrawals frozen, regulator notice says")
    v = verdict(gambling_link="Orbit casino", who="stake", kind="official_source", unsure=True, tier=85)
    assert radar.judge_score(CFG, v, it, T)[0] <= 69
    # land-based and local stories stop at 75, as the README says
    v = verdict(relevance=2, gambling_link="casino", who="stake", kind="official_source", tier=85)
    assert radar.judge_score(CFG, v, it, T)[0] <= 75
    # a forum claim stops at 65
    v = verdict(gambling_link="casino", who="stake", kind="forum_or_social_claim", tier=85)
    assert radar.judge_score(CFG, v, it, T)[0] <= 65


# ---------------------------------------------------------------- 4. the proof of gambling
def test_licence_gaming_and_figurative_bets_are_not_proof_of_gambling():
    """Complaint 2 by another door: the link test borrowed a word list written for something else, in which
    "licence", "gaming", "streamer", "kick" and any word starting with "bet" count as gambling words."""
    it = news("n:k1", "Regulator revokes licence of crypto exchange Kestrel after $14M hack")
    assert not radar.link_ok(CFG, it, "licence")
    assert not radar.link_ok(CFG, it, "revokes licence of crypto exchange")
    it = news("n:k2", "Token project Lumen bets on gaming streamers after exchange listing")
    for words in ("bets on", "gaming", "gaming streamers", "better"):
        assert not radar.link_ok(CFG, it, words), words
    it = news("n:k3", "Crypto casino Orbit loses its gaming licence in Westland")
    assert radar.link_ok(CFG, it, "Crypto casino Orbit") and radar.link_ok(CFG, it, "gaming licence")
    it = news("n:k4", "Police break up illegal betting ring, 60 held")
    assert radar.link_ok(CFG, it, "illegal betting")


# ---------------------------------------------------------------- 5. a judged step swallowed by the headline merge
def test_a_real_new_step_with_a_similar_headline_is_not_merged_away():
    """add_to_stories() merges on shared headline words before it looks at the judge's answer. A ruling in a known
    suit shares most of its headline with the suit; it was counted as one more source and never told."""
    state = {"stories": [stored("n:a1", "State of Nevaria sues Foresight over sports event contracts", T, ai_score=73, sid="s00001", link="new_event")],
             "ledger": []}
    rec = radar.led_new(state, T, "State of Nevaria sues Foresight over sports event contracts", v={"who": "foresight", "act": "lawsuit_filed", "obj": "nevaria"}, score=73)
    state["stories"][0]["sid"] = rec["id"]
    step = news("n:a2", "Judge blocks State of Nevaria in Foresight suit over sports event contracts", ai_keep="urgent", ai_score=85, rubric=radar.RUBRIC,
                link="new_step", sid=rec["id"], step="A judge blocked the state while the suit proceeds",
                v=verdict(who="foresight", act="court_ruling", tier=85, link="new_step"), facts={"novelty": "follow_up", "story": rec["id"]})
    new = radar.add_to_stories(state, [step], T + dt.timedelta(hours=5))
    assert [s["key"] for s in new] == ["n:a2"], "the ruling must become its own story, to be told as a new step"
    assert radar.led_get(state, rec["id"])["steps"][-1][1] == "court_ruling"
    # and a second raid with other numbers in another city is a new event, not a source of the first
    state = {"stories": [stored("n:p1", "Police arrest 12 in illegal gambling raid in Port Alba", T, ai_score=55, sid="s0000a", link="new_event")], "ledger": []}
    raid = news("n:p2", "Police arrest 40 in illegal gambling raid in Port Bruna", ai_keep="update", ai_score=55, rubric=radar.RUBRIC, link="new_event",
                v=verdict(who="police", who_kind="police_or_court", act="arrest_or_raid", obj="port bruna", tier=55), facts={"novelty": "new", "story": ""})
    assert len(radar.add_to_stories(state, [raid], T + dt.timedelta(hours=5))) == 1
    # a plain copy (same words, no new number, no step word) is still one more source
    copy = news("n:p3", "Police arrest 12 in illegal gambling raid in Port Alba", "Other", ai_keep="update", ai_score=55, rubric=radar.RUBRIC, link="new_event",
                v=verdict(who="police", act="arrest_or_raid", obj="port alba", tier=55), facts={"novelty": "new", "story": ""})
    assert radar.add_to_stories(state, [copy], T + dt.timedelta(hours=6)) == []


# ---------------------------------------------------------------- 6. two outlets, one new event, one cycle
def test_two_reports_of_one_new_event_in_one_cycle_share_a_record():
    """The judge sees a batch without the records the batch itself is about to create, so two outlets on one new
    event both come back as new_event: two ledger ids, and the story could be pushed and listed twice."""
    state = {"stories": [], "ledger": []}
    v1 = verdict(who="kestrel casino", act="hack_or_theft", obj="hot wallet", amount="$14M", tier=85)
    a = news("n:d1", "Kestrel casino loses $14M in hot wallet hack", ai_keep="urgent", ai_score=85, rubric=radar.RUBRIC, link="new_event", v=v1,
             line="Crypto casino Kestrel loses $14M in a hot wallet hack", facts={"novelty": "new", "story": ""})
    b = news("n:d2", "Hackers drain online gambling site Kestrel; players locked out", "Other", ai_keep="urgent", ai_score=85, rubric=radar.RUBRIC, link="new_event",
             v=dict(v1, act="drain_or_insolvency", obj="hot wallet funds"), line="Hackers drain crypto casino Kestrel and players are locked out",
             facts={"novelty": "new", "story": ""})
    new = radar.add_to_stories(state, [a, b], T)
    assert len({s["sid"] for s in state["stories"]}) == 1, "one event, one ledger record"
    assert len([r for r in state["ledger"] if r["who"] == "kestrel casino"]) == 1
    radar.led_told(state, new[0]["sid"], T, "lead", 85)
    assert all(not radar.may_push(state, s, T) for s in state["stories"])


# ---------------------------------------------------------------- 7. one story, three lines under Developing
def digest(state, t, monkeypatch):
    monkeypatch.setattr(radar, "ai_editor", lambda *a, **k: {})
    monkeypatch.setattr(radar, "ai_digest_summary", lambda *a, **k: "", raising=False)
    monkeypatch.setattr(radar, "fg_index", lambda cfg, http, state, t: [])
    return radar.format_digest(CFG, state, None, t)


def test_one_story_is_one_line_under_developing(monkeypatch):
    """Complaint 3: the list of new stories is folded by ledger id, the list of new steps is not."""
    state = {"once_v": 1, "stories": [], "ledger": []}
    rec = radar.led_new(state, T - dt.timedelta(days=1), "Port Alba police arrest the owner of betting site Lucky9",
                        v={"who": "lucky9", "act": "arrest_or_raid", "obj": "port alba"}, score=70)
    radar.led_told(state, rec["id"], T - dt.timedelta(days=1), "digest", 70)
    for i, (head, fact) in enumerate((("Court issues warrants for 7 more suspects in Lucky9 case", "Warrants for 7 more suspects"),
                                      ("Prosecutors freeze 490 million in Lucky9 accounts", "490 million frozen"),
                                      ("Lucky9 owner charged with money laundering", "The owner is charged"))):
        state["stories"].append(stored(f"n:s{i}", head, T - dt.timedelta(minutes=30 * (i + 1)), ai_score=70 - i, sid=rec["id"], link="new_step", step=fact,
                                       line=head, facts={"novelty": "follow_up", "story": rec["id"]}))
    text = digest(state, T, monkeypatch)
    dev = text.split("DEVELOPING")[1]
    assert dev.count("new step") == 1, "three steps of one story are one line (the strongest), the others its sources"
    assert all(s.get("shown") for s in state["stories"]), "and none of them comes back in the next digest"


# ---------------------------------------------------------------- 8. marks written before the digest exists
def test_a_digest_that_fails_half_way_loses_no_story(monkeypatch):
    """format_digest() marked the stories as shown and told, and only then built the text. When building failed
    (stage() catches it, the slot stays open) the next try found nothing new: the stories were never sent."""
    state = {"once_v": 1, "ledger": [], "stories": [stored("n:q1", "Regulator fines sportsbook Harbor Bet 2 million over unpaid winnings", T - dt.timedelta(hours=1),
                                                           ai_score=72, line="Regulator fines sportsbook Harbor Bet 2 million over unpaid winnings")]}
    real = radar.digest_item
    monkeypatch.setattr(radar, "digest_item", lambda *a, **k: 1 / 0)
    try:
        digest(state, T, monkeypatch)
    except ZeroDivisionError:
        pass
    monkeypatch.setattr(radar, "digest_item", real)
    assert "Harbor Bet" in digest(state, T + dt.timedelta(minutes=5), monkeypatch)


# ---------------------------------------------------------------- 9. waiting is not failing
def cycle(state, alerts, t, monkeypatch, review):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("RADAR_FORCE_DIGEST", "0")
    monkeypatch.setattr(radar, "DEADLINE", [radar.time.time() + 600])
    monkeypatch.setattr(radar, "ai_review", review)
    monkeypatch.setattr(radar, "fg_index", lambda cfg, http, state, t: [])
    radar.deliver(CFG, state, FakeHttp({}), alerts, t, True)


def test_an_item_that_only_waited_for_its_turn_is_not_given_up(monkeypatch, capsys):
    """An item over the per-run limit, or cut off by the clock, is "deferred" (ai_pending 0). deliver() counted every
    wait as a failed try: after three busy cycles the item went out unjudged, by keyword rule, and could ring."""
    def busy(cfg, http, items, state=None):
        for it in items:
            it["ai_pending"] = it.get("ai_pending", 0)   # exactly what ai_review does with items past max_items
        return True
    state = {"digest_slot": radar.digest_due(CFG, {}, T)}
    for i in range(5):
        cycle(state, [A(radar.HIGH, "news", "n:w1", "Roobet hacked, police raid office and arrest two - Wire · Wire https://w.example/r")] if i == 0 else [],
              T + dt.timedelta(minutes=5 * i), monkeypatch, busy)
    out = capsys.readouterr().out
    assert "BREAKING" not in out
    assert len(state["ai_queue"]) == 1 and not [s for s in state.get("stories", []) if s.get("ai_failed")]


def test_news_the_ai_never_judged_does_not_ring(monkeypatch, capsys):
    """After three real failures, and for the whole rest of a month once the budget is spent, items were marked
    ai_failed and handed to the keyword rules, which ring for a brand next to "hacked" or "arrested": the very
    alarms the judge was built to stop. Unjudged news may be listed; it must not ring."""
    s = stored("n:u1", "Roobet hacked, police raid office and arrest two", T, ai_keep=None, urgent=True, ai_failed=True, level=radar.HIGH)
    s.pop("ai_keep")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    assert not radar.instant_worthy(CFG, s)


# ---------------------------------------------------------------- 10. over budget, silently
def test_over_budget_the_digest_says_that_most_news_is_not_being_read(monkeypatch):
    """Between 1.0 and 1.3 times the monthly budget only "big names" are judged. Everything else was neither judged
    nor queued nor reported: it sat in the state unseen and the digest gave no warning."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    month = radar.now().strftime("%Y-%m")
    state = {"ai_spend": {month: float(CFG["ai"]["monthly_budget_usd"]) + 0.5}, "stories": [], "ledger": [], "once_v": 1}
    items = [news("n:g1", "Regulator fines sportsbook Harbor Bet 2 million over unpaid winnings")]
    monkeypatch.setattr(radar, "judge2", lambda *a, **k: True)
    radar.ai_review(CFG, FakeHttp({}), items, state)
    text = digest(state, T, monkeypatch)
    assert "budget" in text.lower(), "the reader must be told that the AI is reading big names only"


# ---------------------------------------------------------------- 11. an empty digest still buzzes
def test_a_digest_with_nothing_new_is_sent_without_sound(monkeypatch):
    sent = []
    monkeypatch.setattr(radar, "send_telegram", lambda http, text, cfg=None, topic=None, silent=False, **kw: sent.append((text, silent)))
    monkeypatch.setattr(radar, "send_slack", lambda *a, **k: None)
    monkeypatch.setattr(radar, "fg_index", lambda cfg, http, state, t: [])
    monkeypatch.setenv("RADAR_FORCE_DIGEST", "1")
    radar.deliver(CFG, {"once_v": 1}, FakeHttp({}), [], T, False)
    quiet = [silent for text, silent in sent if "Nothing new" in text]
    assert quiet and all(quiet), "a digest that says 'nothing new' must not make the phone sound"


# ---------------------------------------------------------------- 12. court feeds: the second order in a case
def pacer_feed(*entries):
    return "<rss><channel>" + "".join(
        f"<item><title><![CDATA[{title}]]></title><pubDate>{day}</pubDate><link>https://ecf.nysd.uscourts.gov/cgi-bin/DktRpt.pl?{n}</link>"
        f"<description><![CDATA[[{doc}] (<a href=\"https://ecf.nysd.uscourts.gov/doc1/{n}\">{n}</a>)]]></description></item>"
        for n, (title, doc, day) in enumerate(entries, 1)) + "</channel></rss>"


def test_a_later_order_in_the_same_case_is_raised_too():
    """The key of a court filing was court + case + the document's name. The second "Order on Motion to Dismiss" or
    "Opinion and Order" in a case has the same name as the first: it was never raised."""
    ccfg = {"pacer_courts": ["nysd"], "pacer_names": ["Foresight"], "pacer_per_run": 1}
    st, cur, seen = {}, {}, radar.Seen([])
    case = "1:26-cv-00001 Foresight LLC v. Hendrick"
    run = lambda *e: radar.pacer_feeds(ccfg, st, seen, FakeHttp({"ecf.nysd": Resp(pacer_feed(*e))}), T, cur)
    assert run((case, "Complaint", "Mon, 21 Dec 2026 11:00:00 GMT")) == []
    first = (case, "Opinion and Order", "Tue, 22 Dec 2026 11:00:00 GMT")
    assert len(run(first)) == 1
    assert run(first) == []                                                       # the same entry again: nothing
    assert len(run(first, (case, "Opinion and Order", "Wed, 23 Dec 2026 15:00:00 GMT"))) == 1, "a new order on a later day is news"


# ---------------------------------------------------------------- 13. a lawyer's comment is not a lead
def test_a_reaction_is_never_a_lead():
    """Complaint 4. A comment by a lawyer, a politician or an industry body is act statement_or_reaction. Nothing
    capped it: the judge's tier went straight through (70 = a lead)."""
    it = news("n:l1", "Lawyer for the Lucky9 owner says he only just learned of the gambling website link")
    v = verdict(gambling_link="gambling website", who="lucky9", act="statement_or_reaction", tier=70, nudge=5)
    assert radar.judge_score(CFG, v, it, T)[0] <= 55


# ---------------------------------------------------------------- 14. regulators are on the beat
def test_a_regulator_order_about_player_funds_reaches_the_judge():
    """Three items about one gambling regulator in 24 hours (a fine, a refund rule, an order on frozen player funds)
    never reached the AI: the keyword filter knows casino words and four regulators, and these headlines had neither."""
    for head in ("PAGCOR orders operators to report frozen player funds daily following payout delay complaints",
                 "Spelinspektionen fines operator 5 million kronor", "ACMA blocks 12 more offshore sites"):
        it = {"check": "news", "key": "n:reg", "level": radar.LOW, "text": f"{head} - Wire · Wire https://wire.example/x"}
        assert radar.classify(CFG, it) == "major", head


# ---------------------------------------------------------------- 15. a cache nobody reads
def test_the_bigger_model_is_not_asked_to_write_a_cache(monkeypatch):
    """The BREAKING gate sends the whole judging prompt to the bigger model with a one-hour cache mark. Gate calls
    are hours apart, so the entry is written at twice the input price and never read (and booked at 1.25 times)."""
    bodies = []

    def api(url, body):
        bodies.append(body)
        return Resp(data={"content": [{"type": "tool_use", "input": {"summary": "x", "fold": []}}], "stop_reason": "tool_use",
                          "usage": {"input_tokens": 10, "output_tokens": 10}})
    monkeypatch.setattr(radar, "DEADLINE", [radar.time.time() + 600])
    radar.ai_call_tool(FakeHttp({"api.anthropic.com": api}), "k", CFG["ai"], "system text", "user text", radar.EDITOR_TOOL, lists=("fold",),
                       model=radar.big_model(CFG))
    assert "cache_control" not in bodies[0]["system"][0]
    radar.ai_call_tool(FakeHttp({"api.anthropic.com": api}), "k", CFG["ai"], "system text", "user text", radar.EDITOR_TOOL, lists=("fold",))
    assert "cache_control" in bodies[1]["system"][0]          # the small model's judging prompt is read every cycle: cached
    radar.ai_book_spend(CFG, {})


# ---------------------------------------------------------------- 16. "another report" could not be said in a full answer
def test_a_full_answer_may_say_same_report():
    """In a full answer the judge could only choose new_event or new_step. Asked "in full" about an item that is one
    more report of a known story, the nearest allowed answer was new_step: the lazy answer became a false step."""
    state = {"ledger": [], "stories": []}
    rec = radar.led_new(state, T, "Crypto casino Orbit hacked for $3M, withdrawals paused", "Orbit casino hacked for $3M, withdrawals paused",
                        v={"who": "orbit", "act": "hack_or_theft", "obj": "hot wallet"}, score=85)
    finder, recs = radar.led_finder(state), {rec["id"]: rec}
    it = news("n:f1", "Orbit casino hack: firm says $3M was taken from its hot wallet and withdrawals stay paused", full=True)
    d = verdict(ref="r00001", gambling_link="Orbit casino", who="orbit casino ltd", act="statement_or_reaction", obj="statement", tier=70, link="same_report",
                story=rec["id"], new_fact="", line="Crypto casino Orbit says $3M was taken from its hot wallet and withdrawals stay paused", why="x")
    assert radar.judge_apply(CFG, state, it, d, "full", {rec["id"]}, recs, finder, T + dt.timedelta(hours=2))
    assert it["link"] == "same_report" and it["sid"] == rec["id"] and it["ai_score"] <= 25 and it["ai_keep"] == "report"
    assert "same_report" in radar.JUDGE_TOOL["input_schema"]["properties"]["full"]["items"]["properties"]["link"]["enum"]


# ---------------------------------------------------------------- 17. the waiting list that forgets
def test_a_full_waiting_list_loses_nothing_for_good(monkeypatch):
    """With the AI out of credit, news waits. The list was cut to its newest 1,500 and the rest was dropped while
    still marked as seen: never judged, never found again."""
    def down(cfg, http, items, state=None):
        for it in items:
            if not it.get("minor"):
                it["ai_pending"] = it.get("ai_pending", 0) + 1
        state["ai_error"] = radar.NO_CREDIT
        return None
    state = {"digest_slot": radar.digest_due(CFG, {}, T)}
    alerts = [A(radar.LOW, "news", f"n:q{i}", f"Sportsbook Harbor Bet fined {i} million by the gambling regulator - Wire · Wire https://w.example/{i}") for i in range(1600)]
    cycle(state, alerts, T, monkeypatch, down)
    queued, seen = {it["key"] for it in state["ai_queue"]}, set(state["sent"])
    stored_ = {s["key"] for s in state.get("stories", [])}
    lost = [a.key for a in alerts if a.key in seen and a.key not in queued and a.key not in stored_]
    assert not lost, f"{len(lost)} items are marked as seen but wait nowhere"


# ---------------------------------------------------------------- 18. told, but never sent
def test_a_lead_telegram_refused_is_sent_on_the_next_cycle(monkeypatch):
    """deliver() marks a story as told and then sends. send_telegram() gave no answer about failure, so a message
    Telegram refused three times was gone, and the ledger said the reader had been told."""
    monkeypatch.setenv("TELEGRAM_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    monkeypatch.setattr(radar.time, "sleep", lambda s: None)
    monkeypatch.setattr(radar, "send_slack", lambda *a, **k: None)

    def review(cfg, http, items, state=None):
        for it in items:
            it.update(ai_keep="update", ai_score=78, rubric=radar.RUBRIC, line="Regulator fines sportsbook Harbor Bet 2 million", link="new_event",
                      v=verdict(who="harbor bet", act="regulator_fine", obj="westland", tier=70), facts={"novelty": "new", "story": ""},
                      pub_checked=radar.iso(T))
        return True
    took = []
    tg = lambda status: FakeHttp({"api.telegram.org": lambda url, body: (took.append(status), Resp("{}", status))[1]})
    state = {"digest_slot": radar.digest_due(CFG, {}, T)}
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("RADAR_FORCE_DIGEST", "0")
    monkeypatch.setattr(radar, "DEADLINE", [radar.time.time() + 600])
    monkeypatch.setattr(radar, "ai_review", review)
    monkeypatch.setattr(radar, "fg_index", lambda cfg, http, state, t: [])
    monkeypatch.setattr(radar, "check_dates", lambda *a, **k: None)
    radar.deliver(CFG, state, tg(502), [A(radar.LOW, "news", "n:t1", "Regulator fines sportsbook Harbor Bet 2 million - Wire · Wire https://w.example/hb")], T, False)
    assert took and 200 not in took and state["lead_log"], "the lead was built and Telegram refused it"
    took.clear()
    radar.deliver(CFG, state, tg(200), [], T + dt.timedelta(minutes=5), False)
    assert 200 in took, "the refused lead goes out on the next cycle"


# ---------------------------------------------------------------- 19. a seizure the judge waved through
def test_a_quick_noise_verdict_does_not_silence_a_seizure_banner():
    """A site check is a measured fact. When the judge put a seizure banner in its quick list as "noise" the score
    became 20, and measured facts under 50 never ring: one lazy answer hid a seized casino."""
    it = {"check": "sites", "key": "site:orbit.example:seized", "level": radar.HIGH, "urgent": True, "minor": False,
          "text": "orbit.example is seized: page says: \"This domain has been seized by the Federal Bureau of Investigation\" [Curaçao OGL/2024/1, Orbit N.V.]"}
    state = {"ledger": [], "stories": []}
    assert radar.judge_apply(CFG, state, it, {"ref": "r1", "verdict": "noise", "story": ""}, "quick", set(), {}, radar.led_finder(state), T)
    assert radar.instant_worthy(CFG, dict(it, first=radar.iso(T)))


# ---------------------------------------------------------------- the summary's story is in the list under it
TIED = ["Port Alba police arrest 12 over an illegal lottery ring", "Norland parliament passes a tax on slot halls",
        "Court in Vesta fines bookmaker Quillbet for unpaid duty", "Harbor City casino resort sold to a hotel group",
        "Regulator of Tarn suspends the licence of Mapleplay", "Senate of Oridia delays the sports betting bill",
        "Customs in Belmar seize 300 gaming machines", "Tax office of Corvia audits poker club chain Aceroom",
        "Minister in Dalen proposes a ban on betting adverts", "Bank of Estrel blocks card payments to offshore casinos",
        "Prosecutors in Farrow charge a bingo hall owner with fraud", "Lawmakers in Galt vote on a casino zone near the border",
        "Zephyr Island police dismantle 29 gambling sites Brand12", "Union in Hale strikes at three racetracks"]


def _tied(n):
    state = {"once_v": 1, "stories": [], "ledger": []}
    for i, head in enumerate(TIED[:n]):
        state["stories"].append(stored(f"n:t{i}", head, T - dt.timedelta(minutes=10 * (n - i)), ai_score=55, line=head,
                                       facts={"novelty": "new", "story": ""}))
    return state, TIED[:n]


def test_story_named_in_the_summary_is_listed(monkeypatch):
    """25 Dec, 20:02: the summary led with a police case that was not among the eight lines under it. Twenty-two
    stories shared one score, the list held the eight found first, and the editor wrote about one of the others."""
    state, heads = _tied(14)
    seen = {}

    def editor(cfg, http, new, steps):
        seen["rows"] = [s["text"] for s in new]
        i = next(k for k, s in enumerate(new) if "Brand12" in s["text"])
        return {"summary": "Regulator 12 fined Brand12.", "fold": [], "named": [("n", i)]}
    monkeypatch.setattr(radar, "ai_editor", editor)
    monkeypatch.setattr(radar, "ai_digest_summary", lambda *a, **k: "", raising=False)
    monkeypatch.setattr(radar, "fg_index", lambda cfg, http, state, t: [])
    text = radar.format_digest(CFG, state, None, T)
    new = text.split("NEW SINCE THE LAST DIGEST")[1]
    assert "Brand12" in new, "what the summary names is listed"
    assert new.index("Brand12") < new.index("Port Alba"), "and among equal scores it comes first"
    assert new.count("/100") == 8, "the list is no longer for it"


def test_summary_that_names_nothing_is_written_from_the_list(monkeypatch):
    """An editor's answer without the named ids cannot be checked against the list: with more stories than lines,
    the summary is written again from the listed stories alone."""
    state, heads = _tied(14)
    got = {}

    def second(cfg, http, top, week):
        got["n"] = len(top)
        return "From the list."
    monkeypatch.setattr(radar, "ai_editor", lambda *a, **k: {"summary": "About some unlisted story.", "fold": [], "named": []})
    monkeypatch.setattr(radar, "ai_digest_summary", second, raising=False)
    monkeypatch.setattr(radar, "fg_index", lambda cfg, http, state, t: [])
    text = radar.format_digest(CFG, state, None, T)
    assert "From the list." in text and "unlisted" not in text
    assert got["n"] == 8
