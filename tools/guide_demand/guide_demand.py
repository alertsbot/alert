"""guide_demand: weekly "which evergreen guide should I write or refresh" tracker.

It asks free search-suggestion endpoints (Google, YouTube, Yahoo) what people type around crypto casinos,
online gambling and prediction markets, filters affiliate and navigational noise, groups the questions
into guide topics (entity x intent), remembers them week to week, and compares them with the guides and
articles listed in FairGambling's editorial sitemap.

Entry point:  run(cfg, state, http, now) -> list[{"key", "kind", "text"}]
Dry run:      python guide_demand.py --dry
Standard library + requests + pyyaml only.
"""
from __future__ import annotations

import csv
import datetime as dt
import html
import io
import json
import math
import re
import time
import unicodedata
import xml.etree.ElementTree as ET

VERSION = 1
MAX_MSG = 3400          # Telegram allows 4096; the brief caps messages at 3,500
QUESTION_WORDS = {"how", "why", "can", "is", "are", "does", "do", "what", "when", "where", "which",
                  "who", "will", "should", "did"}
STOPWORDS = QUESTION_WORDS | {
    "a", "an", "the", "in", "on", "at", "for", "to", "of", "my", "your", "you", "i", "it", "its", "be",
    "with", "from", "and", "or", "use", "using", "get", "there", "any", "me", "we", "they", "that",
    "their", "our", "his", "her",
    "this", "have", "has", "if", "so", "by", "as", "u", "s", "t", "im", "am", "been", "being", "was"}
# words that say nothing as a "most asked about" facet
FACET_STOP = {"not", "site", "work", "works", "working", "today", "now", "much", "like", "online", "real",
              "explained", "meaning", "definition", "account", "money", "vs", "versus", "letting", "asking",
              "know", "no", "yes", "mit", "con", "para", "pour"}


# --------------------------------------------------------------------------------------------------
# text helpers
# --------------------------------------------------------------------------------------------------
def norm(text) -> str:
    """Lowercase, fold unicode, keep letters, digits, and dots or apostrophes inside words."""
    s = unicodedata.normalize("NFKC", str(text)).lower()
    s = s.replace("\u2019", "'").replace("\u2018", "'").replace("`", "'")
    s = re.sub(r"[^\w.' ]+|_", " ", s, flags=re.UNICODE)                # hyphens become spaces
    s = re.sub(r"(?<![a-z0-9])[.']+|[.']+(?![a-z0-9])", " ", s)         # stray punctuation at word edges
    return re.sub(r"\s+", " ", s).strip()


def term_regex(terms):
    """Compile a word list into one regex. Whole-word match; * means any run of word characters."""
    parts = []
    for t in terms or []:
        t = norm(str(t).replace("*", "zzwildzz"))
        if not t:
            continue
        pat = re.escape(t).replace("zzwildzz", r"[\w']*").replace(r"\ ", r"\s+")
        parts.append(pat)
    if not parts:
        return None
    parts.sort(key=len, reverse=True)
    return re.compile(r"(?<![\w.])(?:" + "|".join(parts) + r")(?![\w])", re.UNICODE)


def esc(text) -> str:
    return html.escape(str(text), quote=False)


def _aware(now: dt.datetime) -> dt.datetime:
    return now if now.tzinfo else now.replace(tzinfo=dt.timezone.utc)


