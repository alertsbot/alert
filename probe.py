"""Source probe: which feeds answer from the runner, how many items, how fresh. Prints labels and counts only."""
import re, sys, time, json, html, urllib.parse, datetime as dt
import requests
from email.utils import parsedate_to_datetime

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
S = requests.Session(); S.headers["User-Agent"] = UA
NOW = dt.datetime.now(dt.timezone.utc)


def get(url, **kw):
    kw.setdefault("timeout", 12)
    try:
        return S.get(url, **kw)
    except Exception as e:
        class R: status_code = type(e).__name__; text = ""; headers = {}
        return R()


def age(dates):
    best = None
    for d in dates:
        try:
            x = parsedate_to_datetime(d)
        except Exception:
            try:
                x = dt.datetime.fromisoformat(d.strip().replace("Z", "+00:00"))
            except Exception:
                continue
        if x.tzinfo is None:
            x = x.replace(tzinfo=dt.timezone.utc)
        if x <= NOW + dt.timedelta(hours=2) and (best is None or x > best):
            best = x
    return f"{(NOW - best).total_seconds() / 3600:.1f}h" if best else "?"


def feed(label, url, **kw):
    r = get(url, **kw)
    items = re.findall(r"<(?:item|entry)\b.*?</(?:item|entry)>", r.text or "", re.S)
    dates = re.findall(r"<(?:pubDate|updated|published|dc:date)>([^<]+)<", r.text or "")
    print(f"FEED {label}: {r.status_code} items={len(items)} newest={age(dates)}")
    return r


def page(label, url, pat="."):
    r = get(url)
    links = [h for h in re.findall(r'<a[^>]+href="([^"#]+)"', r.text or "") if re.search(pat, h, re.I)]
    print(f"PAGE {label}: {r.status_code} links={len(set(links))}")


print("== x handles")
first = True
for n in ("Stake StakeUS StakeNews Eddie EdCraven edcraven_ Shufflecom noahdummett Rollbitcom rollbit Roobet Rainbet BCGameOfficial gamdom "
          "Duelbits duel duelcasino Meta_Winners yeet goated goatedcom danawhite Polymarket shayne_coplan Kalshi mansourtarek_ tarekmansour "
          "CFTCgov GamRegGB KickStreaming zachxbt lookonchain PeckShieldAlert CertiKAlert tayvano_ SlowMist_Team Cyvers_ "
          "BetFury winna razed thrill gambacom 500casino solcasinoio cloudbet metaspins chipsgg BitcasinoIO sportsbetio "
          "AmericanGaming AGCO_ACJO ACMAdotgov Europol TheJusticeDept FBI NewYorkStateAG CuracaoGaming anjouangaming "
          "fairgambling adinross trainwreckstv stevewilldoit Drake xQc casinodaddy roshtein LoreAlerts GamblingLore tanzanite_xyz "
          "provablyfairorg DraftKings FanDuel PrizePicks UnderdogFantasy novig limitless_exchange MyriadMarkets predictit manifold").split():
    r = get(f"https://syndication.twitter.com/srv/timeline-profile/screen-name/{n}")
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text or "", re.S)
    cnt, new, shape = 0, "?", ""
    if m:
        try:
            d = json.loads(m.group(1))
            ents = d["props"]["pageProps"]["timeline"]["entries"]
            tw = [e["content"]["tweet"] for e in ents if e.get("type") == "tweet"]
            cnt = len(tw)
            new = age([t.get("created_at", "") for t in tw])
            if first and tw:
                first = False
                shape = " keys=" + ",".join(sorted(tw[0].keys())[:60]) + " | userkeys=" + ",".join(sorted((tw[0].get("user") or {}).keys())[:20])
        except Exception as e:
            shape = " parse=" + type(e).__name__
    print(f"X {n}: {r.status_code} tweets={cnt} newest={new}{shape}")
    time.sleep(0.7)

print("== bitcointalk routes")
feed("btt rss board83", "https://bitcointalk.org/index.php?type=rss;action=.xml;board=83;limit=50")
r = get("https://bitcointalk.org/index.php?board=83.0")
print("btt html:", r.status_code, len(re.findall(r'topic=(\d+)\.0">', r.text or "")), (r.text or "")[:60].replace("\n", " "))
for u in ["https://api.ninjastic.space/posts?board=83&limit=50", "https://api.ninjastic.space/posts?board=83&child_boards=true&limit=50&order=DESC"]:
    r = get(u)
    try:
        d = r.json()
        rows = d.get("data", {}).get("posts") or d.get("data") or []
        print("ninjastic:", r.status_code, len(rows), "keys=" + ",".join(sorted(rows[0].keys())) if rows else "", "newest=" + age([str(x.get("date")) for x in rows]))
    except Exception as e:
        print("ninjastic:", r.status_code, type(e).__name__, (r.text or "")[:100].replace("\n", " "))
r = get("https://loyce.club/archive/boards/83.html")
print("loyce:", r.status_code, len(r.text or ""))

print("== courts")
for q in ['"Sweepsteaks" OR "Stake.us" OR "Easygo" OR "Medium Rare N.V."', 'Kalshi OR KalshiEX', 'Polymarket OR Blockratize OR QCX', '"sweepstakes casino"', '"crypto casino" OR Roobet OR Rollbit OR "BC.Game"', '"VGW" OR "Chumba" OR "High 5 Games" OR "McLuck"', '"Crypto.com" "event contracts"', 'DraftKings OR FanDuel "prediction"']:
    r = feed("recap " + q[:28], "https://www.courtlistener.com/feed/search/?q=" + urllib.parse.quote(q) + "&type=r&order_by=dateFiled+desc")
    time.sleep(1)
