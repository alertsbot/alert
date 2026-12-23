"""One-off source probe: which feeds answer from the runner, how many items, how fresh. Prints labels and counts only."""
import re, sys, time, json, html, urllib.parse, datetime as dt
import requests
from email.utils import parsedate_to_datetime

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
S = requests.Session(); S.headers["User-Agent"] = UA
NOW = dt.datetime.now(dt.timezone.utc)


def get(url, **kw):
    kw.setdefault("timeout", 20)
    try:
        return S.get(url, **kw)
    except Exception as e:
        class R: status_code = type(e).__name__; text = ""; headers = {}
        return R()


def newest(dates):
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
        if best is None or x > best:
            best = x
    return f"{(NOW - best).total_seconds() / 3600:.1f}h" if best else "?"


def feed(label, url, **kw):
    r = get(url, **kw)
    items = re.findall(r"<(?:item|entry)\b.*?</(?:item|entry)>", r.text or "", re.S)
    dates = re.findall(r"<(?:pubDate|updated|published|dc:date)>([^<]+)<", r.text or "")
    print(f"FEED {label}: {r.status_code} items={len(items)} newest={newest(dates)} bytes={len(r.text or '')}")
    return r


def page(label, url, pat="."):
    r = get(url)
    links = [h for h in re.findall(r'<a[^>]+href="([^"#]+)"', r.text or "") if re.search(pat, h, re.I)]
    print(f"PAGE {label}: {r.status_code} links={len(set(links))} bytes={len(r.text or '')}")


def js(label, url, path, **kw):
    r = get(url, **kw)
    n = "?"
    try:
        d = r.json()
        for p in path:
            d = d[p]
        n = len(d)
    except Exception:
        pass
    print(f"JSON {label}: {r.status_code} n={n} bytes={len(r.text or '')}")
    return r


print("== bing markets")
for mkt, q in [("en-US", "crypto casino"), ("es-ES", "casino online ilegal"), ("es-MX", "apuestas ilegales"), ("pt-BR", "bets ilegais"),
               ("de-DE", "Online-Casino Razzia"), ("fr-FR", "casino en ligne illégal"), ("it-IT", "gioco illegale"), ("nl-NL", "Kansspelautoriteit"),
               ("tr-TR", "yasa dışı bahis"), ("pl-PL", "nielegalny hazard"), ("ja-JP", "オンラインカジノ 逮捕"), ("ko-KR", "온라인 카지노 검거"),
               ("sv-SE", "Spelinspektionen"), ("ru-RU", "онлайн-казино"), ("id-ID", "judi online"), ("th-TH", "พนันออนไลน์"),
               ("vi-VN", "cờ bạc online"), ("cs-CZ", "nelegální kasino"), ("en-IN", "betting app ED raid"), ("en-PH", "POGO arrested")]:
    feed(f"bing {mkt}", f"https://www.bing.com/news/search?q={urllib.parse.quote(q)}&format=RSS&qft=sortbydate%3d%221%22&setmkt={mkt}")
    time.sleep(0.5)
print("== bing burst 60")
ok = bad = 0
t0 = time.time()
for i in range(60):
    r = get(f"https://www.bing.com/news/search?q={urllib.parse.quote('casino ' + str(i))}&format=RSS&qft=sortbydate%3d%221%22&setmkt=en-US", timeout=12)
    if r.status_code == 200 and "<item>" in r.text:
        ok += 1
    else:
        bad += 1
    time.sleep(0.3)
print(f"BING burst: ok={ok} bad={bad} in {time.time() - t0:.0f}s")
r = get("https://www.bing.com/news/search?q=%22Five+1xBet+agents+arrested%22&format=RSS")
print("BING title lookup:", r.status_code, len(re.findall(r"<item>", r.text or "")))

print("== google paced 4s x 25")
ok = bad = 0
for i in range(25):
    r = get(f"https://news.google.com/rss/search?q={urllib.parse.quote('casino police ' + str(i) + ' when:2d')}&hl=en-US&gl=US&ceid=US:en", timeout=12)
    if r.status_code == 200:
        ok += 1
    else:
        bad += 1
        if bad == 1:
            print("GOOGLE first fail at", i, r.status_code)
    time.sleep(4)
print(f"GOOGLE paced: ok={ok} bad={bad}")

print("== gdelt paced 12s x 4")
for i, q in enumerate(['(Stake.com OR Roobet OR Rainbet)', '(Polymarket OR Kalshi)', '"crypto casino"', '("online casino" police)']):
    js(f"gdelt {i}", "https://api.gdeltproject.org/api/v2/doc/doc?query=" + urllib.parse.quote(q) + "&mode=artlist&maxrecords=50&timespan=180min&format=json&sort=datedesc", ["articles"])
    time.sleep(12)

