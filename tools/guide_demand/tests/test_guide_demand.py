"""Offline tests for guide_demand. Run: python -m pytest -q tests/

The small WEEK1 data set below is hand-made in the shapes recorded live (see fixtures/README.md).
fixtures/live_suggestions.json holds the real answers fetched on 2026-12-24 and is used by the last tests.
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import os
import re
import sys

import pytest
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)

import guide_demand as gd          # noqa: E402
from fakehttp import FakeHTTP, load  # noqa: E402

T0 = dt.datetime(2026, 12, 24, 9, 0, tzinfo=dt.timezone.utc)
WEEK = dt.timedelta(days=7)

WEEK1 = {
    "google": {
        "is stake legal in": [
            "is stake legal in california", "is stake legal in texas", "is stake legal in the us",
            "is stake legal in florida", "is stake legal in ny", "is stake legal in illinois",
            "is stake legal in arizona", "is stake legal in michigan", "is stake legal in nc",
            "is stake legal in pa"],
        "stake vpn": ["stake vpn reddit", "stake vpn ban", "stake vpn location", "stake vpn usa",
                      "can you use a vpn on stake", "best vpn for stake", "stake vpn detected"],
        "roobet vpn": ["roobet vpn ban", "roobet vpn usa", "can you use vpn on roobet", "roobet vpn reddit"],
        "crypto casino kyc": ["crypto casino no kyc", "crypto casino without kyc", "crypto casino kyc rules",
                              "crypto casino no kyc reddit"],
        "kalshi vs polymarket": ["kalshi vs polymarket fees", "kalshi vs polymarket reddit",
                                 "kalshi vs polymarket volume", "kalshi vs polymarket odds",
                                 "kalshi vs polymarket vs predictit"],
        "polymarket taxes": ["polymarket taxes reddit", "polymarket taxes us", "does polymarket report to irs",
                             "polymarket tax form", "how are polymarket winnings taxed"],
        "stake": ["stake login", "stake casino", "stake.us", "stake promo code", "stake f1"],
        "is rainbet legit": ["is rainbet legit reddit", "is rainbet legit and safe", "is rainbet a scam"],
    },
    "youtube": {
        "is stake legal in": ["is stake legal in dubai", "is stake legal in india"],
        "stake vpn": ["stake vpn tutorial", "how to use stake with vpn", "stake vpn ban"],
        "kalshi vs polymarket": ["kalshi vs polymarket explained", "kalshi vs polymarket fees"],
    },
    "yahoo": {
        "crypto casino kyc": ["crypto casino no kyc", "crypto casino without kyc"],
        "is stake legal in": ["is stake legal in texas", "is stake legal in usa", "is stake legal in canada"],
        "polymarket taxes": ["polymarket taxes us", "polymarket taxes reddit"],
    },
}

VPN_GUIDE = "https://www.fairgambling.com/guides/can-you-use-a-vpn-at-a-crypto-casino-risks-terms-and-confiscations"
KYC_GUIDE = "https://www.fairgambling.com/guides/no-kyc-crypto-casinos-pros-cons"
GUIDE_PAGES = {
    # synthetic page bodies, long enough to count as read. The VPN page names Stake but never Roobet.
    VPN_GUIDE: "<html><head><title>VPN guide</title><script>var x=1;</script></head><body><article>"
               + "<p>Most crypto casinos ban VPN use in their terms. Stake says it may close accounts "
                 "that connect through a VPN from a restricted country, and confiscations happen.</p>" * 12
               + "</article></body></html>",
    KYC_GUIDE: "<html><body><article>"
               + "<p>No KYC crypto casinos let you play without documents, until a withdrawal triggers a "
                 "check. Rules differ and Reddit threads are full of surprises.</p>" * 12
               + "</article></body></html>",
}


@pytest.fixture()
def cfg():
    with open(os.path.join(HERE, "..", "config.yaml"), encoding="utf-8") as fh:
        c = yaml.safe_load(fh)
    c["limits"]["pause_seconds"] = 0
    c["wikipedia"]["pages"] = {"polymarket": "Polymarket", "kalshi": "Kalshi"}
    c["wikipedia"]["contact"] = "desk@example.org"
    return c


def http_for(data=None, **kw):
    kw.setdefault("guides", GUIDE_PAGES)
    return FakeHTTP(suggestions=data if data is not None else WEEK1, **kw)


def baseline(cfg, data=None, **kw):
    state = {}
    http = http_for(data, **kw)
    msgs = gd.run(cfg, state, http, T0)
    return state, http, msgs


def all_text(msgs):
    return "\n".join(m["text"] for m in msgs)


def csv_rows(state):
    import csv
    import io
    return list(csv.DictReader(io.StringIO(state["clusters_csv"])))


# ---------------------------------------------------------------------------------------------- shapes
def test_live_response_shapes_parse():
    g = load("google_suggest_raw.json")
    assert gd.parse_suggest(g["body"]) == ["how to verify provably fair"]
    assert g["body"][0] == "how to verify provably fair" and g["body"][2] == []
    y = load("youtube_suggest_raw.json")
    assert gd.parse_suggest(y["body"]) == ["is stake legal in dubai"]
    assert isinstance(y["body"][3], dict) and "google:suggestsubtypes" in y["body"][3]
    yh = load("yahoo_gossip_raw.json")
    assert gd.parse_suggest(yh["body"]) == ["crypto casino no kyc", "crypto casino without kyc"]
    with pytest.raises(ValueError):
        gd.parse_suggest({"error": "nope"})


def test_sitemap_fixture_parses():
    pages = gd.parse_sitemap(load("sitemap_editorial_trimmed.xml"))
    guides = [p for p in pages if p["section"] == "guides"]
    assert len(guides) == 9
    assert any(p["slug"] == "what-is-a-prediction-market" and p["lastmod"] == "2026-08-03" for p in guides)
    assert {p["section"] for p in pages} >= {"guides", "news", "spotlight", "investigations"}


# ---------------------------------------------------------------------------------------------- noise
@pytest.mark.parametrize("text,reason", [
    ("stake bonus code", "affiliate_or_spam"),
    ("stake promo code 2027", "affiliate_or_spam"),
    ("best crypto casino", "affiliate_or_spam"),
    ("roobet review", "affiliate_or_spam"),
    ("stake login", "affiliate_or_spam"),
    ("polymarket stock", "affiliate_or_spam"),
    ("stake casino", "navigational"),
    ("stake.us", "too_short"),
    ("steak recipe", "off_topic"),
    ("stake holder meaning", "ambiguous_brand"),
])
def test_noise_is_dropped(cfg, text, reason):
    res, why = gd.Rules(cfg).classify(text)
    assert res is None and why == reason


@pytest.mark.parametrize("text,cluster", [
    ("is stake legal in california", "stake|legality"),
    ("why is stake banned in the us", "stake|legality"),
    ("stake banned my account", "stake|account"),
    ("is it legal to use a vpn on stake", "stake|vpn"),
    ("is stake.us legal in new york", "stake_us|legality"),
    ("kalshi vs polymarket fees", "kalshi+polymarket|comparison"),
    ("polymarket vs kalshi", "kalshi+polymarket|comparison"),
    ("polymarket taxes reddit 2026", "polymarket|taxes"),
    ("can you use cash app on stake", "stake|deposits"),
    ("how to verify provably fair", "crypto_casino|provably_fair"),
    ("crypto casino no kyc", "crypto_casino|kyc"),
    ("is rainbet a scam", "rainbet|trust"),
    ("bc.game withdrawal time", "bcgame|withdrawal"),
    ("florida sweepstakes casino legal", "sweepstakes|legality"),
])
def test_questions_land_in_the_right_topic(cfg, text, cluster):
    res, why = gd.Rules(cfg).classify(text)
    assert why is None and res[0] == cluster


def test_whole_word_matching(cfg):
    # "id" is a KYC word but must not fire inside "florida"
    res, _ = gd.Rules(cfg).classify("is roobet legal in florida")
    assert res[0] == "roobet|legality" and res[3] == "florida"


# ---------------------------------------------------------------------------------------------- baseline
def test_first_run_saves_baseline_and_sends_one_line(cfg):
    state, http, msgs = baseline(cfg)
    assert len(msgs) == 1
    m = msgs[0]
    assert m["kind"] == "report" and m["key"].endswith(":baseline")
    assert "Baseline saved" in m["text"] and len(m["text"]) < 500
    assert "is stake legal in california" in state["seen"]
    assert state["cycles_done"] == 1 and state["cycle"] is None
    rows = csv_rows(state)
    assert rows and {r["cycle"] for r in rows} == {"2026-W52"}
    assert any(r["cluster"] == "stake|legality" and int(r["questions"]) >= 10 for r in rows)
    json.dumps(state)                       # the state must be JSON-serialisable


def test_called_again_inside_the_week_does_nothing(cfg):
    state, _, _ = baseline(cfg)
    http = http_for()
    assert gd.run(cfg, state, http, T0 + dt.timedelta(days=3)) == []
    assert http.calls == []


# ---------------------------------------------------------------------------------------------- changes
def test_new_question_is_reported_as_new(cfg):
    state, _, _ = baseline(cfg)
    week2 = copy.deepcopy(WEEK1)
    week2["google"]["is stake legal in"][9] = "is stake legal in ohio"         # pushes "pa" out
    week2["youtube"]["is stake legal in"].append("is stake legal in montana")
    msgs = gd.run(cfg, state, http_for(week2), T0 + WEEK)
    text = all_text(msgs)
    assert msgs and all(m["kind"] == "report" for m in msgs)
    assert "<b>NEW</b> <i>is stake legal in ohio</i>" in text
    assert "<b>2 new since 24 Dec</b>" in text
    assert "Is Stake legal where you live" in text
    row = [r for r in csv_rows(state) if r["cycle"] == "2026-W53" and r["cluster"] == "stake|legality"][0]
    assert row["new"] == "2" and row["status"] == "gap"
    assert state["last_cycle"]["new"] == 2


def test_same_answers_next_week_report_nothing_new(cfg):
    state, _, _ = baseline(cfg)
    msgs = gd.run(cfg, state, http_for(), T0 + WEEK)
    text = all_text(msgs)
    assert msgs                                  # the weekly list still goes out
    assert "<b>NEW</b>" not in text and "new since 24 Dec</b>" not in text
    assert " 0 new since 24 Dec." in text and "None new since 24 Dec" in text
    assert "Other new questions" not in text


def test_new_spam_and_navigational_suggestions_stay_out(cfg):
    state, _, _ = baseline(cfg)
    week2 = copy.deepcopy(WEEK1)
    week2["google"]["stake vpn"] += ["stake vpn bonus code 2027", "best vpn for stake casino free"]
    week2["google"]["stake"] += ["stake sign up", "stake casino online"]
    msgs = gd.run(cfg, state, http_for(week2), T0 + WEEK)
    text = all_text(msgs).split("Left out as noise")[0]
    assert "bonus code" not in text and "sign up" not in text and "best vpn" not in text
    assert "<b>NEW</b>" not in text
    assert state["last_cycle"]["new"] == 0


def test_question_from_a_newly_added_seed_is_not_called_new(cfg):
    state, _, _ = baseline(cfg)
    cfg2 = copy.deepcopy(cfg)
    cfg2["seeds"].append("stake source of funds")
    week2 = copy.deepcopy(WEEK1)
    week2["google"]["stake source of funds"] = ["stake source of funds reddit", "stake source of funds check",
                                                "stake source of funds documents"]
    msgs = gd.run(cfg2, state, http_for(week2), T0 + WEEK)
    assert "<b>NEW</b>" not in all_text(msgs)
    # one week later the same seed has history, so a fresh suggestion under it does count
    week3 = copy.deepcopy(week2)
    week3["google"]["stake source of funds"].append("stake source of funds crypto")
    msgs = gd.run(cfg2, state, http_for(week3), T0 + 2 * WEEK)
    assert state["last_cycle"]["new"] == 1


# ---------------------------------------------------------------------------------------------- gap / refresh
def test_gap_refresh_and_covered(cfg):
    cfg["schedule"]["report_on_first_run"] = True
    state, http, msgs = baseline(cfg)
    rows = {r["cluster"]: r for r in csv_rows(state)}
    # no FairGambling guide on legality or tax: gap
    assert rows["stake|legality"]["status"] == "gap"
    assert rows["polymarket|taxes"]["status"] == "gap"
    # the VPN guide exists, names Stake, never names Roobet
    assert rows["roobet|vpn"]["status"] == "refresh" and rows["roobet|vpn"]["fg_url"] == VPN_GUIDE
    assert rows["stake|vpn"]["fg_url"] == VPN_GUIDE
    # the crypto casino VPN guide must not count for Polymarket (different product)
    assert rows["kalshi+polymarket|comparison"]["fg_url"] == ""
    # the no-KYC guide was updated today and covers the questions: covered, so not in the list
    assert rows["crypto_casino|kyc"]["status"] == "covered"
    text = all_text(msgs)
    assert "[GAP]" in text and "[REFRESH]" in text
    assert "it never names Roobet" in text
    assert "KYC and source of funds checks at crypto casinos" not in text
    assert f'<a href="{VPN_GUIDE}">' in text
    # own reporting is offered as a link: Rainbet investigation news for the Rainbet trust topic
    assert rows["rainbet|trust"]["status"] == "gap"
    assert "Own reporting to link" in text


def test_mention_check_under_claims():
    body = gd.html_to_text("<article>" + "Accounts are banned in blocked countries. Payouts wait. " * 20
                           + "</article>")
    assert gd._mentions(body, "ban") and gd._mentions(body, "country") and gd._mentions(body, "payout")
    assert not gd._mentions(body, "cash app") and not gd._mentions(body, "binance")
    assert not gd._mentions(body, "uk")            # two-letter words must match exactly


def test_guides_to_refresh_block_groups_by_guide(cfg):
    cfg["schedule"]["report_on_first_run"] = True
    live = load("live_suggestions.json")["engines"]
    state = {}
    msgs = gd.run(cfg, state, FakeHTTP(suggestions=live, guides=load("guide_pages.json")["pages"]), T0)
    text = all_text(msgs)
    block = text.split("<b>Guides to refresh</b>")[1].split("\n\n")[0]
    lines = [ln for ln in block.split("\n") if ln.startswith("<a href")]
    assert 3 <= len(lines) <= cfg["report"]["max_refresh_lines"]
    wd = [ln for ln in lines if "why-is-my-crypto-casino-withdrawal" in ln][0]
    # facts checked on the live page: no brand is named, and these words are absent
    assert "never names Stake, Roobet" in wd and "bank account" in wd and "binance" in wd
    vpn = [ln for ln in lines if "can-you-use-a-vpn" in ln][0]
    assert "never names Roobet" in vpn and "Stake" not in vpn.split("never names")[1]
    assert "ban," not in vpn                      # the page says "banned", so "ban" is not reported missing
    # a guide updated today that names the brand and has the words is not an idea
    assert "Can you use a VPN on Stake" not in text


def test_old_guide_is_flagged_for_refresh(cfg):
    cfg["schedule"]["report_on_first_run"] = True
    cfg["fairgambling"]["refresh_after_days"] = 30
    data = {"google": {"crypto casino withdrawal": [
        "crypto casino withdrawal time", "crypto casino withdrawal pending", "crypto casino withdrawal limits",
        "crypto casino instant withdrawal"]}}
    state, _, msgs = baseline(cfg, data)
    row = [r for r in csv_rows(state) if r["cluster"] == "crypto_casino|withdrawal"][0]
    assert row["status"] == "refresh"
    assert "last updated 106 days ago" in all_text(msgs)


# ---------------------------------------------------------------------------------------------- dead sources
def test_one_dead_engine_does_not_stop_the_report(cfg):
    cfg["schedule"]["report_on_first_run"] = True
    state, http, msgs = baseline(cfg, dead={"yahoo"})
    text = all_text(msgs)
    assert "Is Stake legal where you live" in text
    assert "Source errors: yahoo 4" in text
    assert "Partial week: Yahoo stopped answering and was skipped" in text
    yahoo_calls = [c for c in http.calls if "yahoo" in c[0]]
    assert len(yahoo_calls) == cfg["limits"]["stop_engine_after_errors"]      # backs off, does not hammer
    assert "questions on Google, YouTube." in text and "Google, Yahoo" not in text


def test_engine_that_raises_is_counted_not_raised(cfg):
    state, http, msgs = baseline(cfg, raise_on={"youtube"})
    assert len(msgs) == 1 and "Source errors: youtube" in msgs[0]["text"]
    assert state["last_cycle"]["dead"] == ["youtube"]


def test_rate_limit_stops_the_engine_at_once(cfg):
    class Limited(FakeHTTP):
        def get(self, url, timeout=20, headers=None, params=None):
            if "suggestqueries" in url and (params or {}).get("ds") != "yt":
                self.calls.append((url, params))
                from fakehttp import Resp
                return Resp(429, "Too Many Requests")
            return super().get(url, timeout, headers, params)
    http = Limited(suggestions=WEEK1, guides=GUIDE_PAGES)
    state = {}
    gd.run(cfg, state, http, T0)
    google_calls = [c for c in http.calls if "suggestqueries" in c[0] and c[1].get("ds") != "yt"]
    assert len(google_calls) == 1
    assert state["last_cycle"]["errors"]["google"] == 1


def test_dead_sitemap_first_time_marks_topics_unchecked(cfg):
    cfg["schedule"]["report_on_first_run"] = True
    state, _, msgs = baseline(cfg, dead={"sitemap"})
    text = all_text(msgs)
    assert "[CHECK]" in text and "sitemap was not reachable" in text
    assert "fairgambling_sitemap 1" in text
    assert "[GAP]" not in text                       # never claim a gap that was not checked


def test_dead_sitemap_later_uses_last_good_copy(cfg):
    state, _, _ = baseline(cfg)
    msgs = gd.run(cfg, state, http_for(dead={"sitemap", "guides"}), T0 + WEEK)
    text = all_text(msgs)
    assert "[GAP]" in text and "fairgambling_sitemap 1" in text
    assert "FairGambling has 9 guides" in text


def test_dead_wikipedia_and_guide_pages_are_only_counted(cfg):
    cfg["schedule"]["report_on_first_run"] = True
    state, _, msgs = baseline(cfg, dead={"wikipedia", "guides"})
    text = all_text(msgs)
    assert "wikipedia 2" in text and "fairgambling_guide" in text
    assert "Wikipedia views" not in text
    assert "Is Stake legal where you live" in text
    # a guide that could not be read is never said to miss a brand
    assert "it never names" not in text
    assert "could not be read to check it covers Stake" in text


def test_wikipedia_is_skipped_without_contact_details(cfg):
    cfg["schedule"]["report_on_first_run"] = True
    cfg["wikipedia"]["contact"] = ""
    state, http, msgs = baseline(cfg)
    assert not [c for c in http.calls if "wikimedia" in c[0]]
    assert "wikipedia" not in all_text(msgs).lower()
    cfg["wikipedia"]["contact"] = "desk@example.org"
    state, http, msgs = baseline(cfg)
    assert len([c for c in http.calls if "wikimedia" in c[0]]) == 2
    assert "Wikipedia views, 28 days: 39,620 (+24.7%)" in all_text(msgs)


def test_sidebar_headlines_do_not_count_as_mentions():
    pages = load("guide_pages.json")["pages"]
    text = gd.html_to_text(pages[VPN_GUIDE])
    assert "stake" in text and "rainbet" in text          # named in the article
    assert "roobet" not in text and "polymarket" not in text   # only in the sidebar
    assert "window" not in text                           # scripts are dropped


def test_all_engines_dead_sends_one_line_and_keeps_memory(cfg):
    state, _, _ = baseline(cfg)
    before = copy.deepcopy(state["seen"])
    csv_before = state["clusters_csv"]
    msgs = gd.run(cfg, state, http_for(dead={"google", "youtube", "yahoo"}), T0 + WEEK)
    assert len(msgs) == 1 and "No data this week" in msgs[0]["text"]
    assert state["seen"] == before and state["clusters_csv"] == csv_before
    # the week after, with engines back, nothing old is called new
    msgs = gd.run(cfg, state, http_for(), T0 + 2 * WEEK)
    assert "<b>NEW</b>" not in all_text(msgs)


# ---------------------------------------------------------------------------------------------- mechanics
def test_small_budget_spreads_the_cycle_over_many_calls(cfg):
    cfg["limits"]["max_requests_per_run"] = 100
    state, http = {}, http_for()
    runs, msgs = 0, []
    while not msgs and runs < 50:
        msgs = gd.run(cfg, state, http, T0 + dt.timedelta(minutes=5 * runs))
        runs += 1
        if not msgs:
            assert state["cycle"] is not None and state["last_run_stats"]["requests"] <= 100
            json.dumps(state)
    assert runs > 3 and len(msgs) == 1 and msgs[0]["key"].endswith(":baseline")
    one_go, _, _ = baseline(cfg | {"limits": cfg["limits"] | {"max_requests_per_run": 0}})
    assert set(state["seen"]) == set(one_go["seen"])


def test_request_cap_and_deep_expansion(cfg):
    state, http, _ = baseline(cfg)
    n_suggest = len([c for c in http.calls if "suggestqueries" in c[0] or "yahoo" in c[0]])
    assert n_suggest <= cfg["limits"]["max_requests_per_cycle"]
    queries = {c[1].get("q") for c in http.calls if "suggestqueries" in c[0] and c[1].get("ds") != "yt"}
    assert "is stake legal in a" in queries and "is stake legal in z" in queries     # alphabet
    assert "how crypto casino kyc" in queries                                         # question words
    assert "how is stake legal in" not in queries                                     # already a question
    yt = {c[1].get("q") for c in http.calls if c[1].get("ds") == "yt"}
    assert "is stake legal in a" not in yt                                            # deep on Google only
    assert "is stake legal in" in state["last_cycle"]["deep_seeds"]


def test_messages_fit_telegram(cfg):
    cfg["schedule"]["report_on_first_run"] = True
    live = load("live_suggestions.json")["engines"]
    state = {}
    msgs = gd.run(cfg, state, FakeHTTP(suggestions=live, guides=GUIDE_PAGES), T0)
    assert msgs
    keys = [m["key"] for m in msgs]
    assert len(set(keys)) == len(keys)
    for m in msgs:
        assert len(m["text"]) <= 3500
        tags = set(re.findall(r"</?([a-zA-Z]+)", m["text"]))
        assert tags <= {"b", "i", "a"}
        stripped = re.sub(r"</?(?:b|i|a)(?: href=\"[^\"]*\")?>", "", m["text"])
        assert "<" not in stripped and ">" not in stripped
        assert "\u2014" not in m["text"] and "!" not in m["text"]
        assert m["text"].count("<b>") == m["text"].count("</b>")
        assert m["text"].count("<i>") == m["text"].count("</i>")


def test_live_data_gives_a_usable_list(cfg):
    cfg["schedule"]["report_on_first_run"] = True
    live = load("live_suggestions.json")["engines"]
    state = {}
    msgs = gd.run(cfg, state, FakeHTTP(suggestions=live, guides=GUIDE_PAGES), T0)
    text = all_text(msgs)
    ideas = re.findall(r"<b>(\d+)\. ", text)
    assert 8 <= len(ideas) <= 12
    assert "First week, no comparison yet" in text
    body = text.split("Left out as noise")[0]
    assert "bonus code" not in body and "promo code" not in body and "login" not in body


def test_csv_keeps_history_and_exports(cfg, tmp_path):
    cfg["report"]["csv_keep_cycles"] = 2
    state, _, _ = baseline(cfg)
    gd.run(cfg, state, http_for(), T0 + WEEK)
    gd.run(cfg, state, http_for(), T0 + 2 * WEEK)
    rows = csv_rows(state)
    assert sorted({r["cycle"] for r in rows}) == ["2026-W53", "2027-W01"]      # oldest cycle dropped
    assert list(rows[0].keys()) == gd.CSV_FIELDS
    out = tmp_path / "clusters.csv"
    assert gd.export_csv(state, str(out)) == len(rows)
    assert out.read_text(encoding="utf-8").startswith("cycle,date,cluster,")


def test_old_questions_are_forgotten(cfg):
    cfg["report"]["prune_after_days"] = 10
    state, _, _ = baseline(cfg)
    week2 = copy.deepcopy(WEEK1)
    week2["google"]["is rainbet legit"] = []
    gd.run(cfg, state, http_for(week2), T0 + WEEK)
    assert "is rainbet a scam" in state["seen"]
    gd.run(cfg, state, http_for(week2), T0 + 2 * WEEK)
    assert "is rainbet a scam" not in state["seen"]
    assert "is stake legal in california" in state["seen"]


# ---------------------------------------------------------------------------------------------- command line
def test_main_prints_counts_only_unless_dry(cfg, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(gd, "_RequestsHTTP", lambda: http_for())
    monkeypatch.setattr(gd.time, "sleep", lambda s: None)
    state_path = tmp_path / "state.json"
    csv_path = tmp_path / "clusters.csv"
    assert gd.main(["--state", str(state_path), "--csv", str(csv_path)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("guide_demand: requests=") and "messages=1" in out
    assert "stake" not in out.lower()                       # counts only, no content
    assert json.loads(state_path.read_text())["cycles_done"] == 1
    assert csv_path.read_text().startswith("cycle,date,cluster,")
    # dry run on a fresh state: prints the messages, saves nothing
    dry_state = tmp_path / "dry.json"
    assert gd.main(["--dry", "--first-report", "--state", str(dry_state)]) == 0
    out = capsys.readouterr().out
    assert "Is Stake legal where you live" in out and not dry_state.exists()
