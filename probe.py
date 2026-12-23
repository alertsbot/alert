"""Source probe: checks from a GitHub server that every source in config.yaml answers. Counts and public page titles only."""
import datetime as dt
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import yaml

import radar

cfg = yaml.safe_load(open("config.yaml", encoding="utf-8"))
http = radar.Http()
T = radar.now()


def page(p):
    t0 = time.time()
    try:
        r = http.get(p["url"], timeout=15)
        links = radar.page_links(p, r.text) if r.ok else []
        return f"PAGE {r.status_code} {len(links):4d} links {time.time() - t0:4.1f}s | {p['name']} | " + " ; ".join(t[:50] for _, t in links[:2])
    except Exception as e:
        return f"PAGE {type(e).__name__} | {p['name']}"


with ThreadPoolExecutor(6) as ex:
    for line in ex.map(page, cfg["pages"]["list"]):
        print(line)

print("--- courts")
for q in cfg["courts"]["recap"]:
    t0 = time.time()
    try:
        r = http.get("https://www.courtlistener.com/feed/search/?q=" + urllib.parse.quote(q) + "&type=r&order_by=dateFiled+desc", retry=False, timeout=30)
        items = radar.parse_feed(r.text) if r.ok else []
        ds = [radar.parse_any_date(i["date"]) for i in items]
        new = max([d for d in ds if d], default=None)
        print(f"RECAP {r.status_code} {len(items):3d} items newest {(T - new).days if new else '?'}d {time.time() - t0:4.1f}s | {q}")
    except Exception as e:
        print(f"RECAP {type(e).__name__} {time.time() - t0:4.1f}s | {q}")
for term in cfg["courts"]["federal_register"]:
    try:
        res = http.json("https://www.federalregister.gov/api/v1/documents.json?conditions%5Bterm%5D=" + urllib.parse.quote(term) + "&order=newest&per_page=20", timeout=15).get("results") or []
        print(f"FEDREG {len(res):3d} newest {res[0].get('publication_date') if res else '?'} | {term}")
    except Exception as e:
        print(f"FEDREG {type(e).__name__} | {term}")

print("--- bing solo names")
for name in cfg["news"]["solo_names"]:
    try:
        items = radar.bing_news(http, name)
        print(f"BING {len(items):3d} | {name}")
    except Exception as e:
        print(f"BING {type(e).__name__}: {str(e)[:40]} | {name}")
    time.sleep(0.3)

print("--- x")
for a in cfg["x_accounts"]["list"]:
    try:
        posts = radar.x_timeline(http, a["name"])
        new = max([p["date"] for p in posts if p["date"]], default=None)
        print(f"X {len(posts):3d} posts newest {round((T - new).total_seconds() / 3600, 1) if new else '?'}h | {a['name']}")
    except Exception as e:
        print(f"X {type(e).__name__}: {str(e)[:40]} | {a['name']}")
        if "rate limited" in str(e):
            break
    time.sleep(0.7)

print("--- forum")
for b in (cfg.get("forum", {}) or {}).get("boards", [])[:6]:
    bid = b["id"] if isinstance(b, dict) else b
    try:
        print(f"NINJASTIC {len(radar.ninjastic_topics(http, bid)):3d} new threads | board {bid}")
    except Exception as e:
        print(f"NINJASTIC {type(e).__name__} | board {bid}")

print("--- feeds")
for u in ["https://www.justice.gov/news/rss?type=press_release&m=1", "https://www.europol.europa.eu/cms/api/rss/news",
          "https://www.cftc.gov/RSS/RSSENF/rssenf.xml", "https://www.cftc.gov/RSS/RSSGP/rssgp.xml"]:
    try:
        r = http.get(u, timeout=15)
        items = radar.parse_feed(r.text) if r.ok else []
        ds = [d for d in (radar.parse_any_date(i["date"]) for i in items) if d]
        print(f"FEED {r.status_code} {len(items):3d} newest {round((T - max(ds)).total_seconds() / 3600) if ds else '?'}h | {u[:60]}")
    except Exception as e:
        print(f"FEED {type(e).__name__} | {u[:60]}")

print("--- chain node")
try:
    res = radar.wallets_usd_rpc(http, "eth", ["0xd8da6bf26964af9d7eed9e03e53415d37aa96045"], radar.eth_price(http))
    print("RPC ok" if res else "RPC no answer")
except Exception as e:
    print(f"RPC {type(e).__name__}")