m = re.search(r"<entry\b.*?</entry>", r.text or "", re.S)
print("  recap entry tags:", sorted(set(re.findall(r"<([a-zA-Z:]+)[ >]", m.group(0)))) if m else "none")
r = get("https://www.federalregister.gov/api/v1/documents.json?conditions%5Bterm%5D=%22prediction+market%22+%7C+%22event+contracts%22+%7C+%22sweepstakes%22+gaming&order=newest&per_page=20")
try:
    res = r.json()["results"]
    print("fedreg:", r.status_code, len(res), "keys=" + ",".join(sorted(res[0].keys())), "newest=" + age([x.get("publication_date", "") for x in res]))
except Exception as e:
    print("fedreg:", r.status_code, type(e).__name__)
feed("doj press gambling", "https://www.justice.gov/news/rss?type=press_release&m=1&search_api_fulltext=gambling")
feed("europol", "https://www.europol.europa.eu/cms/api/rss/news")
feed("bing title", "https://www.bing.com/news/search?q=" + urllib.parse.quote("Dana White buys Goated.com crypto casino") + "&format=RSS")
r = get("https://api.gdeltproject.org/api/v2/doc/doc?query=%22crypto%20casino%22&mode=artlist&maxrecords=20&timespan=180min&format=json")
print("gdelt:", r.status_code, (r.text or "")[:150].replace("\n", " "))

print("== pages (fixed patterns)")
for label, url, pat in [
    ("ukgc statements", "https://www.gamblingcommission.gov.uk/public-register/public-statements", "."),
    ("ukgc enforcement", "https://www.gamblingcommission.gov.uk/news/enforcement-action", "/news/enforcement-action/|/public-register/"),
    ("ukgc sanctions", "https://www.gamblingcommission.gov.uk/public-register/regulatory-actions", "/public-register/"),
    ("ksa news", "https://kansspelautoriteit.nl/nieuws/", "nieuws"),
    ("ksa en", "https://kansspelautoriteit.nl/english/news/", "news"),
    ("spelinspektionen", "https://www.spelinspektionen.se/press/nyhetsarkiv/", "/press/|nyhet"),
    ("spelinspektionen en", "https://www.spelinspektionen.se/en/press/", "press|news"),
    ("spillemyndigheden", "https://www.spillemyndigheden.dk/nyheder", "nyhed"),
    ("spillemyndigheden en", "https://www.spillemyndigheden.dk/en/news", "/en/news/"),
    ("anj", "https://anj.fr/", "actualit|communique|presse"),
    ("anj presse", "https://anj.fr/espace-presse", "."),
    ("curacao chronicle", "https://www.curacaochronicle.com/", "/post/"),
    ("cga news", "https://www.cga.cw/news", "/news/"),
    ("acma", "https://www.acma.gov.au/blocked-gambling-websites", "."),
    ("agco", "https://www.agco.ca/en/media-centre", "news|media"),
    ("igo", "https://igamingontario.ca/en/news", "/news/"),
    ("pagcor", "https://www.pagcor.ph/press/index.php", "press"),
    ("nevada", "https://www.gaming.nv.gov/", "news|press|notice"),
    ("mga enforcement", "https://www.mga.org.mt/enforcement-register/", "enforcement"),
    ("michigan mgcb", "https://www.michigan.gov/mgcb/news", "/mgcb/news/20"),
    ("arizona adg", "https://gaming.az.gov/news", "/news/"),
    ("ohio ccc", "https://casinocontrol.ohio.gov/about/news", "news"),
    ("illinois igb", "https://igb.illinois.gov/news.html", "."),
    ("maryland", "https://www.mdgaming.com/news/", "/20|press"),
    ("montana", "https://dojmt.gov/gaming/", "news|press"),
    ("tennessee swc", "https://www.tn.gov/swc/news.html", "/swc/news/"),
    ("washington wsgc", "https://www.wsgc.wa.gov/news", "/news/"),
    ("louisiana", "https://lgcb.dps.louisiana.gov/", "news|press|notice"),
    ("nysgc", "https://gaming.ny.gov/press-releases", "press|/20"),
    ("mass ag", "https://www.mass.gov/orgs/office-of-the-attorney-general/news", "/news/"),
    ("india ed", "https://enforcementdirectorate.gov.in/press-release", "."),
    ("brazil spa", "https://www.gov.br/fazenda/pt-br/composicao/orgaos/secretaria-de-premios-e-apostas/noticias", "noticias"),
    ("brazil spa2", "https://www.gov.br/fazenda/pt-br/assuntos/noticias", "/noticias/20"),
    ("isle of man", "https://www.gov.im/about-the-government/statutory-boards/gambling-supervision-commission/", "news|gambling"),
    ("gibraltar", "https://www.gibraltar.gov.gi/finance-gaming-and-regulations/remote-gambling", "."),
    ("serbia", "https://www.uis.gov.rs/", "vest|news"),
    ("asic", "https://www.asic.gov.au/newsroom/media-releases/", "media-release"),
    ("thai cib", "https://www.cib.go.th/news", "news"),
]:
    page(label, url, pat)
print("probe done")