print("== other news search")
feed("yahoo news", "https://news.search.yahoo.com/rss?p=crypto+casino")
feed("yandex? skip", "https://example.invalid/")
feed("brave? skip", "https://example.invalid/")

print("== x / twitter")
for n in ["stake", "edcraven", "Polymarket", "zachxbt"]:
    r = get(f"https://syndication.twitter.com/srv/timeline-profile/screen-name/{n}")
    ts = re.findall(r'"created_at":"([^"]+)"', r.text or "")
    print(f"X synd {n}: {r.status_code} tweets={len(ts)} newest={newest(ts)}")
    time.sleep(1)
for inst in ["nitter.net", "xcancel.com", "nitter.poast.org", "nitter.privacyredirect.com", "lightbrd.com", "nitter.tiekoetter.com", "nitter.space"]:
    feed(f"nitter {inst}", f"https://{inst}/stake/rss", timeout=12)
feed("rsshub x", "https://rsshub.app/twitter/user/stake", timeout=12)

print("== courts and filings")
feed("courtlistener feed opinions", "https://www.courtlistener.com/feed/search/?q=Kalshi")
feed("courtlistener feed recap", "https://www.courtlistener.com/feed/search/?q=Kalshi&type=r&order_by=dateFiled+desc")
r = js("courtlistener api recap", "https://www.courtlistener.com/api/rest/v4/search/?q=Kalshi&type=r&order_by=dateFiled%20desc", ["results"])
try:
    res = r.json()["results"]
    print("  CL newest filed:", sorted((x.get("dateFiled") or "") for x in res)[-1], "keys:", sorted(res[0].keys())[:40])
except Exception as e:
    print("  CL parse:", type(e).__name__, (r.text or "")[:200].replace("\n", " "))
r = js("courtlistener api recap docs", "https://www.courtlistener.com/api/rest/v4/search/?q=%22prediction+market%22&type=rd&order_by=entry_date_filed%20desc", ["results"])
js("federal register", "https://www.federalregister.gov/api/v1/documents.json?conditions%5Bterm%5D=%22event+contracts%22&order=newest&per_page=20", ["results"])
r = js("sec edgar fts", "https://efts.sec.gov/LATEST/search-index?q=%22prediction%20markets%22&dateRange=custom&startdt=" + (NOW - dt.timedelta(days=7)).strftime("%Y-%m-%d") + "&enddt=" + NOW.strftime("%Y-%m-%d"), ["hits", "hits"], headers={"User-Agent": "alertsbot radar (github.com/alertsbot/alert)"})
feed("sec press", "https://www.sec.gov/news/pressreleases.rss", headers={"User-Agent": "alertsbot radar (github.com/alertsbot/alert)"})
feed("cftc general", "https://www.cftc.gov/RSS/RSSGP/rssgp.xml")
feed("cftc enforcement", "https://www.cftc.gov/RSS/RSSENF/rssenf.xml")
feed("doj news", "https://www.justice.gov/news/rss")
feed("doj press", "https://www.justice.gov/news/rss?type=press_release&m=1")
feed("fbi press", "https://www.fbi.gov/feeds/national-press-releases/rss.xml")
feed("europol", "https://www.europol.europa.eu/cms/api/rss/news")
feed("interpol", "https://www.interpol.int/en/News-and-Events/News/rss")
feed("ofac", "https://ofac.treasury.gov/recent-actions/rss.xml")
feed("ftc", "https://www.ftc.gov/feeds/press-release.xml")

