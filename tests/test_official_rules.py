"""A government ban on unlicensed gambling sponsors is core news: on 26 Dec 2026 the UK's confirmed ban scored 55.
Names below are invented except the rule's own wording."""
import datetime as dt
import os
import sys

RADAR_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RADAR_DIR)
os.environ.pop("ANTHROPIC_API_KEY", None)
import yaml  # noqa: E402

import radar  # noqa: E402

T = dt.datetime(2026, 12, 26, 2, 0, tzinfo=dt.timezone.utc)
CFG = yaml.safe_load(open(os.path.join(RADAR_DIR, "config.yaml"), encoding="utf-8"))


def item(text):
    return {"check": "news", "text": text, "key": "n:x", "level": "LOW"}


def verdict(**kw):
    v = {"relevance": 2, "gambling_link": "gambling sponsorships", "who": "westland government", "who_kind": "lawmaker_or_government",
         "act": "law_or_rule_proposed", "obj": "unlicensed sponsors", "when": "2026-12-26", "amount": "", "story": "",
         "link": "new_event", "new_fact": "", "kind": "news_report", "unsure": False, "tier": 55, "nudge": 0, "line": "x", "why": "x"}
    v.update(kw)
    return v


def test_confirmed_ban_on_unlicensed_sponsors_with_a_date_scores_85():
    it = item("[en-US] Westland to ban unlicensed gambling sponsorships from August 2027 - Daily Wire (25 Dec 2026) https://dw.example/a")
    assert radar.judge_score(CFG, verdict(), it, T)[0] >= 85


def test_official_title_without_the_word_sponsor_also_counts():
    it = item("[gov.example] Unlicensed gambling firms to be kicked out of sport in time for the 2027/28 football season https://gov.example/n")
    assert radar.judge_score(CFG, verdict(gambling_link="Unlicensed gambling firms", act="law_or_rule_passed"), it, T)[0] >= 85


def test_a_plan_with_no_date_is_lifted_to_core_but_keeps_its_tier():
    it = item("Westland ministers want to ban unlicensed gambling sponsors, a consultation says")
    assert radar.judge_score(CFG, verdict(), it, T)[0] == 55


def test_other_list_2_rules_are_untouched():
    it = item("Westland confirms new land-based casino smoking rules from August 2027")
    assert radar.judge_score(CFG, verdict(gambling_link="casino", obj="smoking rules"), it, T)[0] <= 55


def test_a_company_cannot_use_the_rule_lift():
    it = item("Westland bookmaker to drop unlicensed gambling sponsorship deals from August 2027")
    assert radar.judge_score(CFG, verdict(who="westbet", who_kind="online_casino_or_sportsbook"), it, T)[0] < 85


def test_govuk_gambling_news_page_is_watched():
    pages = [p for p in CFG["pages"]["list"] if p["url"].startswith("https://www.gov.uk/search/news-and-communications")]
    assert pages and pages[0]["high"] and "gambl" in pages[0]["text_pattern"]


def test_judge_prompt_says_a_confirmed_rule_is_passed_and_sponsorship_rules_are_core():
    p = radar.JUDGE_SYSTEM
    assert "law_or_rule_passed even when the legal text follows later" in p
    assert "gambling sponsorship or advertising that covers unlicensed or online operators is list 1" in p