def _parse_date(s):
    if not s:
        return None
    try:
        d = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        try:
            return dt.datetime.strptime(str(s)[:10], "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
        except ValueError:
            return None


def _fmt_int(n) -> str:
    return f"{int(n):,}"


# --------------------------------------------------------------------------------------------------
# compiled config
# --------------------------------------------------------------------------------------------------
class Rules:
    """Config compiled once per run."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.entities = {}
        alias_rows = []
        for e in cfg.get("entities") or []:
            e = dict(e)
            self.entities[e["id"]] = e
            e["_re"] = term_regex(e.get("aliases") or [])
            for a in e.get("aliases") or []:
                alias_rows.append((len(norm(a.replace("*", ""))), e["id"], term_regex([a])))
        # longest alias first so "stake.us" wins over "stake"
        self.alias_rows = sorted(alias_rows, key=lambda r: -r[0])
        self.intents = []
        for it in cfg.get("intents") or []:
            it = dict(it)
            it["_any"] = term_regex(it.get("any"))
            it["_not"] = term_regex(it.get("not_any"))
            it["_slug"] = term_regex(it.get("slug_any") or it.get("any"))
            self.intents.append(it)
        self.intent_by_id = {it["id"]: it for it in self.intents}
        nz = cfg.get("noise") or {}
        self.drop = term_regex(nz.get("drop_any"))
        self.protect = term_regex(nz.get("protect"))
        self.strip = term_regex(nz.get("strip_tokens"))
        self.navigational = {norm(x) for x in nz.get("navigational") or []}
        self.context = term_regex(nz.get("context_any"))
        self.min_tokens = int(nz.get("min_tokens", 2))
        self.max_tokens = int(nz.get("max_tokens", 12))

    # ---- classification ---------------------------------------------------------------------
    def find_entities(self, text: str):
        """Return (entity ids in order of appearance, text with entity aliases removed)."""
        spans = []
        work = text
        for _, eid, rx in self.alias_rows:
            if rx is None:
                continue
            for m in rx.finditer(work):
                spans.append((m.start(), eid))
                work = work[:m.start()] + " " * (m.end() - m.start()) + work[m.end():]
        spans.sort()
        ids = []
        for _, eid in spans:
            if eid not in ids:
                ids.append(eid)
        return ids, re.sub(r"\s+", " ", work).strip()

    def canon(self, raw: str) -> str:
        """Normalised text without site modifiers and years: "stake vpn reddit 2026" -> "stake vpn"."""
        text = norm(raw)
        if self.strip is not None:
            text = re.sub(r"\s+", " ", self.strip.sub(" ", text)).strip()
        return text

    def classify(self, raw: str):
        """Return ((cluster_id, entity_key, intent_id, facet), None) or (None, reason)."""
        text = self.canon(raw)
        toks = text.split()
        if len(toks) < self.min_tokens:
            return None, "too_short"
        if len(toks) > self.max_tokens:
            return None, "too_long"
        check = self.protect.sub(" ", text) if self.protect is not None else text
        if self.drop is not None and self.drop.search(check):
            return None, "affiliate_or_spam"
        ids, residual = self.find_entities(text)
        brands = [i for i in ids if self.entities[i].get("kind") == "brand"]
        cats = [i for i in ids if self.entities[i].get("kind") != "brand"]
        intent = None
        for it in self.intents:
            if it["_any"] is None or not it["_any"].search(text):
                continue
            if it["_not"] is not None and it["_not"].search(text):
                continue
            if it.get("two_brands") and len(brands) < 2:
                continue
            intent = it
            break
        if not ids:
            # concept questions with no brand ("how to verify provably fair") belong to a default entity
            home = intent.get("standalone") if intent is not None else None
            if not home or home not in self.entities:
                return None, "off_topic"
            cats = [home]
        rest = [t for t in residual.split() if t not in self.navigational and t not in STOPWORDS]
        if not rest:
            return None, "navigational"
        if brands:
            primary = brands[0]
            if self.entities[primary].get("ambiguous") and intent is None:
                if not cats and not (self.context is not None and self.context.search(residual)):
                    return None, "ambiguous_brand"
        else:
            primary = cats[0]
        if intent is not None and intent.get("two_brands"):
            pair = sorted(brands[:2])
            ent_key = "+".join(pair)
        else:
            ent_key = primary
        iid = intent["id"] if intent is not None else "other"
        # facet: what is left once entity, intent words and stopwords are gone (a place, a game, a coin)
        fac_text = residual
        if intent is not None:
            fac_text = intent["_any"].sub(" ", fac_text)
        fac = [t for t in fac_text.split() if t not in STOPWORDS and len(t) > 1 and not t.isdigit()]
        if all(t in FACET_STOP for t in fac):
            fac = []
        return (f"{ent_key}|{iid}", ent_key, iid, " ".join(fac)), None

    def entity_name(self, ent_key: str) -> str:
        names = [self.entities[i]["name"] for i in ent_key.split("+") if i in self.entities]
        return " vs ".join(names) if names else ent_key

    def entity_kind(self, ent_key: str) -> str:
        first = ent_key.split("+")[0]
        return self.entities.get(first, {}).get("kind", "brand")

    def entity_category(self, ent_key: str) -> str:
        first = ent_key.split("+")[0]
        return self.entities.get(first, {}).get("category", "")

    def title(self, ent_key: str, iid: str) -> str:
        it = self.intent_by_id.get(iid)
        name = self.entity_name(ent_key)
        if it is None:
            return f"{name}: other questions"
        tpl = it.get("title_cat") if self.entity_kind(ent_key) != "brand" and it.get("title_cat") else it["title"]
        out = tpl.replace("{e}", name)
        return out[0].upper() + out[1:]


# --------------------------------------------------------------------------------------------------
# seeds and queue
# --------------------------------------------------------------------------------------------------
def build_seeds(cfg: dict):
    """Return ordered list of (query, deep_flag). Topic seeds first, then brand templates."""
    out, seen = [], set()

    def add(q, deep=False):
        q = norm(q)
        if q and q not in seen:
            seen.add(q)
            out.append([q, bool(deep)])
        elif q and deep:
            for row in out:
                if row[0] == q:
                    row[1] = True

    for s in cfg.get("seeds") or []:
        if isinstance(s, dict):
            add(s.get("q", ""), s.get("deep", False))
        else:
            add(s)
    tpls = cfg.get("templates") or {}
    for e in cfg.get("entities") or []:
        for t in tpls.get(e.get("templates") or "none") or []:
            add(t.replace("{q}", e.get("q") or e["name"]))
    return [(q, d) for q, d in out]


def enabled_engines(cfg: dict):
    return [k for k, v in (cfg.get("engines") or {}).items() if v.get("enabled")]


def _qkey(engine: str, query: str) -> str:
    return f"{engine}|{query}"


def _start_cycle(cfg: dict, now: dt.datetime) -> dict:
    iso = now.isocalendar()
    queue = []
    # seed by seed, engine by engine, so a small per-run budget still spreads over all engines
    for q, _deep in build_seeds(cfg):
        for eng in enabled_engines(cfg):
            queue.append([eng, q, q, 0])
    cap = int((cfg.get("limits") or {}).get("max_requests_per_cycle", 900))
    return {
        "id": f"{iso[0]}-W{iso[1]:02d}",
        "started": now.isoformat(),
        "phase": 1,
        "queue": queue[:cap],
        "pos": 0,
        "found": {},
        "ok": [],
        "errors": {},
        "streak": {},
        "dead": [],
        "yield": {},
        "requests": 0,
        "skipped": 0,
    }


def _add_deep_phase(cfg: dict, cyc: dict) -> None:
    exp = cfg.get("expansion") or {}
    deep_engines = [e for e in exp.get("deep_engines") or [] if e in enabled_engines(cfg)]
    cap = int((cfg.get("limits") or {}).get("max_requests_per_cycle", 900))
    max_deep = int(exp.get("max_deep_seeds", 12))
    full = int(exp.get("deep_when_at_least", 10))
    seeds = build_seeds(cfg)
    chosen = [q for q, d in seeds if d]
    auto = []
    for q, d in seeds:
        if d:
            continue
        best = max([cyc["yield"].get(_qkey(e, q), 0) for e in deep_engines] or [0])
        if best >= full:
            auto.append((-best, q))
    auto.sort()
    chosen += [q for _, q in auto]
    chosen = chosen[:max_deep]
    alphabet = str(exp.get("alphabet") or "")
    prefixes = [norm(p) for p in exp.get("question_prefixes") or []]
    extra = []
    for q in chosen:
        first = q.split()[0] if q.split() else ""
        for eng in deep_engines:
            for ch in alphabet:
                extra.append([eng, f"{q} {ch}", q, 1])
            if first not in QUESTION_WORDS:
                for p in prefixes:
                    extra.append([eng, f"{p} {q}", q, 1])
    room = max(0, cap - len(cyc["queue"]))
    cyc["queue"].extend(extra[:room])
    cyc["deep_seeds"] = chosen
    cyc["phase"] = 2


# --------------------------------------------------------------------------------------------------
# fetching
# --------------------------------------------------------------------------------------------------
def parse_suggest(payload) -> list:
    """OpenSearch suggestion shape: ["query", ["s1", "s2", ...], ...]. Returns list of strings."""
    if not isinstance(payload, list) or len(payload) < 2 or not isinstance(payload[1], list):
        raise ValueError("unexpected suggest shape")
    out = []
    for item in payload[1]:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, list) and item and isinstance(item[0], str):
            out.append(item[0])
    return out


def _json_of(resp):
    try:
        return resp.json()
    except Exception:
        return json.loads(resp.text)


def fetch_suggest(cfg: dict, http, engine: str, query: str) -> list:
    ec = cfg["engines"][engine]
    params = dict(ec.get("params") or {})
    params[ec.get("q_param", "q")] = query
    headers = {"User-Agent": (cfg.get("limits") or {}).get("user_agent", "guide-demand-tracker/1.0"),
               "Accept": "application/json"}
    resp = http.get(ec["url"], timeout=20, headers=headers, params=params)
    if resp.status_code != 200:
        raise RuntimeError(f"http {resp.status_code}")
    return parse_suggest(_json_of(resp))


def _crawl(cfg: dict, cyc: dict, http, budget: int) -> int:
    """Work through the queue. Returns the number of requests made in this call."""
    lim = cfg.get("limits") or {}
    pause = float(lim.get("pause_seconds", 1.0))
    stop_after = int(lim.get("stop_engine_after_errors", 4))
    made = 0
    while cyc["pos"] < len(cyc["queue"]):
        if budget and made >= budget:
            break
        eng, query, seed, _depth = cyc["queue"][cyc["pos"]]
        cyc["pos"] += 1
        if eng in cyc["dead"]:
            cyc["skipped"] += 1
            continue
        if made and pause > 0:
            time.sleep(pause)
        made += 1
        cyc["requests"] += 1
        try:
            sugg = fetch_suggest(cfg, http, eng, query)
        except Exception as ex:     # one dead source never stops the others
            cyc["errors"][eng] = cyc["errors"].get(eng, 0) + 1
            cyc["streak"][eng] = cyc["streak"].get(eng, 0) + 1
            rate_limited = "http 429" in str(ex) or "http 403" in str(ex)
            if cyc["streak"][eng] >= stop_after or rate_limited:
                cyc["dead"].append(eng)
            continue
        cyc["streak"][eng] = 0
        qk = _qkey(eng, query)
        cyc["ok"].append(qk)
        cyc["yield"][qk] = len(sugg)
        for s in sugg:
            n = norm(s)
            if not n:
                continue
            rec = cyc["found"].setdefault(n, {"e": [], "q": []})
            if eng not in rec["e"]:
                rec["e"].append(eng)
            if len(rec["q"]) < 4 and qk not in rec["q"]:
                rec["q"].append(qk)
    return made


# --------------------------------------------------------------------------------------------------
# FairGambling sitemap and guide text
# --------------------------------------------------------------------------------------------------
def parse_sitemap(xml_text: str) -> list:
    """Return [{"url", "section", "slug", "lastmod"}] from a standard sitemap urlset."""
    root = ET.fromstring(xml_text.encode("utf-8") if isinstance(xml_text, str) else xml_text)
    out = []
    for node in root.iter():
        if not node.tag.endswith("}url") and node.tag != "url":
            continue
        loc = lastmod = ""
        for ch in node:
            tag = ch.tag.rsplit("}", 1)[-1]
            if tag == "loc":
                loc = (ch.text or "").strip()
            elif tag == "lastmod":
                lastmod = (ch.text or "").strip()
        m = re.match(r"https?://[^/]+/([^/?#]+)/([^?#]+?)/?$", loc)
        if not m:
            continue
        out.append({"url": loc, "section": m.group(1), "slug": m.group(2).split("/")[-1],
                    "lastmod": lastmod[:10]})
    return out


def load_fg(cfg: dict, state: dict, http, errors: dict) -> list:
    fc = cfg.get("fairgambling") or {}
    try:
        resp = http.get(fc["sitemap"], timeout=30,
                        headers={"User-Agent": (cfg.get("limits") or {}).get("user_agent", "")})
        if resp.status_code != 200:
            raise RuntimeError(f"http {resp.status_code}")
        pages = parse_sitemap(resp.text)
        if not pages:
            raise RuntimeError("empty sitemap")
        keep = set(fc.get("guide_sections") or []) | set(fc.get("other_sections") or [])
        pages = [p for p in pages if p["section"] in keep]
        state["fg_pages"] = [[p["url"], p["lastmod"]] for p in pages]     # public data, cached
        state["fg_fetched"] = True
        return pages
    except Exception:
        errors["fairgambling_sitemap"] = errors.get("fairgambling_sitemap", 0) + 1
        state["fg_fetched"] = False
        pages = []
        for url, lastmod in state.get("fg_pages") or []:
            m = re.match(r"https?://[^/]+/([^/?#]+)/([^?#]+?)/?$", url)
            if m:
                pages.append({"url": url, "section": m.group(1), "slug": m.group(2).split("/")[-1],
                              "lastmod": lastmod})
        return pages


def html_to_text(page: str) -> str:
    """Article text of a guide page. Sidebars and "related" headlines must not count as mentions, so:
    keep the largest <article> (or <main>) if there is one, drop aside/nav/header/footer, and drop the
    text of links that point at other editorial pages."""
    page = re.sub(r"(?is)<!--.*?-->", " ", page)
    page = re.sub(r"(?is)<(script|style|noscript|svg|template)\b.*?</\1>", " ", page)
    blocks = re.findall(r"(?is)<article\b.*?</article>", page) or re.findall(r"(?is)<main\b.*?</main>", page)
    if blocks:
        page = max(blocks, key=len)
    page = re.sub(r"(?is)<(aside|nav|footer|header)\b.*?</\1>", " ", page)
    page = re.sub(r"(?is)<a\b[^>]*href=[\"'][^\"']*/(?:news|spotlight|pulse|investigations|guides)/[^\"']*[\"'][^>]*>.*?</a>",
                  " ", page)
    page = re.sub(r"(?s)<[^>]+>", " ", page)
    return norm(html.unescape(page))


def slug_text(slug: str) -> str:
    return norm(slug.replace("-", " ").replace("_", " "))


def slug_title(slug: str, limit: int = 58) -> str:
    t = slug.replace("-", " ").strip()
    t = t[:1].upper() + t[1:]
    return t if len(t) <= limit else t[:limit - 1].rstrip() + "…"


# --------------------------------------------------------------------------------------------------
# Wikipedia pageviews (official Wikimedia REST API)
# --------------------------------------------------------------------------------------------------
def load_wiki(cfg: dict, http, now: dt.datetime, errors: dict) -> dict:
    """Return {entity_id: {"last": views last 28 days, "prev": views in the 28 days before, "pct": change}}."""
    wc = cfg.get("wikipedia") or {}
    out = {}
    contact = str(wc.get("contact") or "").strip()
    if not wc.get("enabled") or not contact:
        return out                      # Wikimedia requires contact details in the User-Agent
    days = int(wc.get("days", 56))
    end = (now - dt.timedelta(days=2)).date()
    start = end - dt.timedelta(days=days - 1)
    ua = f"guide-demand-tracker/1.0 ({contact})"
    for eid, title in (wc.get("pages") or {}).items():
        url = ("https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/"
               f"{wc.get('project', 'en.wikipedia')}/all-access/user/{title}/daily/"
               f"{start:%Y%m%d}/{end:%Y%m%d}")
        try:
            resp = http.get(url, timeout=20, headers={"User-Agent": ua, "Accept": "application/json"})
            if resp.status_code != 200:
                raise RuntimeError(f"http {resp.status_code}")
            items = _json_of(resp).get("items") or []
            rows = sorted((str(i["timestamp"])[:8], int(i["views"])) for i in items)
            if len(rows) < 30:
                raise RuntimeError("too few days")
            half = len(rows) // 2
            prev = sum(v for _, v in rows[:half])
            last = sum(v for _, v in rows[half:])
            pct = round(100.0 * (last - prev) / prev, 1) if prev else 0.0
            out[eid] = {"last": last, "prev": prev, "pct": pct, "days": len(rows) - half}
        except Exception:
            errors["wikipedia"] = errors.get("wikipedia", 0) + 1
    return out


# --------------------------------------------------------------------------------------------------
# clustering, matching, scoring
# --------------------------------------------------------------------------------------------------
def is_question(text: str) -> bool:
    t = text.split()
    return bool(t) and t[0] in QUESTION_WORDS


def merge_found(rules: Rules, found: dict) -> dict:
    """Fold raw suggestions that are the same question ("x reddit", "x 2026") into one record."""
    out = {}
    for n, rec in found.items():
        c = rules.canon(n)
        if not c:
            continue
        m = out.setdefault(c, {"e": [], "q": []})
        for e in rec["e"]:
            if e not in m["e"]:
                m["e"].append(e)
        for q in rec["q"]:
            if q not in m["q"]:
                m["q"].append(q)
    return out


def build_clusters(cfg: dict, rules: Rules, merged: dict, seen: dict, queried: dict, first_cycle: bool):
    """Group this cycle's questions into topics. Returns (clusters dict, dropped counts)."""
    confirm_only = {k for k, v in (cfg.get("engines") or {}).items() if v.get("confirm_only")}
    echoes = {rules.canon(q) for q, _deep in build_seeds(cfg)}
    clusters, dropped = {}, {}
    for n, rec in merged.items():
        if n in echoes:
            # the engine handing our own seed back is not a question anybody added
            dropped["seed_echo"] = dropped.get("seed_echo", 0) + 1
            continue
        res, reason = rules.classify(n)
        if res is None:
            dropped[reason] = dropped.get(reason, 0) + 1
            continue
        if confirm_only and all(e in confirm_only for e in rec["e"]):
            # a weak engine may confirm a question but cannot add one on its own
            dropped["weak_engine_only"] = dropped.get("weak_engine_only", 0) + 1
            continue
        cid, ent, iid, facet = res
        # "new" needs two things: never seen before, and at least one query that produced it was also
        # asked in an earlier cycle. A question that only shows up because a seed was added is not new.
        new = (not first_cycle) and n not in seen and any(q in queried for q in rec["q"])
        c = clusters.setdefault(cid, {"id": cid, "entity": ent, "intent": iid, "items": [], "engines": set(),
                                      "facets": {}})
        c["items"].append({"text": n, "engines": list(rec["e"]), "new": new, "q": is_question(n),
                           "facet": facet})
        c["engines"].update(rec["e"])
        if facet:
            c["facets"][facet] = c["facets"].get(facet, 0) + len(rec["e"])
    return clusters, dropped


def _mentions(body: str, phrase: str) -> bool:
    """True if every word of the phrase is somewhere in the page text. Longer words may carry another
    ending ("ban" finds "banned", "country" finds "countries"). Built to under-claim: the report only
    says "no mention found" when a word is really absent."""
    words = phrase.split()
    for w in words:
        if len(w) <= 2:
            pat = r"(?<!\w)" + re.escape(w) + r"(?!\w)"
        else:
            stem = w[:-1] if len(w) > 4 and w[-1] in "sy" else w
            pat = r"(?<!\w)" + re.escape(stem) + r"\w*"
        if not re.search(pat, body):
            return False
    return bool(words)


def match_fg(rules: Rules, cluster: dict, pages: list, guide_sections: set):
    """Find FairGambling pages close to a cluster. Returns (guide or None, exact flag, news list)."""
    it = rules.intent_by_id.get(cluster["intent"])
    if it is None or it["_slug"] is None:
        return None, False, []
    ent_ids = cluster["entity"].split("+")
    ent_res = [rules.entities[i]["_re"] for i in ent_ids if i in rules.entities and rules.entities[i]["_re"]]
    kind = rules.entity_kind(cluster["entity"])
    category = rules.entity_category(cluster["entity"])
    guide, exact, news = None, False, []
    for p in sorted(pages, key=lambda p: p["lastmod"], reverse=True):
        st = slug_text(p["slug"])
        if not it["_slug"].search(st):
            continue
        has_entity = bool(ent_res) and all(rx.search(st) for rx in ent_res)
        ids_in_slug, _ = rules.find_entities(st)
        brands_in_slug = [i for i in ids_in_slug if rules.entities[i].get("kind") == "brand"]
        cats_in_slug = {rules.entities[i].get("category") for i in ids_in_slug}
        if p["section"] in guide_sections:
            if has_entity:
                if not exact:
                    guide, exact = p, True
            elif not brands_in_slug and (not cats_in_slug or category in cats_in_slug):
                # a generic guide on the same kind of product ("crypto casino" guide for a Stake topic)
                if guide is None:
                    guide = p
                    exact = kind != "brand"
        elif has_entity and len(news) < 2:
            news.append(p)
    return guide, exact, news


def score_clusters(cfg: dict, rules: Rules, clusters: dict, pages: list, wiki: dict, guide_texts: dict,
                   now: dt.datetime, fg_ok: bool) -> list:
    rc = cfg.get("report") or {}
    w = rc.get("weights") or {}
    fc = cfg.get("fairgambling") or {}
    guide_sections = set(fc.get("guide_sections") or ["guides"])
    refresh_days = int(fc.get("refresh_after_days", 150))
    out = []
    for c in clusters.values():
        items = c["items"]
        n = len(items)
        n_new = sum(1 for i in items if i["new"])
        n_q = sum(1 for i in items if i["q"])
        it = rules.intent_by_id.get(c["intent"])
        weight = float(it.get("weight", 1.0)) if it else 0.4
        guide, exact, news = match_fg(rules, c, pages, guide_sections) if pages else (None, False, [])
        reasons = []
        unread = False
        verdict = {"brands": [], "detail": [], "fresh": 0, "unread": False}
        status = "gap"
        age = None
        if not pages and not fg_ok:
            status = "unknown"
        elif guide is not None:
            d = _parse_date(guide["lastmod"])
            age = (now - d).days if d else None
            body = guide_texts.get(guide["url"])
            brand_missing, detail = [], []
            if body:
                for eid in c["entity"].split("+"):
                    e = rules.entities.get(eid)
                    if e and e.get("kind") == "brand" and e["_re"] is not None and not e["_re"].search(body):
                        brand_missing.append(e["name"])
                facets = sorted(c["facets"].items(), key=lambda kv: (-kv[1], kv[0]))
                detail = [f for f, _cnt in facets[:8] if len(f) > 2 and not _mentions(body, f)][:4]
            elif not exact and rules.entity_kind(c["entity"]) == "brand":
                unread = True
            # what makes a guide a refresh candidate: new questions, age, or a brand it never names.
            # Missing places and methods are listed as detail but do not trigger a refresh on their own.
            fresh = [i for i in items if i["new"]]
            if body:
                fresh = [i for i in fresh if not i["facet"] or not _mentions(body, i["facet"])]
            if fresh:
                reasons.append(f"{len(fresh)} new question{'s' if len(fresh) != 1 else ''} it has no words for"
                               if body else f"{len(fresh)} new question{'s' if len(fresh) != 1 else ''}")
            if age is not None and age > refresh_days:
                reasons.append(f"last updated {age} days ago")
            if brand_missing:
                reasons.append("it never names " + " or ".join(brand_missing))
            if unread:
                reasons.append(f"general guide, could not be read to check it covers "
                               f"{rules.entity_name(c['entity'])}")
            if reasons and detail:
                reasons.append("no mention found of: " + ", ".join(detail))
            status = "refresh" if reasons else "covered"
            verdict = {"brands": brand_missing if reasons else [], "detail": detail if reasons else [],
                       "fresh": len(fresh), "unread": unread}
        wk = wiki.get(c["entity"].split("+")[0])
        score = float(w.get("size", 10)) * math.log2(1 + n)
        score += float(w.get("engine", 4)) * max(0, len(c["engines"]) - 1)
        score += float(w.get("new", 6)) * min(n_new, 5)
        score += float(w.get("question", 5)) * (n_q / n if n else 0)
        score += {"gap": float(w.get("gap", 15)), "refresh": float(w.get("refresh", 8)),
                  "covered": float(w.get("covered", -25))}.get(status, 0.0)
        if news:
            score += float(w.get("news", 3))
        if wk and wk["pct"] >= 25:
            score += float(w.get("wiki_up", 5))
        score *= weight
        out.append({
            "id": c["id"], "entity": c["entity"], "intent": c["intent"],
            "title": rules.title(c["entity"], c["intent"]),
            "n": n, "new": n_new, "questions": n_q, "engines": sorted(c["engines"]),
            "items": items, "facets": c["facets"], "status": status, "guide": guide, "guide_exact": exact,
            "guide_age": age, "news": news, "reasons": reasons, "verdict": verdict, "wiki": wk,
            "score": round(score, 1),
        })
    out.sort(key=lambda r: (-r["score"], r["id"]))
    return out


def pick_ideas(cfg: dict, rules: Rules, scored: list):
    """Apply the size floor and the variety caps. One idea per intent and product type (a Stake legality
    guide and a Polymarket legality guide are different guides; Stake and Roobet legality are the same
    pattern). Returns (ideas, {idea id: [sibling clusters]})."""
    rc = cfg.get("report") or {}
    max_ideas = int(rc.get("max_ideas", 12))
    min_size = int(rc.get("min_cluster_size", 3))
    per_intent = int(rc.get("max_per_intent", 3))
    per_entity = int(rc.get("max_per_entity", 3))
    ideas, siblings, owner = [], {}, {}
    ci, ce = {}, {}
    for r in scored:
        if r["intent"] == "other" or r["status"] == "covered" or r["n"] < min_size:
            continue
        slot = (r["intent"], rules.entity_category(r["entity"]))
        if slot in owner:
            siblings.setdefault(owner[slot], []).append(r)
            continue
        if (len(ideas) >= max_ideas or ci.get(r["intent"], 0) >= per_intent
                or ce.get(r["entity"], 0) >= per_entity):
            continue
        ideas.append(r)
        owner[slot] = r["id"]
        ci[r["intent"]] = ci.get(r["intent"], 0) + 1
        ce[r["entity"]] = ce.get(r["entity"], 0) + 1
    return ideas, siblings


# --------------------------------------------------------------------------------------------------
# messages
# --------------------------------------------------------------------------------------------------
def _sample_questions(items: list, k: int) -> list:
    """Pick the questions to print: new ones first, then those several engines agree on, then real
    questions. At most two that start the same way, so the line shows the range of what is asked."""
    def bare(i):
        return len([t for t in i["text"].split() if t not in STOPWORDS]) <= 2
    ranked = sorted(items, key=lambda i: (not i["new"], bare(i), -len(i["engines"]), not i["q"],
                                          len(i["text"]), i["text"]))
    out, sigs, shapes = [], set(), {}
    for i in ranked:
        toks = [t for t in i["text"].split() if t not in STOPWORDS]
        sig = " ".join(sorted(toks))
        shape = " ".join(i["text"].split()[:4])
        if sig in sigs or shapes.get(shape, 0) >= 2:
            continue
        sigs.add(sig)
        shapes[shape] = shapes.get(shape, 0) + 1
        out.append(i)
        if len(out) >= k:
            break
    for i in ranked:
        if len(out) >= k:
            break
        if i not in out:
            out.append(i)
    return out


def _engine_names(cfg: dict, engines) -> str:
    ec = cfg.get("engines") or {}
    return ", ".join(ec.get(e, {}).get("name", e) for e in engines)


def _idea_block(cfg: dict, rules: Rules, rank: int, r: dict, siblings: list, first_cycle: bool,
                since: str = "last week") -> str:
    rc = cfg.get("report") or {}
    tag = {"gap": "GAP", "refresh": "REFRESH", "unknown": "CHECK"}.get(r["status"], r["status"].upper())
    lines = [f"<b>{rank}. {esc(r['title'])}</b> [{tag}]"]
    meta = f"{r['n']} questions on {esc(_engine_names(cfg, r['engines']))}"
    if first_cycle:
        meta += ". First week, no comparison yet"
    elif r["new"]:
        meta += f". <b>{r['new']} new since {esc(since)}</b>"
    else:
        meta += f". None new since {esc(since)}"
    lines.append(meta)
    qs = _sample_questions(r["items"], int(rc.get("questions_per_idea", 4)))
    lines.append("Typed: " + " | ".join(
        ("<b>NEW</b> " if q["new"] else "") + f"<i>{esc(q['text'])}</i>" for q in qs))
    facets = [f for f, _ in sorted(r["facets"].items(), key=lambda kv: (-kv[1], kv[0]))[:6]]
    if len(facets) >= 3:
        lines.append("Most asked about: " + esc(", ".join(facets)))
    if r["status"] == "unknown":
        lines.append("FairGambling: sitemap not reachable, not checked")
    elif r["guide"] is not None:
        g = r["guide"]
        age = ""
        if r["guide_age"] is not None:
            age = ", updated today" if r["guide_age"] <= 0 else f", updated {r['guide_age']} days ago"
        lines.append(f"FairGambling guide: <a href=\"{esc(g['url'])}\">{esc(slug_title(g['slug']))}</a>{age}")
        if r["reasons"]:
            lines.append("Refresh because: " + esc("; ".join(r["reasons"])))
    else:
        lines.append("FairGambling: no guide")
    if r["news"]:
        p = r["news"][0]
        lines.append(f"Own reporting to link: <a href=\"{esc(p['url'])}\">{esc(slug_title(p['slug'], 50))}</a>")
    if r["wiki"]:
        wk = r["wiki"]
        sign = "+" if wk["pct"] >= 0 else ""
        lines.append(f"Wikipedia views, {wk['days']} days: {_fmt_int(wk['last'])} ({sign}{wk['pct']}%)")
    if siblings:
        sib = ", ".join(f"{esc(rules.entity_name(s['entity']))} ({s['n']})" for s in siblings[:6])
        lines.append("Same pattern: " + sib)
    return "\n".join(lines)


def _refresh_block(cfg: dict, scored: list, since: str, first_cycle: bool) -> str:
    """One line per existing guide that the questions say is stale or incomplete."""
    rc = cfg.get("report") or {}
    refresh_days = int((cfg.get("fairgambling") or {}).get("refresh_after_days", 120))
    by_guide = {}
    for r in scored:
        if r["status"] != "refresh" or r["guide"] is None or r["intent"] == "other":
            continue
        g = by_guide.setdefault(r["guide"]["url"], {"guide": r["guide"], "age": r["guide_age"], "n": 0,
                                                    "fresh": 0, "brands": [], "detail": {}, "unread": False})
        g["n"] += r["n"]
        g["fresh"] += r["verdict"]["fresh"]
        g["unread"] = g["unread"] or r["verdict"]["unread"]
        for b in r["verdict"]["brands"]:
            if b not in g["brands"]:
                g["brands"].append(b)
        for d in r["verdict"]["detail"]:
            g["detail"][d] = g["detail"].get(d, 0) + r["n"]
    if not by_guide:
        return ""
    lines = ["<b>Guides to refresh</b>"]
    ranked = sorted(by_guide.values(), key=lambda g: (-g["n"], g["guide"]["url"]))
    for g in ranked[:int(rc.get("max_refresh_lines", 5))]:
        bits = [f"{g['n']} questions point at it"]
        if g["age"] is not None and g["age"] > refresh_days:
            bits.append(f"last updated {g['age']} days ago")
        if g["fresh"] and not first_cycle:
            bits.append(f"{g['fresh']} new since {since}")
        if g["brands"]:
            bits.append("never names " + ", ".join(g["brands"][:6]))
        if g["unread"]:
            bits.append("page could not be read, brand check skipped")
        detail = [d for d, _n in sorted(g["detail"].items(), key=lambda kv: (-kv[1], kv[0]))[:5]]
        if detail:
            bits.append("no mention found of " + ", ".join(detail))
        lines.append(f"<a href=\"{esc(g['guide']['url'])}\">{esc(slug_title(g['guide']['slug'], 50))}</a>: "
                     + esc("; ".join(bits)))
    return "\n".join(lines)


def _pack(blocks: list, limit: int = MAX_MSG) -> list:
    """Join blocks into as few messages as possible, each under the limit. Blocks are never split."""
    msgs, cur = [], ""
    for b in blocks:
        if len(b) > limit:
            b = b[:limit - 1]
            b = b[:b.rfind("\n")] if "\n" in b else b
        if cur and len(cur) + 2 + len(b) > limit:
            msgs.append(cur)
            cur = b
        else:
            cur = (cur + "\n\n" + b) if cur else b
    if cur:
        msgs.append(cur)
    return msgs


def build_messages(cfg: dict, rules: Rules, cyc: dict, scored: list, dropped: dict, pages: list,
                   errors: dict, first_cycle: bool, now: dt.datetime, last_done=None) -> list:
    prev = _parse_date(last_done)
    since = f"{prev.day} {prev:%b}" if prev else "last week"
    ideas, siblings = pick_ideas(cfg, rules, scored)
    total_q = sum(r["n"] for r in scored)
    total_new = sum(r["new"] for r in scored)
    guides = [p for p in pages if p["section"] in set((cfg.get("fairgambling") or {}).get("guide_sections") or [])]
    engines_used = sorted({e for r in scored for e in r["engines"]})
    head = [f"<b>Guide demand, week {esc(cyc['id'])}</b>"]
    line = (f"{_fmt_int(total_q)} player questions in {len(scored)} topics from "
            f"{esc(_engine_names(cfg, engines_used)) or 'no engine'}.")
    if not first_cycle:
        line += f" {_fmt_int(total_new)} new since {esc(since)}."
    line += (f" FairGambling has {len(guides)} guides." if pages
             else " FairGambling sitemap was not reachable, so guides were not checked.")
    head.append(line)
    if cyc.get("dead"):
        head.append("Partial week: " + esc(_engine_names(cfg, cyc["dead"]))
                    + " stopped answering and was skipped. Counts are lower than usual.")
    n_gap = sum(1 for r in ideas if r["status"] == "gap")
    n_ref = sum(1 for r in ideas if r["status"] == "refresh")
    head.append(f"{len(ideas)} ideas below: {n_gap} with no guide, {n_ref} where a guide needs a refresh.")
    blocks = ["\n".join(head)]
    for rank, r in enumerate(ideas, 1):
        blocks.append(_idea_block(cfg, rules, rank, r, siblings.get(r["id"], []), first_cycle, since))
    refresh = _refresh_block(cfg, scored, since, first_cycle)
    if refresh:
        blocks.append(refresh)
    tail = []
    if not first_cycle:
        idea_ids = {r["id"] for r in ideas}
        extra_new = []
        for r in scored:
            if r["id"] in idea_ids or r["intent"] == "other":
                continue
            extra_new += [i["text"] for i in r["items"] if i["new"]]
        if extra_new:
            tail.append(f"<b>Other new questions since {esc(since)}</b>\n" + " | ".join(
                f"<i>{esc(t)}</i>" for t in sorted(extra_new)[:10]))
    other = [r for r in scored if r["intent"] == "other" and r["n"] >= 4]
    if other:
        bits = []
        for r in other[:3]:
            fac = [f for f, _ in sorted(r["facets"].items(), key=lambda kv: (-kv[1], kv[0]))[:3]]
            bits.append(f"{esc(rules.entity_name(r['entity']))} ({r['n']}: {esc(', '.join(fac))})")
        tail.append("Not sorted into a topic yet: " + "; ".join(bits))
    noise_n = sum(dropped.values())
    noise_n -= dropped.get("seed_echo", 0)
    foot = f"Left out as noise: {_fmt_int(noise_n)} suggestions (bonus codes, logins, reviews, off topic)."
    errs = {k: v for k, v in errors.items() if v}
    if errs:
        foot += " Source errors: " + ", ".join(f"{esc(k)} {v}" for k, v in sorted(errs.items())) + "."
    tail.append(foot)
    blocks.append("\n".join(tail))
    texts = _pack(blocks)
    return [{"key": f"guide_demand:{cyc['id']}:{i + 1}", "kind": "report", "text": t}
            for i, t in enumerate(texts)]


# --------------------------------------------------------------------------------------------------
# CSV history (kept inside the state so a chart can be drawn later)
# --------------------------------------------------------------------------------------------------
CSV_FIELDS = ["cycle", "date", "cluster", "entity", "intent", "title", "questions", "new", "question_form",
              "engines", "score", "status", "fg_url", "wiki_views_28d", "wiki_change_pct", "top_facets", "refresh_reasons"]


def update_csv(state: dict, cyc: dict, scored: list, now: dt.datetime, keep_cycles: int) -> None:
    rows = []
    old = state.get("clusters_csv") or ""
    if old:
        rows = [r for r in csv.DictReader(io.StringIO(old)) if r.get("cycle") != cyc["id"]]
    for r in scored:
        fac = [f for f, _ in sorted(r["facets"].items(), key=lambda kv: (-kv[1], kv[0]))[:5]]
        rows.append({
            "cycle": cyc["id"], "date": now.date().isoformat(), "cluster": r["id"], "entity": r["entity"],
            "intent": r["intent"], "title": r["title"], "questions": r["n"], "new": r["new"],
            "question_form": r["questions"], "engines": "+".join(r["engines"]), "score": r["score"],
            "status": r["status"], "fg_url": r["guide"]["url"] if r["guide"] else "",
            "wiki_views_28d": r["wiki"]["last"] if r["wiki"] else "",
            "wiki_change_pct": r["wiki"]["pct"] if r["wiki"] else "", "top_facets": "; ".join(fac),
            "refresh_reasons": "; ".join(r["reasons"])})
    cycles = sorted({r["cycle"] for r in rows})
    if len(cycles) > keep_cycles:
        drop = set(cycles[:len(cycles) - keep_cycles])
        rows = [r for r in rows if r["cycle"] not in drop]
    buf = io.StringIO()
    wr = csv.DictWriter(buf, fieldnames=CSV_FIELDS, lineterminator="\n")
    wr.writeheader()
    for r in rows:
        wr.writerow({k: r.get(k, "") for k in CSV_FIELDS})
    state["clusters_csv"] = buf.getvalue()


def export_csv(state: dict, path: str) -> int:
    text = state.get("clusters_csv") or ""
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
    return max(0, text.count("\n") - 1)


# --------------------------------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------------------------------
def run(cfg: dict, state: dict, http, now: dt.datetime) -> list:
    """One call. Starts or continues the weekly cycle; returns messages when a cycle completes."""
    now = _aware(now)
    lim = cfg.get("limits") or {}
    sched = cfg.get("schedule") or {}
    state.setdefault("v", VERSION)
    state.setdefault("seen", {})
    state.setdefault("queried", {})
    state.setdefault("cycles_done", 0)
    state["last_run_stats"] = {"requests": 0, "errors": 0, "messages": 0}

    cyc = state.get("cycle")
    if not cyc:
        last = _parse_date(state.get("last_started"))
        gap_days = float(sched.get("min_days_between_runs", 6.5))
        if last and (now - last).total_seconds() < gap_days * 86400:
            return []
        if not enabled_engines(cfg) or not build_seeds(cfg):
            return []
        cyc = state["cycle"] = _start_cycle(cfg, now)
        state["last_started"] = now.isoformat()

    budget = int(lim.get("max_requests_per_run", 0) or 0)
    made = _crawl(cfg, cyc, http, budget)
    if cyc["pos"] >= len(cyc["queue"]) and cyc["phase"] == 1:
        _add_deep_phase(cfg, cyc)
        left = (budget - made) if budget else 0
        if not budget or left > 0:
            made += _crawl(cfg, cyc, http, left)
    state["last_run_stats"]["requests"] = made
    state["last_run_stats"]["errors"] = sum(cyc["errors"].values())
    if cyc["pos"] < len(cyc["queue"]):
        return []                                   # cycle continues on the next call

    msgs = _finalize(cfg, state, cyc, http, now)
    state["last_run_stats"]["messages"] = len(msgs)
    return msgs


def _finalize(cfg: dict, state: dict, cyc: dict, http, now: dt.datetime) -> list:
    rules = Rules(cfg)
    rc = cfg.get("report") or {}
    errors = dict(cyc["errors"])
    first_cycle = state.get("cycles_done", 0) == 0
    state["cycle"] = None

    if not cyc["found"]:
        # every engine failed: keep the memory untouched so next week's comparison stays honest
        state["last_run_stats"]["errors"] = sum(errors.values())
        state["last_error_cycle"] = cyc["id"]
        errs = ", ".join(f"{esc(k)} {v} errors" for k, v in sorted(errors.items())) or "no answers"
        return [{"key": f"guide_demand:{cyc['id']}:nodata", "kind": "report",
                 "text": f"<b>Guide demand, week {esc(cyc['id'])}</b>\nNo data this week. "
                         f"All suggest engines failed ({errs}). Nothing was changed. It will try again next week."}]

    pages = load_fg(cfg, state, http, errors)
    wiki = load_wiki(cfg, http, now, errors)
    merged = merge_found(rules, cyc["found"])
    clusters, dropped = build_clusters(cfg, rules, merged, state["seen"], state["queried"], first_cycle)

    # read the guides that match a topic, to see which brands and places they never mention
    fc = cfg.get("fairgambling") or {}
    guide_texts = {}
    if fc.get("fetch_guide_text") and pages:
        gsec = set(fc.get("guide_sections") or ["guides"])
        wanted = []
        for c in clusters.values():
            g, _exact, _news = match_fg(rules, c, pages, gsec)
            if g is not None and g["url"] not in wanted:
                wanted.append(g["url"])
        for url in wanted[:int(fc.get("max_guide_fetches", 12))]:
            try:
                resp = http.get(url, timeout=30,
                                headers={"User-Agent": (cfg.get("limits") or {}).get("user_agent", "")})
                if resp.status_code != 200:
                    raise RuntimeError(f"http {resp.status_code}")
                text = html_to_text(resp.text)
                if len(text) > 500:
                    guide_texts[url] = text
            except Exception:
                errors["fairgambling_guide"] = errors.get("fairgambling_guide", 0) + 1

    scored = score_clusters(cfg, rules, clusters, pages, wiki, guide_texts, now, bool(state.get("fg_fetched")))
    msgs = build_messages(cfg, rules, cyc, scored, dropped, pages, errors, first_cycle, now,
                          state.get("last_done"))

    # ---- memory ------------------------------------------------------------------------------
    today = now.date().isoformat()
    kept = {i["text"] for r in scored for i in r["items"]}
    for n in merged:
        rec = state["seen"].get(n)
        if rec:
            rec[1] = today
            rec[2] += 1
        else:
            state["seen"][n] = [today, today, 1]
    for qk in cyc["ok"]:
        state["queried"][qk] = cyc["id"]
    if len(state["queried"]) > 6000:
        state["queried"] = {k: v for k, v in state["queried"].items() if v == cyc["id"]}
    cutoff = (now - dt.timedelta(days=int(rc.get("prune_after_days", 180)))).date().isoformat()
    for n in [n for n, rec in state["seen"].items() if rec[1] < cutoff]:
        del state["seen"][n]
    update_csv(state, cyc, scored, now, int(rc.get("csv_keep_cycles", 52)))
    state["cycles_done"] = state.get("cycles_done", 0) + 1
    state["last_done"] = now.isoformat()
    state["last_cycle"] = {
        "id": cyc["id"], "requests": cyc["requests"], "errors": errors, "dead": cyc["dead"],
        "suggestions_raw": len(cyc["found"]), "questions": len(merged), "questions_kept": len(kept), "clusters": len(scored),
        "dropped": dropped, "deep_seeds": cyc.get("deep_seeds", []),
        "new": sum(r["new"] for r in scored)}
    state["last_run_stats"]["errors"] = sum(errors.values())

    if first_cycle and not (cfg.get("schedule") or {}).get("report_on_first_run"):
        n_seeds = len(build_seeds(cfg))
        guides = [p for p in pages if p["section"] in set(fc.get("guide_sections") or [])]
        text = (f"<b>Guide demand tracker is on</b>\nBaseline saved: {_fmt_int(len(kept))} player questions in "
                f"{len(scored)} topics, from {n_seeds} seed queries on "
                f"{esc(_engine_names(cfg, sorted({e for r in scored for e in r['engines']})))}. "
                f"Checked against {len(guides)} FairGambling guides. The first ranked list comes next week.")
        errs = {k: v for k, v in errors.items() if v}
        if errs:
            text += " Source errors: " + ", ".join(f"{esc(k)} {v}" for k, v in sorted(errs.items())) + "."
        return [{"key": f"guide_demand:{cyc['id']}:baseline", "kind": "report", "text": text}]
    return msgs


# --------------------------------------------------------------------------------------------------
# command line
# --------------------------------------------------------------------------------------------------
class _RequestsHTTP:
    def __init__(self):
        import requests
        self.s = requests.Session()

    def get(self, url, timeout=20, headers=None, params=None):
        return self.s.get(url, timeout=timeout, headers=headers, params=params)


def main(argv=None) -> int:
    import argparse
    import os
    import yaml

    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="Guide demand tracker")
    ap.add_argument("--dry", action="store_true", help="print the messages; state is not saved")
    ap.add_argument("--config", default=os.path.join(here, "config.yaml"))
    ap.add_argument("--state", default=os.path.join(here, "state.json"))
    ap.add_argument("--first-report", action="store_true", help="send the full report on the first cycle too")
    ap.add_argument("--csv", default="", help="also write the cluster history CSV to this path")
    args = ap.parse_args(argv)

    with open(args.config, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    state = {}
    if os.path.exists(args.state):
        with open(args.state, encoding="utf-8") as fh:
            state = json.load(fh)
    if args.first_report:
        cfg.setdefault("schedule", {})["report_on_first_run"] = True
    if args.dry:
        cfg.setdefault("limits", {})["max_requests_per_run"] = 0
    msgs = run(cfg, state, _RequestsHTTP(), dt.datetime.now(dt.timezone.utc))
    stats = state.get("last_run_stats", {})
    print(f"guide_demand: requests={stats.get('requests', 0)} errors={stats.get('errors', 0)} "
          f"messages={len(msgs)} cycle_open={bool(state.get('cycle'))}")
    if args.dry:
        for m in msgs:
            print(f"\n--- {m['kind']} {m['key']} ({len(m['text'])} chars) ---\n{m['text']}")
    else:
        with open(args.state, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)
    if args.csv:
        print(f"csv rows={export_csv(state, args.csv)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
