"""Source probe 2: public regulator page link samples and court search timing. Counts and public titles only."""
import datetime as dt
import re
import time
import urllib.parse

import radar

http = radar.Http()
T = radar.now()
for name, url in [("UKGC statements", "https://www.gamblingcommission.gov.uk/public-register/public-statements"),
                  ("UKGC actions", "https://www.gamblingcommission.gov.uk/public-register/regulatory-actions"),
                  ("UKGC statements full", "https://www.gamblingcommission.gov.uk/public-register/public-statements/full"),
                  ("UKGC actions full", "https://www.gamblingcommission.gov.uk/public-register/regulatory-actions/full"),
                  ("OFAC", "https://ofac.treasury.gov/recent-actions"),
                  ("CGA", "https://www.cga.cw/news"),
                  ("DGOJ", "https://www.ordenacionjuego.es/novedades"),
                  ("GGL", "https://www.gluecksspiel-behoerde.de/de/news"),
                  ("KSA", "https://kansspelautoriteit.nl/nieuws/"),
                  ("Brazil", "https://www.gov.br/fazenda/pt-br/assuntos/noticias"),
                  ("Chronicle", "https://www.curacaochronicle.com/"),
                  ("CFTC filings", "https://www.cftc.gov/IndustryOversight/IndustryFilings/TradingOrganizationProducts")]:
    try:
        r = http.get(url, timeout=20)
        links = radar.page_links({"url": url, "link_pattern": "."}, r.text) if r.ok else []
        print(f"== {name} {r.status_code} {len(links)} links, {len(r.text)} bytes")
        paths = {}
        for l, t in links:
            u = urllib.parse.urlparse(l)
            k = u.netloc.replace("www.", "")[:22] + "/" + "/".join(u.path.strip("/").split("/")[:2])
            paths.setdefault(k, []).append(t[:45])
        for k, v in sorted(paths.items(), key=lambda kv: -len(kv[1]))[:7]:
            print(f"   {len(v):3d} {k[:60]} | {v[0]}")
    except Exception as e:
        print(f"== {name} {type(e).__name__}")

print("--- recap timing")
after = (T - dt.timedelta(days=30)).strftime("%m/%d/%Y")
base = "https://www.courtlistener.com/feed/search/?type=r&order_by=dateFiled+desc&q="
for q, extra, to in [("Roobet", "", 90), ("Roobet", "&filed_after=" + urllib.parse.quote(after), 60),
                     ('"sweepstakes casino"', "&filed_after=" + urllib.parse.quote(after), 60),
                     ('"Stake.us"', "", 90), ("Sweepsteaks", "&filed_after=" + urllib.parse.quote(after), 60),
                     ("caseName:Roobet", "", 45), ('caseName:"VGW"', "", 45), ("party:Sweepsteaks", "", 45),
                     ("Easygo", "", 90)]:
    t0 = time.time()
    try:
        r = http.get(base + urllib.parse.quote(q) + extra, retry=False, timeout=to)
        items = radar.parse_feed(r.text) if r.ok else []
        ds = [d for d in (radar.parse_any_date(i["date"]) for i in items) if d]
        print(f"RECAP {r.status_code} {len(items):3d} newest {(T - max(ds)).days if ds else '?'}d {time.time() - t0:5.1f}s | {q} {extra[:14]}")
    except Exception as e:
        print(f"RECAP {type(e).__name__} {time.time() - t0:5.1f}s | {q} {extra[:14]}")