print("== regulators")
for label, url, pat in [
    ("ukgc news", "https://www.gamblingcommission.gov.uk/news/latest", "/news/article/"),
    ("ukgc statements", "https://www.gamblingcommission.gov.uk/public-register/public-statements", "/public-statement/detail/"),
    ("mga news", "https://www.mga.org.mt/news/", "mga.org.mt/.+"),
    ("mga enforcement", "https://www.mga.org.mt/enforcement-register/", "."),
    ("cga curacao", "https://www.cga.cw/", "news|notice|press"),
    ("cga news", "https://www.cga.cw/news", "."),
    ("kahnawake", "https://www.gamingcommission.ca/news/", "news|press"),
    ("iom gsc", "https://www.gov.im/categories/business-and-industries/gambling-and-e-gaming/", "."),
    ("agco news", "https://www.agco.ca/en/news", "/news/"),
    ("igo operators", "https://igamingontario.ca/en/player/regulated-igaming-market", "."),
    ("ksa news", "https://kansspelautoriteit.nl/nieuws/", "/nieuws/.+"),
    ("spelinspektionen", "https://spelinspektionen.se/press/nyhetsarkiv", "nyhetsarkiv/.+"),
    ("spillemyndigheden", "https://www.spillemyndigheden.dk/nyheder", "/nyheder/.+"),
    ("lotteritilsynet", "https://lottstift.no/aktuelt/", "/aktuelt/.+|/nyheter/.+"),
    ("ggl germany", "https://www.gluecksspiel-behoerde.de/de/news", "/news/.+|aktuelles"),
    ("anj france", "https://anj.fr/actualites", "/actualites/.+|communique"),
    ("dgoj spain", "https://www.ordenacionjuego.es/novedades", "novedades/.+|noticia"),
    ("adm italy", "https://www.adm.gov.it/portale/monopoli/giochi", "."),
    ("srij portugal", "https://www.srij.turismodeportugal.pt/pt/noticias", "noticia"),
    ("acma blocked", "https://www.acma.gov.au/blocked-gambling-websites", "."),
    ("acma media", "https://www.acma.gov.au/media-releases", "/articles/|media-release"),
    ("austrac", "https://www.austrac.gov.au/news-and-media/media-release", "/media-release/|/news-and-media/"),
    ("pagcor", "https://www.pagcor.ph/press/news.php", "press|news"),
    ("nj dge", "https://www.njoag.gov/about/divisions-and-offices/division-of-gaming-enforcement-home/", "."),
    ("mgcb michigan", "https://www.michigan.gov/mgcb/news", "/mgcb/news/"),
    ("ny ag", "https://ag.ny.gov/press-releases", "/press-release/"),
    ("ca ag", "https://oag.ca.gov/news", "/news/press-releases/"),
    ("nevada gcb", "https://www.gaming.nv.gov/about-us/news-and-press-releases/", "."),
    ("cftc press", "https://www.cftc.gov/PressRoom/PressReleases", "/PressRoom/PressReleases/"),
    ("cftc filings", "https://www.cftc.gov/IndustryOversight/IndustryFilings/TradingOrganizationProducts", "."),
    ("anjouan news", "https://anjouangaming.com/news/", "."),
    ("curacao chronicle", "https://www.curacaochronicle.com/", "gaming|casino|gambling"),
    ("bitcointalk scam", "https://bitcointalk.org/index.php?board=83.0", "topic="),
]:
    page(label, url, pat)
for label, url in [("mga rss", "https://www.mga.org.mt/feed/"), ("ukgc rss", "https://www.gamblingcommission.gov.uk/rss/news"), ("ksa rss", "https://kansspelautoriteit.nl/rss/nieuws/"),
                   ("agco rss", "https://www.agco.ca/en/rss.xml"), ("acma rss", "https://www.acma.gov.au/rss.xml"), ("reddit", "https://www.reddit.com/r/gambling/new/.rss"),
                   ("reddit old", "https://old.reddit.com/r/stakeus/new/.rss"), ("anjouan rss", "https://anjouangaming.com/feed/"), ("kick? none", "https://example.invalid")]:
    feed(label, url)

print("== on-chain helpers")
for i in range(6):
    r = get("https://eth.blockscout.com/api/v2/addresses/0x974CaA59e49682CdA0AD2bbe82983419A2ECC400")
    print("blockscout paced", i, r.status_code, (r.headers.get("retry-after") or ""), (r.text or "")[:80].replace("\n", " ") if r.status_code != 200 else "")
    time.sleep(1.5)
r = get("https://cert.cga.cw/token?id=5")
print("curacao cert:", r.status_code, len(r.text or ""))
r = get("https://www.cga.cw/")
print("cga home:", r.status_code, len(r.text or ""))
for name, u in [("llama eth", "https://eth.llamarpc.com"), ("publicnode eth", "https://ethereum-rpc.publicnode.com"), ("cloudflare eth", "https://cloudflare-eth.com")]:
    try:
        rr = S.post(u, json=[{"jsonrpc": "2.0", "id": i, "method": "eth_getBalance", "params": ["0x974CaA59e49682CdA0AD2bbe82983419A2ECC400", "latest"]} for i in range(50)], timeout=15)
        print("rpc batch50", name, rr.status_code, len(rr.json()) if rr.status_code == 200 else rr.text[:80])
    except Exception as e:
        print("rpc batch50", name, type(e).__name__)
print("probe done")
