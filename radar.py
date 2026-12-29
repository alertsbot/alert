#!/usr/bin/env python3
"""Casino radar: rule-based early warning for casino stories. No AI calls.

Every run (every 30 min on GitHub Actions) does, in parallel and inside a time budget:
  forum      BitcoinTalk scam + gambling boards, new threads naming casinos
  freezes    USDT/USDC freeze batches across chains (Stablescan)
  tokens     casino token crashes (GeckoTerminal)
  wallets    casino hot wallets, bankrolls and parked hack money (Blockscout, TronGrid)
  sites      priority casinos every run, plus every domain on the Anjouan and Curacao
             registers in rotation; outages grouped by licence (Betmode pattern)
  news       local-language Google News, brand and generic queries, in rotation
  registers  Anjouan register diff (new / removed licences and domains, mirror
             brands under a new company) and Curacao certificate crawl
  pages      regulator enforcement pages: new links
Alerts go to Telegram. Low-priority items go into a morning digest.
"""
import argparse
import datetime as dt
import hashlib
import email.utils
import html
import json
import math
import os
import re
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime

import requests
import yaml

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
TIMEOUT = 7
HIGH, LOW = "HIGH", "LOW"
LOCK = threading.Lock()

BLOCKSCOUT = {
    "eth": "https://eth.blockscout.com",
    "base": "https://base.blockscout.com",
    "arbitrum": "https://arbitrum.blockscout.com",
    "optimism": "https://optimism.blockscout.com",
    "etherlink": "https://explorer.etherlink.com",
    "gnosis": "https://gnosis.blockscout.com",
}
STABLES = {"USDT", "USDC", "DAI", "USDE", "PYUSD", "USDS", "USDSM", "FDUSD", "USD1", "USDT0", "TUSD"}
TRON_USDT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
WTRX = "TNUC9Qb1rRpS5CbWLmNMxXBjyFoydXjWFR"


# ---------------------------------------------------------------- basics
def now():
    return dt.datetime.now(dt.timezone.utc)


def iso(t):
    if t.tzinfo is not None:
        t = t.astimezone(dt.timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def due(st, key, t, minutes):
    """True if a periodic job is due; records the run time."""
    last = st.get(key)
    if last and t - parse_iso(last) < dt.timedelta(minutes=minutes):
        return False
    st[key] = iso(t)
    return True


def norm_domain(d):
    d = d.strip().lower()
    d = re.sub(r"^https?://", "", d).split("/")[0]
    return d[4:] if d.startswith("www.") else d


def warming(st, t, minutes=20):
    """True for the first minutes after the memory format changed: during that time only items with a
    date from the last 3 hours raise alerts, so nothing old comes back as new while the lists refill."""
    if st.get("v") != 2:
        st["v"] = 2
        if st.get("seen"):
            st["warm_until"] = iso(t + dt.timedelta(minutes=minutes))
    w = st.get("warm_until")
    if w and t < parse_iso(w):
        return True
    st.pop("warm_until", None)
    return False


class Seen:
    """Keys already handled, oldest first. A key that shows up again moves to the back, so the keys
    dropped when the list is full are always the ones not seen for the longest time. (The old code
    kept a plain set and cut it at random, so items still sitting in a feed came back as new.)"""

    def __init__(self, items=()):
        self.d = dict.fromkeys(items or ())

    def __contains__(self, k):
        if k in self.d:
            self.d[k] = self.d.pop(k)
            return True
        return False

    def add(self, k):
        self.d.pop(k, None)
        self.d[k] = None

    def __bool__(self):
        return bool(self.d)

    def __len__(self):
        return len(self.d)

    def tail(self, n=None):
        ks = list(self.d)
        return ks[-n:] if n else ks


def rotate(items, st, key, n):
    """Return the next n items from a list, wrapping around, and move the cursor."""
    if not items:
        return []
    i = st.get(key, 0) % len(items)
    out = (items[i:] + items[:i])[:n]
    st[key] = (i + len(out)) % len(items)
    return out


class Budget:
    def __init__(self, seconds):
        self.end = time.time() + seconds

    def left(self):
        return self.end - time.time()

    def ok(self, need=0):
        return self.left() > need


class Resting(Exception):
    """The host refused this server several times in a row and is being left alone for a few hours."""

    def __str__(self):
        return "is resting (" + " ".join(str(a) for a in self.args) + ")"


class Http:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA
        a = requests.adapters.HTTPAdapter(pool_connections=64, pool_maxsize=64, max_retries=0)
        self.s.mount("https://", a)
        self.s.mount("http://", a)
        # Chain nodes get connections of their own. In the shared pool the site check (96 threads) pushes them
        # out all the time, and every request to a node then pays for a new secure connection.
        self.r = requests.Session()
        self.r.headers["User-Agent"] = UA
        self.r.mount("https://", requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=32, max_retries=0))

    HOST_LIMIT = {"blockscout.com": 3, "explorer.etherlink.com": 2, "api.etherscan.io": 4, "apilist.tronscanapi.com": 3,
                  "api.trongrid.io": 4, "api.gdeltproject.org": 1}
    _sems, _sem_lock = {}, threading.Lock()
    # Hosts that turn cloud servers away with a bot check. After 5 refusals in a row the host is left
    # alone for 6 hours (remembered between runs) instead of burning 40 seconds of every cycle on it.
    BREAKER = ("blockscout.com", "cert.cga.cw", "reddit.com")
    REST_HOURS = 6

    def resting(self, url_or_host):
        host = urllib.parse.urlparse(url_or_host).netloc or url_or_host
        key = next((h for h in self.BREAKER if host == h or host.endswith("." + h)), None)
        return key if key and time.time() < getattr(self, "rest", {}).get(key, 0) else None

    def _note(self, url, status):
        host = urllib.parse.urlparse(url).netloc
        key = next((h for h in self.BREAKER if host == h or host.endswith("." + h)), None)
        if not key:
            return
        with self._sem_lock:
            self.__dict__.setdefault("rest", {})
            st = self.__dict__.setdefault("strikes", {})
            if status in (403, 429, 0) or status >= 500:
                st[key] = st.get(key, 0) + 1
                if st[key] >= 5:
                    self.rest[key] = time.time() + self.REST_HOURS * 3600
            elif status < 400:
                st[key] = 0
                self.rest.pop(key, None)

    def _sem(self, url):
        host = urllib.parse.urlparse(url).netloc
        key = next((h for h in self.HOST_LIMIT if host == h or host.endswith("." + h)), None)
        if not key:
            return None
        with self._sem_lock:
            if key not in self._sems:
                self._sems[key] = threading.Semaphore(self.HOST_LIMIT[key])
            return self._sems[key]

    def get(self, url, retry=True, **kw):
        """GET with a per-host limit on parallel requests for APIs that throttle, and one polite
        retry after a 429 or 503 (waiting for Retry-After, at most 4 seconds)."""
        kw.setdefault("timeout", TIMEOUT)
        if self.resting(url):
            raise Resting(urllib.parse.urlparse(url).netloc)
        sem = self._sem(url)
        for attempt in range(2 if retry else 1):
            try:
                if sem:
                    with sem:
                        r = self.s.get(url, **kw)
                else:
                    r = self.s.get(url, **kw)
            except requests.RequestException:
                self._note(url, 0)
                raise
            self._note(url, r.status_code)
            if r.status_code not in (429, 503) or not retry or attempt:
                return r
            try:
                wait = min(4.0, float(r.headers.get("Retry-After", 1.5)))
            except ValueError:
                wait = 1.5
            time.sleep(wait)
        return r

    def json(self, url, **kw):
        r = self.get(url, **kw)
        r.raise_for_status()
        return r.json()

    def post(self, url, **kw):
        kw.setdefault("timeout", TIMEOUT)
        return self.s.post(url, **kw)

    def rpc_post(self, url, **kw):
        kw.setdefault("timeout", TIMEOUT)
        return self.r.post(url, **kw)

    def snippet(self, url, limit=60000):
        """GET a page but read at most `limit` bytes (cheap site checks)."""
        r = self.s.get(url, timeout=TIMEOUT, stream=True, allow_redirects=True)
        chunks, size = [], 0
        try:
            for c in r.iter_content(8192):
                chunks.append(c)
                size += len(c)
                if size >= limit:
                    break
        finally:
            r.close()
        enc = r.encoding or "utf-8"
        r._snip = b"".join(chunks).decode(enc, "replace")
        return r


class Alert:
    def __init__(self, level, check, key, text):
        self.level, self.check, self.key, self.text = level, check, key, text

    def __repr__(self):
        return f"[{self.level}] {self.check}: {self.text}"


QUIET = os.environ.get("RADAR_QUIET") == "1"
DEADLINE = [time.time() + float(os.environ.get("RADAR_DEADLINE_S", "250"))]  # no new AI calls after this
HARD_STOP = [time.time() + float(os.environ.get("RADAR_KILL_S", "272"))]  # the job stops the cycle soon after this


def time_left(most):
    """Seconds a network call may still take so the cycle ends, and saves, before the job stops it."""
    left = HARD_STOP[0] - time.time() - 10
    if left < 5:
        raise TimeoutError("cycle out of time")
    return min(most, left)
ERRORS = {}


def log(*a):
    """In quiet mode (public repo) only error counts are printed, never names,
    addresses or alert text."""
    msg = re.sub(r"(apikey|api_key|key|token)=[^&\s]+", r"\1=...", " ".join(str(x) for x in a))
    if "Resting" in msg or "is resting" in msg:
        with LOCK:
            ERRORS["resting:" + msg.split(":")[0].split(" ")[0]] = 1
        return
    if QUIET:
        k = msg.split(":")[0].split(" ")[0]
        m = re.search(r"\b([45]\d\d) (?:Client|Server) Error|(Timeout|ConnectionError|SSLError|JSONDecodeError|ChunkedEncodingError|rate limited|cut off|no tool answer)", msg)
        if m and k not in ("newslimit",):
            k += "/" + (m.group(1) or m.group(2).replace(" ", "_"))
        with LOCK:
            ERRORS[k] = ERRORS.get(k, 0) + 1
    else:
        print(msg, file=sys.stderr)


# ---------------------------------------------------------------- tokens
def check_tokens(cfg, state, http, t, budget=None):
    alerts = []
    rules = cfg.get("token_rules", {})
    drop6, drop24 = rules.get("drop_6h_pct", 20), rules.get("drop_24h_pct", 25)
    st = state.setdefault("tokens", {})
    by_net = {}
    for tok in cfg.get("tokens", []):
        by_net.setdefault(tok["network"], []).append(tok)
    for net, toks in by_net.items():
        for i in range(0, len(toks), 30):
            part = toks[i:i + 30]
            try:
                data = http.json(f"https://api.geckoterminal.com/api/v2/networks/{net}/pools/multi/"
                                 + ",".join(x["pool"] for x in part))["data"]
            except Exception as e:
                log(f"tokens {net}: {e}")
                continue
            found = {d["attributes"]["address"].lower(): d["attributes"] for d in data}
            for tok in part:
                a = found.get(tok["pool"].lower())
                if not a:
                    continue
                ch = a.get("price_change_percentage") or {}
                h6, h24 = float(ch.get("h6") or 0), float(ch.get("h24") or 0)
                price = a.get("base_token_price_usd")
                last = st.get(tok["name"], {})
                rec = {"price": price, "h24": h24, "at": iso(t)}
                if last.get("alerted"):
                    rec["alerted"] = last["alerted"]
                st[tok["name"]] = rec
                if h6 <= -drop6 or h24 <= -drop24:
                    if last.get("alerted") and t - parse_iso(last["alerted"]) < dt.timedelta(hours=12):
                        continue
                    rec["alerted"] = iso(t)
                    alerts.append(Alert(HIGH, "token", f"tok:{tok['name']}:{t:%Y%m%d%H}",
                        f"TOKEN CRASH: {tok['name']} down {h6:.0f}% in 6h, {h24:.0f}% in 24h "
                        f"(price ${float(price):.3g}). https://www.geckoterminal.com/{net}/pools/{tok['pool']}"))
    return alerts


# ---------------------------------------------------------------- wallets
# Main stablecoin contracts, counted even when the explorer leaves out holder counts
KNOWN_STABLES = {
    "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", "0xdac17f958d2ee523a2206206994597c13d831ec7",
    "0x6b175474e89094c44da98b954eedeac495271d0f", "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
    "0xaf88d065e77c8cc2239327c5edb3a432268e5831", "0xfd086bc7cd5c481dcc9c85ebe478a1c0b69fcbb9",
    "0x0b2c639c533813f4aa9d7837caf62653d097ff85", "0x94b008aa00579c1307b0ef2c499ad98a8ce58e58",
}


def wallet_usd_blockscout(http, chain, address):
    base = BLOCKSCOUT[chain]
    info = http.json(f"{base}/api/v2/addresses/{address}")
    rate = float(info.get("exchange_rate") or 0)
    if not rate and float(info.get("coin_balance") or 0) > 1e17:
        raise ValueError("explorer gave no native price")  # a bad read, not a drop
    native = float(info.get("coin_balance") or 0) / 1e18 * rate
    total, parts = native, ({"native": native} if native > 1 else {})
    for b in http.json(f"{base}/api/v2/addresses/{address}/token-balances"):
        tok = b.get("token") or {}
        sym = (tok.get("symbol") or "").upper()
        dec = int(tok.get("decimals") or 18)
        amt = float(b.get("value") or 0) / 10 ** dec
        holders = int(tok.get("holders_count") or tok.get("holders") or 0)
        if (tok.get("address_hash") or tok.get("address") or "").lower() in KNOWN_STABLES:
            usd = amt
        elif sym in STABLES and holders > 1000:
            usd = amt
        elif tok.get("exchange_rate") and holders > 1000:
            usd = amt * float(tok["exchange_rate"])
        else:
            continue  # unpriced, spam or fake token
        if usd > 1:
            parts[sym] = parts.get(sym, 0) + usd
            total += usd
    return total, parts


def outflow_usd_blockscout(http, chain, address, since, pages=6):
    """USD that really left the wallet since `since`, from its outgoing transfers.
    Used to confirm a balance drop before calling it a drain."""
    base, total = BLOCKSCOUT[chain], 0.0
    url = f"{base}/api/v2/addresses/{address}/token-transfers?filter=from"
    for _ in range(pages):
        d = http.json(url)
        old = False
        for i in d.get("items") or []:
            if parse_iso(i["timestamp"]) < since:
                old = True
                break
            tok = i.get("token") or {}
            tot = i.get("total") or {}
            amt = float(tot.get("value") or 0) / 10 ** int(tot.get("decimals") or tok.get("decimals") or 18)
            if (tok.get("address_hash") or tok.get("address") or "").lower() in KNOWN_STABLES:
                total += amt
            elif tok.get("exchange_rate") and int(tok.get("holders_count") or tok.get("holders") or 0) > 1000:
                total += amt * float(tok["exchange_rate"])
        nxt = d.get("next_page_params")
        if old or not nxt:
            break
        url = f"{base}/api/v2/addresses/{address}/token-transfers?filter=from&" + "&".join(f"{k}={v}" for k, v in nxt.items())
    info = http.json(f"{base}/api/v2/addresses/{address}")
    rate = float(info.get("exchange_rate") or 0)
    d = http.json(f"{base}/api/v2/addresses/{address}/transactions?filter=from")
    for i in d.get("items") or []:
        if i.get("timestamp") and parse_iso(i["timestamp"]) >= since:
            total += float(i.get("value") or 0) / 1e18 * rate
    return total


def wallet_usd_tron(http, address, trx_usd):
    d = (http.json(f"https://api.trongrid.io/v1/accounts/{address}").get("data") or [{}])
    d = d[0] if d else {}
    trx = float(d.get("balance") or 0) / 1e6
    usdt = 0.0
    for x in d.get("trc20") or []:
        if TRON_USDT in x:
            usdt = float(x[TRON_USDT]) / 1e6
    parts = {"TRX": trx * trx_usd, "USDT": usdt}
    return parts["TRX"] + usdt, {k: v for k, v in parts.items() if v > 1}


def trx_price(http):
    try:
        d = http.json(f"https://api.geckoterminal.com/api/v2/simple/networks/tron/token_price/{WTRX}")
        return float(list(d["data"]["attributes"]["token_prices"].values())[0])
    except Exception:
        return 0.0


def merge_private(cfg):
    """Private watchlists come from GitHub secrets so a public repo never shows them.
    RADAR_PRIVATE_YAML: YAML whose lists are added to the config's lists.
    RADAR_WALLETS_CSV: extra lines in wallets.csv format."""
    raw = os.environ.get("RADAR_PRIVATE_YAML")
    if raw:
        try:
            extra = yaml.safe_load(raw) or {}
        except Exception:
            log("private: unreadable RADAR_PRIVATE_YAML")
            extra = {}

        def merge(a, b):
            for k, v in b.items():
                if isinstance(v, list) and isinstance(a.get(k), list):
                    a[k] = a[k] + v
                elif isinstance(v, dict) and isinstance(a.get(k), dict):
                    merge(a[k], v)
                else:
                    a[k] = v
        merge(cfg, extra)
    cfg["_wallets_csv_extra"] = os.environ.get("RADAR_WALLETS_CSV", "")
    return cfg


# Bridges, routers and swap contracts move money for thousands of users all day. They are never a
# casino's or an attacker's wallet, so they are never watched, even if a list says so by mistake.
INFRA = {
    "0x4cd00e387622c35bddb9b4c962c136462338bc31",  # Relay: RelayDepository (the "bc31" in the Betfin trail)
    "0x6aa981bff95edfea36bdae98c26b274ffcafe8d3",  # Rubic: RubicMultiProxy
    "0x3335733c454805df6a77f825f266e136fb4a3333",  # Rubic: ERC20Proxy
}
INFRA_NAME_RE = re.compile(r"depository|router|settler|proxy|bridge|relay|rubic|uniswap|pool ?manager|aggregator|exchange proxy", re.I)


def is_infra(address, name=""):
    return address.lower() in INFRA or bool(INFRA_NAME_RE.search(name or "") and not re.search(r"casino|bankroll|hot wallet|cold wallet|treasury", name or "", re.I))


def load_wallets(cfg, state, base_dir="."):
    """Config wallets + wallets.csv (name,chain,address,kind,min_usd) + auto-discovered."""
    ws = list(cfg.get("wallets", []))
    path = os.path.join(base_dir, cfg.get("wallets_csv", "wallets.csv"))
    lines = open(path, encoding="utf-8").read().splitlines() if os.path.exists(path) else []
    lines += (cfg.get("_wallets_csv_extra") or "").splitlines()
    if lines:
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#") or line.lower().startswith("name,"):
                continue
            p = [x.strip() for x in line.split(",")]
            if len(p) >= 3:
                w = {"name": p[0], "chain": p[1].lower(), "address": p[2], "kind": (p[3] if len(p) > 3 and p[3] else "hot")}
                if len(p) > 4 and p[4]:
                    w["min_usd"] = float(p[4])
                ws.append(w)
    skipped = [w for w in ws if w["address"].lower() in INFRA]
    if skipped:
        log(f"wallets: {len(skipped)} bridge/router contracts in the lists ignored")
    ws = [w for w in ws if w["address"].lower() not in INFRA]
    pinned = {(w["chain"], w["address"].lower()) for w in ws}
    disc = [dict(v, address=k.split(":", 1)[1], chain=k.split(":", 1)[0], kind="hot", discovered=True)
            for k, v in sorted(state.get("discovered_wallets", {}).items())
            if (k.split(":", 1)[0], k.split(":", 1)[1]) not in pinned]
    return ws, disc


ETHERSCAN_CHAIN = {"eth": 1, "polygon": 137, "bsc": 56, "arbitrum": 42161, "base": 8453, "optimism": 10}
NATIVE_IS_ETH = {"eth", "arbitrum", "base", "optimism"}
BALANCE_OF = "0x70a08231"
RPC_BATCH = {"etherlink": 5}  # chain -> requests per batch, lowered when a node answers 413
RPC_ALT = {"arbitrum": "https://arb1.arbitrum.io/rpc", "base": "https://mainnet.base.org", "optimism": "https://mainnet.optimism.io",
           "bsc": "https://bsc-dataseed.bnbchain.org"}  # second node when the first one throttles


def wallets_usd_rpc(http, chain, addresses, eth_usd):
    """Balances of many wallets in a few requests, straight from the chain's public node: the coin itself
    (priced on chains where it is ETH) and the main stablecoins and WETH. {address: (usd, parts)}.
    The explorers this used to rely on now turn cloud servers away."""
    toks = list(MAJOR.get(chain, {}).items())
    calls = []
    for a in addresses:
        calls.append((a, None, {"method": "eth_getBalance", "params": [a, "latest"]}))
        for tok, _ in toks:
            calls.append((a, tok, {"method": "eth_call", "params": [{"to": tok, "data": BALANCE_OF + pad(a)[2:]}, "latest"]}))
    out = {a: [0.0, {}] for a in addresses}
    bad = set()
    size, k, tries, node = RPC_BATCH.get(chain, 45), 0, 0, RPC[chain]
    while k < len(calls):
        chunk = calls[k:k + size]
        body = [dict(c, jsonrpc="2.0", id=i) for i, (_, _, c) in enumerate(chunk)]
        got = None
        try:
            r = getattr(http, "rpc_post", http.post)(node, json=body, timeout=15)
            if r.status_code == 429 and node == RPC[chain] and chain in RPC_ALT:
                node = RPC_ALT[chain]  # the public node is throttling: the chain's own node for the rest of this read
                continue
            if r.status_code == 413 and size > 5:
                size = RPC_BATCH[chain] = max(5, size // 3)  # this node takes smaller batches: remembered for the run
                continue
            if r.status_code == 429 and tries < 3:
                tries += 1
                size = max(10, size // 2) if size > 10 else size  # smaller and slower until the node accepts it
                time.sleep(1.0 * tries)
                continue
            r.raise_for_status()
            got = {x.get("id"): x for x in r.json()} if isinstance(r.json(), list) else {}
        except Exception as e:
            log(f"wallet rpc {chain}: {e}")
        k, tries = k + len(chunk), 0
        for i, (a, tok, _) in enumerate(chunk):
            x = (got or {}).get(i)
            if not x or "result" not in x:
                bad.add(a)  # no reading is never treated as an empty wallet
                continue
            try:
                raw = int(x["result"], 16) if x["result"] not in ("0x", "", None) else 0
            except (TypeError, ValueError):
                bad.add(a)
                continue
            if tok is None:
                usd, sym = (raw / 1e18 * eth_usd if chain in NATIVE_IS_ETH else 0.0), "native"
            else:
                sym, dec, px = MAJOR[chain][tok]
                usd = raw / 10 ** dec * (px if px is not None else eth_usd)
            if usd > 1:
                out[a][0] += usd
                out[a][1][sym] = out[a][1].get(sym, 0) + usd
    return {a: (v[0], v[1]) for a, v in out.items() if a not in bad}


def check_wallets(cfg, state, http, t, budget=None, base_dir="."):
    alerts = []
    st = state.setdefault("wallets", {})
    pinned, disc = load_wallets(cfg, state, base_dir)
    # leads (stolen money, frozen funds) every run; the long list of casino wallets in rotation
    always = [w for w in pinned if w.get("kind") == "parked"]
    ok_chain = lambda w: w["chain"] in RPC or w["chain"] in BLOCKSCOUT
    rest = [w for w in pinned if w.get("kind") != "parked" and ok_chain(w)] + [w for w in disc if ok_chain(w)]
    batch = always + rotate(rest, state.setdefault("cursors", {}), "wallets", cfg.get("wallets_per_run", 60))
    trx_usd = trx_price(http) if any(w["chain"] == "tron" for w in batch) else 0
    # balances straight from the chain, hundreds of wallets per request
    by_chain, rpc_res = {}, {}
    for w in batch:
        if w["chain"] in RPC:
            by_chain.setdefault(w["chain"], []).append(w["address"])
    eth_usd = 0.0
    if by_chain:
        try:
            eth_usd = eth_price(http)
        except Exception as e:
            log(f"wallet price: {e}")
    for chain, addrs in by_chain.items():
        if not eth_usd or (budget and not budget.ok(10)):
            break
        try:
            for a, v in wallets_usd_rpc(http, chain, list(dict.fromkeys(addrs)), eth_usd).items():
                rpc_res[(chain, a)] = v
        except Exception as e:
            log(f"wallet rpc {chain}: {e}")

    def one(w):
        if w["chain"] in RPC:
            v = rpc_res.get((w["chain"], w["address"]))
            return (w, v, None) if v is not None else (w, None, "budget")
        if budget and not budget.ok(3):
            return w, None, "budget"
        try:
            if w["chain"] == "tron":
                return w, wallet_usd_tron(http, w["address"], trx_usd), None
            if w["chain"] not in BLOCKSCOUT:
                return w, None, "budget"
            return w, wallet_usd_blockscout(http, w["chain"], w["address"]), None
        except Exception as e:
            return w, None, e

    with ThreadPoolExecutor(10) as ex:
        results = list(ex.map(one, batch))
    for w, res, err in results:
        key = f"{w['chain']}:{w['address'].lower()}"
        if err or res is None:
            if err != "budget":
                log(f"wallet {w['name']}: {err}")
            continue
        usd, parts = res
        rec = st.get(key, {"hist": []})
        src = "rpc" if w["chain"] in RPC else "explorer"
        if rec.get("src") != src:
            rec["hist"], rec["src"] = [], src  # a different way of reading the balance: start a new history
        hist = [h for h in rec.get("hist", []) if t - parse_iso(h[0]) < dt.timedelta(hours=24)]
        prev = hist[-1][1] if hist else None
        peak = max([h[1] for h in hist] + [usd])
        hist.append([iso(t), round(usd, 2)])
        rec["hist"] = hist[-60:]
        st[key] = rec
        if prev is None:
            continue
        label = f"{w['name']} ({w['chain']} {w['address'][:8]}…{w['address'][-4:]})"
        parts_txt = ", ".join(f"{k} ${v:,.0f}" for k, v in sorted(parts.items(), key=lambda x: -x[1])[:4])
        link = (f"https://tronscan.org/#/address/{w['address']}" if w["chain"] == "tron"
                else f"{EXPLORER.get(w['chain']) or BLOCKSCOUT.get(w['chain'], '')}/address/{w['address']}")
        if w.get("kind") == "parked":
            moved = prev - usd
            if moved >= max(float(w.get("min_usd", 25000)), 0.05 * prev):
                alerts.append(Alert(HIGH, "wallet", f"w:{key}:{t:%Y%m%d%H}",
                    f"PARKED MONEY MOVED: {label} dropped ${moved:,.0f} (now ${usd:,.0f}). {parts_txt} {link}"))
        else:
            fall = peak - usd
            if peak > 0 and fall >= float(w.get("min_usd", 250000)) and fall / peak * 100 >= w.get("drop_pct", 60):
                if rec.get("alerted") and t - parse_iso(rec["alerted"]) < dt.timedelta(hours=6):
                    continue
                if w["chain"] in RPC:
                    # read once more from the chain before ringing: one odd answer must never page anyone
                    try:
                        time.sleep(2)
                        usd2, parts2 = wallets_usd_rpc(http, w["chain"], [w["address"]], eth_usd)[w["address"]]
                    except Exception as e:
                        log(f"wallet {w['name']}: drain check failed: {e}")
                        rec["hist"] = rec["hist"][:-1]
                        continue
                    if (peak - usd2) / peak * 100 < w.get("drop_pct", 60):
                        rec["hist"] = [[iso(t), round(usd2, 2)]]
                        continue
                    usd, fall, parts_txt = usd2, peak - usd2, ", ".join(
                        f"{k} ${v:,.0f}" for k, v in sorted(parts2.items(), key=lambda x: -x[1])[:4])
                    parts_txt += ". Confirmed on a second read from the chain"
                elif w["chain"] in BLOCKSCOUT:
                    # A drop in the reading alone is not a drain: explorers sometimes return a
                    # half-empty balance. Read again and check the money actually went out.
                    try:
                        usd2, parts2 = wallet_usd_blockscout(http, w["chain"], w["address"])
                        sent = outflow_usd_blockscout(http, w["chain"], w["address"], t - dt.timedelta(hours=24))
                    except Exception as e:
                        log(f"wallet {w['name']}: drain check failed: {e}")
                        rec["hist"] = rec["hist"][:-1]  # drop the doubtful reading
                        continue
                    if (peak - usd2) / peak * 100 < w.get("drop_pct", 60) or sent < 0.5 * (peak - usd2):
                        log(f"wallet {w['name']}: drop not confirmed (reread ${usd2:,.0f}, sent ${sent:,.0f}); ignored")
                        rec["hist"] = [[iso(t), round(usd2, 2)]]  # restart the 24h window from a good read
                        continue
                    usd, fall, parts_txt = usd2, peak - usd2, ", ".join(
                        f"{k} ${v:,.0f}" for k, v in sorted(parts2.items(), key=lambda x: -x[1])[:4])
                    parts_txt += f". ${sent:,.0f} sent out in 24h"
                rec["alerted"] = iso(t)
                alerts.append(Alert(HIGH, "wallet", f"w:{key}:{t:%Y%m%d%H}",
                    f"WALLET DRAIN: {label} fell {fall / peak * 100:.0f}% in 24h, ${peak:,.0f} -> ${usd:,.0f}. "
                    f"{parts_txt} {link}"))
    return alerts


def discover_wallets(cfg, state, http, t, budget=None):
    """Always on: rotates through every (chain, casino name) pair and keeps the wallets that
    block explorers label with that name. Deposit addresses are skipped; hot wallets and named
    wallets are kept. A full pass over ~200 names x 5 chains takes about a day."""
    found = state.setdefault("discovered_wallets", {})
    before = len(found)
    if http.resting("eth.blockscout.com"):
        raise Resting("block explorer")
    skip = re.compile(r"deposit address|staking|token|deployer|competition|nft|airdrop|\.eth$", re.I)
    pairs = [(c, b) for b in cfg.get("wallet_brands", []) for c in cfg.get("discover_chains", ["eth"]) if c in BLOCKSCOUT]
    for chain, brand in rotate(pairs, state.setdefault("cursors", {}), "discover", cfg.get("discover_per_run", 40)):
        if budget and not budget.ok(5):
            break
        base = BLOCKSCOUT[chain]
        key = re.sub(r"\.(com|us|gg|io|bet|game|games|casino)$", "", brand.lower())
        key = re.sub(r"[^a-z0-9]", "", key)
        url = f"{base}/api/v2/search?q={urllib.parse.quote(brand)}"
        for _ in range(4):
            try:
                r = http.json(url)
            except Exception as e:
                log(f"discover {brand}: {e}")
                break
            for x in r.get("items") or []:
                name = ((x.get("metadata") or {}).get("name") or "")
                a = x.get("address_hash")
                if x.get("type") != "metadata_tag" or not a or skip.search(name):
                    continue
                if key not in re.sub(r"[^a-z0-9]", "", name.lower()):
                    continue
                found.setdefault(f"{chain}:{a.lower()}", {"name": name, "min_usd": 250000})
            npp = r.get("next_page_params")
            if not npp:
                break
            url = f"{base}/api/v2/search?q={urllib.parse.quote(brand)}&{urllib.parse.urlencode(npp)}"
    added = len(found) - before
    return [Alert(LOW, "wallets", f"disc:{t:%Y%m%d%H%M}", f"Wallet discovery: {added} new labelled casino wallets, {len(found)} watched in total")] if added else []


# ---------------------------------------------------------------- freezes
def check_freezes(cfg, state, http, t, budget=None):
    rules = cfg.get("freeze_rules", {})
    win = dt.timedelta(minutes=rules.get("batch_minutes", 15))
    min_batch = rules.get("min_batch", 3)
    big = rules.get("big_single_usd", 1_000_000)
    st = state.setdefault("freezes", {"seen": []})
    seen = Seen(st.get("seen", []))
    try:
        items = http.json("https://stablescan.achivx.com/v1/freezes/acts?limit=200")["items"]
    except Exception as e:
        log(f"freezes: {e}")
        return []
    first_run = not st.get("seen")
    new = [x for x in items if x["action"] in ("freeze", "seize") and f"{x['tx_hash']}:{x['subject']}" not in seen.d]
    for x in items:
        seen.add(f"{x['tx_hash']}:{x['subject']}")
    st["seen"] = seen.tail(6000)
    if first_run or not new:
        return []

    pinned, disc = load_wallets(cfg, state)
    casino = {w["address"].lower(): w["name"] for w in pinned + disc}

    def amount(x):
        usd = None
        try:
            r = http.json(f"https://stablescan.achivx.com/v1/addresses/{x['subject']}?chain={x['chain_slug']}")
            for f in r.get("freeze") or []:
                if f.get("token") == x["token"] and f.get("frozen_usd6") is not None:
                    usd = f["frozen_usd6"] / 1e6
        except Exception:
            pass
        try:  # does the frozen wallet trade with a casino wallet we watch?
            g = http.json(f"https://stablescan.achivx.com/v1/addresses/{x['subject']}/graph?chain={x['chain_slug']}")
            x["linked"] = sorted({casino[n["address"].lower()] for n in g.get("nodes") or []
                                  if n.get("hop") == 1 and (n.get("address") or "").lower() in casino})
        except Exception:
            x["linked"] = []
        return usd

    with ThreadPoolExecutor(6) as ex:
        amts = list(ex.map(amount, new[:40]))
    for x, a in zip(new, amts + [None] * len(new)):
        x["usd"] = a
    new.sort(key=lambda x: (x["chain_slug"], x["block_time"]))
    groups, cur = [], []
    for x in new:
        if cur and (x["chain_slug"] != cur[-1]["chain_slug"] or
                    parse_iso(x["block_time"]) - parse_iso(cur[0]["block_time"]) > win):
            groups.append(cur)
            cur = []
        cur.append(x)
    if cur:
        groups.append(cur)
    alerts = []
    for x in new:
        if x.get("linked"):
            alerts.append(Alert(HIGH, "freeze", f"fzl:{x['tx_hash']}:{x['subject']}",
                f"FROZEN WALLET LINKED TO A CASINO: {x['token']} freeze on {x['chain_slug']}, ${x.get('usd') or 0:,.0f} locked. "
                f"It has traded directly with {', '.join(x['linked'][:4])}. {x['subject']}"))
    for g in groups:
        total = sum(x.get("usd") or 0 for x in g)
        biggest = max((x.get("usd") or 0) for x in g)
        if len(g) >= min_batch or biggest >= big:
            lines = "; ".join(f"{x['subject']} ${x['usd'] or 0:,.0f}" for x in sorted(g, key=lambda x: -(x.get('usd') or 0))[:6])
            alerts.append(Alert(HIGH, "freeze", f"fz:{g[0]['tx_hash']}",
                f"FREEZE BATCH: {len(g)} {g[0]['token']} freezes on {g[0]['chain_slug']} at {g[0]['block_time'][:16]}Z, "
                f"about ${total:,.0f} locked. {lines} https://stablescan.achivx.com"))
        else:
            for x in g:
                alerts.append(Alert(LOW, "freeze", f"fz:{x['tx_hash']}:{x['subject']}",
                    f"Freeze {x['token']} {x['chain_slug']} {x['subject']} ${x.get('usd') or 0:,.0f}"))
    return alerts


# ---------------------------------------------------------------- sites
MAINT_RE = re.compile(r"(under maintenance|maintenance mode|scheduled maintenance|we.ll be back|"
                      r"temporarily unavailable|technical work|site is down|currently unavailable|"
                      r"en mantenimiento|wartungsarbeiten|manuten[cç][aã]o|bakımda|в разработке|техническ)", re.I)
CHALLENGE_RE = re.compile(r"(just a moment|cf-chl|attention required|checking your browser|ddos-guard|captcha|"
                          r"access denied|not available in your (country|region)|restricted (country|region)|"
                          r"geo.?block)", re.I)
SEIZED_RE = re.compile(r"(this (domain|website|site) (name )?has been seized|seized by (the )?(fbi|police|homeland|europol|law enforcement)|"
                       r"domain seized|website seized|beschlagnahmt|zabaven[aoý]|saisi par|sequestrad[oa] por|in beslag genomen)", re.I)
NOTICE_RE = re.compile(r"(withdrawals? (are |is )?(temporarily )?(paused|suspended|disabled|delayed|unavailable)|"
                       r"(we are|we're) (closing|shutting down|ceasing)|ceas(e|ing) (all )?operations|"
                       r"no longer (accept|available)|final withdrawal|account(s)? will be closed|"
                       r"security incident|unauthori[sz]ed access|we (have been|were) (hacked|attacked))", re.I)
# country blocks: the radar runs from US servers, so "we don't accept players from your country" is about us, not the casino
GEO_RE = re.compile(r"(from your (country|region|jurisdiction|location)|in your (country|region|jurisdiction|location)|"
                    r"(restricted|prohibited|excluded) (countr|territor|jurisdiction|region)|"
                    r"players (from|residing in|located in) (the )?(united states|usa|u\.s\.|us\b)|"
                    r"(united states|usa|u\.s\.) (players|residents|customers)|"
                    r"your (country|region|location|ip)( address)? (is|has been) (restricted|blocked|not (supported|allowed|available))|"
                    r"not (available|accept\w*) (in|from) (your|this) (country|region|jurisdiction|location))", re.I)
PARKED_RE = re.compile(r"(domain (is )?for sale|buy this domain|parked free|sedo|dan\.com|afternic|"
                       r"this domain (name )?(has expired|is parked)|godaddy\.com/forsale)", re.I)


def classify_site(http, domain):
    try:
        r = http.snippet(f"https://{domain}")
    except requests.exceptions.SSLError:
        return "down", "TLS error"
    except requests.exceptions.ConnectionError as e:
        s = str(e)
        return "down", "DNS failure" if ("Name or service" in s or "NameResolution" in s or "getaddrinfo" in s) else "no connection"
    except requests.exceptions.Timeout:
        return "down", "timeout"
    except Exception as e:
        return "blocked", f"error {type(e).__name__}"
    body = getattr(r, "_snip", "")
    title = (re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S) or [None, ""])[1].strip()[:80]
    if "maintenance" in r.url.lower():
        return "maintenance", f"redirects to {r.url[:80]}"
    if SEIZED_RE.search(body[:30000]):
        return "seized", "page shows a seizure banner"
    if PARKED_RE.search(body[:20000]):
        return "parked", "domain parked or for sale"
    if CHALLENGE_RE.search(body[:20000]) and r.status_code in (403, 429, 451, 503):
        return "blocked", f"bot or geo check {r.status_code}"
    if r.status_code >= 500:
        return "down", f"HTTP {r.status_code}"
    visible = re.sub(r"<script.*?</script>|<style.*?</style>|<[^>]+>", " ", body, flags=re.S | re.I)
    m = MAINT_RE.search(title) or (MAINT_RE.search(visible) if len(visible.split()) < 400 else None)
    if m:
        return "maintenance", f"page says: {title or m.group(0)}"
    n = NOTICE_RE.search(visible[:30000])
    if n and GEO_RE.search(visible[max(0, n.start() - 300):n.end() + 300]):
        return "blocked", "country block for our servers"
    if n:
        return "notice", f"page says: \"{n.group(0)}\""
    host = norm_domain(r.url)
    if host and host != norm_domain(domain) and not host.endswith("." + norm_domain(domain)) \
            and not norm_domain(domain).endswith("." + host):
        return "moved", f"now redirects to {host}"
    if r.status_code in (401, 403, 404, 410, 429, 451):
        return "blocked", f"HTTP {r.status_code}"
    return "up", f"HTTP {r.status_code}"


def licence_index(state):
    """domain -> (regulator, licence number, company), from the stored registers."""
    idx = {}
    for num, rec in (state.get("registers", {}).get("anjouan") or {}).items():
        for d in rec.get("domains", []):
            idx.setdefault(d, ("Anjouan", num, rec.get("company", "")))
    for num, rec in (state.get("registers", {}).get("curacao") or {}).items():
        for d in rec.get("domains", []):
            idx.setdefault(d, ("Curaçao", num, rec.get("company", "")))
    return idx


def check_sites(cfg, state, http, t, budget=None):
    """Priority sites every run; all register domains in rotation. A domain that
    looks bad is rechecked next run together with every domain on its licence."""
    rules = cfg.get("site_rules", {})
    st = state.setdefault("sites", {})
    idx = licence_index(state)
    priority = [norm_domain(s if isinstance(s, str) else s["domain"]) for s in cfg.get("sites", [])]
    recheck = state.get("site_recheck", [])
    pool = sorted(set(idx) - set(priority))
    batch = list(dict.fromkeys(priority + recheck +
                               rotate(pool, state.setdefault("cursors", {}), "sites", rules.get("rotation_per_run", 500))))

    def one(d):
        if budget and not budget.ok(TIMEOUT + 2):
            return d, None
        return d, classify_site(http, d)

    with ThreadPoolExecutor(rules.get("threads", 64)) as ex:
        res = dict(ex.map(one, batch))
    went_bad, came_back, suspects = [], [], set()
    for d, r in res.items():
        if r is None:
            continue
        status, why = r
        if status == "blocked":
            continue
        rec = st.get(d)
        if rec is None:  # first sighting: baseline, no alert
            st[d] = {"s": status, "n": 2, "r": "up" if status == "up" else status, "w": why, "at": iso(t)}
            continue
        rec["n"] = rec["n"] + 1 if status == rec["s"] else 1
        rec["s"], rec["w"], rec["at"] = status, why, iso(t)
        bad = status in ("maintenance", "down", "parked", "notice", "moved", "seized")
        if bad and rec["n"] == 1 and rec["r"] == "up":
            suspects.add(d)  # recheck next run before alerting
        if bad and rec["n"] >= 2 and rec["r"] == "up":
            rec["r"] = status
            told = rec.get("told") or {}
            again = told.get("s") == status and told.get("w") == why and t - parse_iso(told["at"]) < dt.timedelta(days=7)
            if not again:  # a site that drops in and out with the same notice is one alert a week, not one a day
                went_bad.append((d, status, why))
                rec["told"] = {"s": status, "w": why, "at": iso(t)}
        elif status == "up" and rec["r"] != "up" and rec["n"] >= 2:
            rec["r"] = "up"
            came_back.append(d)
    # recheck suspects and their licence siblings next run
    nxt = set(suspects)
    for d in suspects:
        if d in idx:
            lic = idx[d][1]
            nxt |= {x for x, v in idx.items() if v[1] == lic}
    state["site_recheck"] = sorted(nxt)[:400]
    alerts = []
    by_lic = {}
    for d, s, why in went_bad:
        lic = idx.get(d)
        by_lic.setdefault(lic[:2] if lic else ("none", d), []).append((d, s, why, lic))
    cluster = rules.get("cluster_min", 3)
    used = set()
    for k, items in by_lic.items():
        if k[0] != "none" and len(items) >= cluster:
            _, num, company = items[0][3]
            used |= {i[0] for i in items}
            alerts.append(Alert(HIGH, "sites", f"lic:{num}:{t:%Y%m%d}",
                f"LICENCE CLUSTER DOWN: {len(items)} sites under {k[0]} licence {num} ({company}) went down: "
                + ", ".join(f"{d} ({s})" for d, s, _, _ in items[:15]) + ". Same licence holder: check bankroll/platform."))
    rest = [x for x in went_bad if x[0] not in used]
    prio = set(priority)
    if len(rest) >= rules.get("run_cluster_min", 8):
        alerts.append(Alert(HIGH, "sites", f"cluster:{t:%Y%m%d%H}",
            f"MANY SITES DOWN AT ONCE: {len(rest)} casino sites: " + ", ".join(f"{d} ({s})" for d, s, _ in rest[:25])))
    else:
        for d, s, why in rest:
            lic = idx.get(d)
            lic_txt = f" [{lic[0]} {lic[1]}, {lic[2]}]" if lic else ""
            level = HIGH if d in prio or s in ("seized", "notice") else LOW
            alerts.append(Alert(level, "sites", f"site:{d}:{t:%Y%m%d}", f"{d} is {s}: {why}{lic_txt}"))
    for d in came_back:
        alerts.append(Alert(HIGH if d in prio else LOW, "sites", f"back:{d}:{t:%Y%m%d}", f"{d} is back up"))
    state["sites_meta"] = {"checked": sum(1 for v in res.values() if v), "known": len(st), "at": iso(t)}
    return alerts


# ---------------------------------------------------------------- registers
def fetch_anjouan(http):
    h = http.get("https://anjouangaming.com/public-register/license-register/", timeout=25).text
    m = re.search(r'<script[^>]*id="ag-licence-data"[^>]*>(.*?)</script>', h, re.S)
    if not m:
        raise ValueError("Anjouan register data block not found")
    rows = json.loads(m.group(1))
    out = {}
    for r in rows:
        num = (r.get("number") or "").strip()
        if not num:
            continue
        doms = sorted({norm_domain(x) for x in str(r.get("domains") or "").split(",") if x.strip()})
        out[num] = {"company": (r.get("company") or "").strip(), "status": (r.get("status") or "").lower(),
                    "type": r.get("type"), "issued": r.get("issued"), "expiry": r.get("expiry"), "domains": doms}
    return out


def stem(d):
    s = d.split(".")[0]
    s = re.sub(r"(casino|bet|win|play|\d+)$", "", s) or s
    return re.sub(r"^(the|my|play)", "", s)


def diff_register(name, old, new, brands, t):
    """Compare two register snapshots: licences and domains added or removed,
    status changes, and mirror brands that reappear under another company."""
    alerts = []
    brand_re = re.compile("|".join(re.escape(b.lower()) for b in brands)) if brands else None

    def known(ds):
        return [d for d in ds if brand_re and brand_re.search(d)]

    for num in sorted(set(old) - set(new)):
        o = old[num]
        lvl = HIGH if known(o["domains"]) or len(o["domains"]) >= 5 else LOW
        alerts.append(Alert(lvl, "register", f"reg:{name}:gone:{num}",
            f"{name.upper()} LICENCE GONE from register: {num} {o['company']} ({len(o['domains'])} domains: "
            f"{', '.join(o['domains'][:8])})"))
    # stems of domains held by each company, to spot mirrors under a new company
    stems_by_company = {}
    for num, o in old.items():
        for d in o["domains"]:
            stems_by_company.setdefault(stem(d), set()).add(o["company"])
    for num in sorted(set(new) - set(old)):
        n = new[num]
        mirrors = sorted({d for d in n["domains"] if any(c != n["company"] for c in stems_by_company.get(stem(d), set()))})
        if len(mirrors) >= 2:
            owners = sorted({c for d in mirrors for c in stems_by_company.get(stem(d), set()) if c != n["company"]})
            alerts.append(Alert(HIGH, "register", f"reg:{name}:mirror:{num}",
                f"{name.upper()} NEW LICENCE WITH COPIED BRANDS: {num} {n['company']} has {len(mirrors)} domains matching "
                f"brands of {', '.join(owners[:4])}: {', '.join(mirrors[:10])}"))
        else:
            lvl = HIGH if known(n["domains"]) else LOW
            alerts.append(Alert(lvl, "register", f"reg:{name}:new:{num}",
                f"{name.capitalize()} new licence {num} {n['company']} ({n.get('type') or ''}): {', '.join(n['domains'][:10])}"))
    for num in sorted(set(old) & set(new)):
        o, n = old[num], new[num]
        if o.get("status") != n.get("status"):
            alerts.append(Alert(HIGH, "register", f"reg:{name}:status:{num}:{n.get('status')}",
                f"{name.upper()} STATUS CHANGE: {num} {n['company']} {o.get('status')} -> {n.get('status')} "
                f"({', '.join(n['domains'][:8])})"))
        gone = sorted(set(o["domains"]) - set(n["domains"]))
        added = sorted(set(n["domains"]) - set(o["domains"]))
        if gone:
            lvl = HIGH if known(gone) or len(gone) >= 5 else LOW
            alerts.append(Alert(lvl, "register", f"reg:{name}:dgone:{num}:{','.join(gone)[:60]}",
                f"{name.capitalize()} licence {num} ({n['company']}) dropped {len(gone)} domains: {', '.join(gone[:10])}"))
        if added:
            alerts.append(Alert(LOW, "register", f"reg:{name}:dadd:{num}:{','.join(added)[:60]}",
                f"{name.capitalize()} licence {num} ({n['company']}) added {len(added)} domains: {', '.join(added[:10])}"))
    return alerts


CGA_RE = {
    "lic": re.compile(r"license number\s+([A-Z]+/\d{4}/\d+/\d+)"),
    "company": re.compile(r"certify that\s+(.+?),\s+a company"),
    "status": re.compile(r"License status:\s*([A-Za-z ]+?)\."),
    "app": re.compile(r"Application status:\s*([A-Za-z ]+?)\."),
}


def parse_cga(text):
    plain = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "\n", text))
    lic = CGA_RE["lic"].search(plain)
    if not lic:
        return None
    block = re.sub(r"<[^>]+>", "\n", text)
    m = re.search(r"following domains under its license:(.*?)(Copyright|$)", block, re.S)
    doms = []
    if m:
        doms = sorted({norm_domain(x) for x in m.group(1).split("\n") if re.match(r"^\s*[a-z0-9.-]+\.[a-z]{2,}\s*$", x, re.I)})
    g = lambda k: (CGA_RE[k].search(plain).group(1).strip() if CGA_RE[k].search(plain) else "")
    return {"number": lic.group(1), "company": html.unescape(g("company")), "status": g("status").lower(),
            "app": g("app").lower(), "domains": doms}


BLOCK_BRANDS = ["stake", "roobet", "shuffle", "rainbet", "rollbit", "bcgame", "bc.game", "gamdom", "duelbits", "metawin", "yeet", "goated",
                "thrill", "winna", "gamba", "razed", "500casino", "cloudbet", "betfury", "bitcasino", "sportsbet", "polymarket", "kalshi",
                "1xbet", "betpanda", "bitstarz", "fortunejack", "thunderpick", "csgoroll", "chips.gg", "housebets", "bluff", "dicey"]


def poland_blocklist(cfg, regs, http, t):
    """Poland's finance ministry publishes the gambling domains it orders internet providers to block, as one
    file. Mirrors of the same brands are added all the time, so only the first appearance of a watched brand
    is news: the day a country starts blocking it."""
    body = http.get("https://hazard.mf.gov.pl/api/Register", retry=False, timeout=35).text
    rows = re.findall(r"<AdresDomeny>\s*([^<\s]+)\s*</AdresDomeny>(?:(?!<AdresDomeny>).)*?<DataWpisu>\s*([^<]+?)\s*</DataWpisu>", body, re.S)
    if len(rows) < 1000:
        raise ValueError("register not read")
    st = regs.setdefault("poland", {})
    first = not st.get("brands")
    seen = set(st.get("brands") or [])
    found = {}
    for dom, day in rows:
        label = dom.lower().split("/")[0]
        for b in BLOCK_BRANDS:
            if b in label and (len(b) > 5 or re.search(r"(^|[^a-z])" + re.escape(b) + r"([^a-z]|$)|^" + re.escape(b), label)):
                found.setdefault(b, (dom, day[:10]))
    alerts = []
    for b, (dom, day) in sorted(found.items()):
        if b in seen:
            continue
        seen.add(b)
        if not first:
            alerts.append(Alert(HIGH, "register", f"reg:pl:{b}", f"POLAND BLOCKS A {b.upper()} DOMAIN: {dom} was added to the finance ministry's "
                                f"register of illegal gambling domains ({day}); internet providers must block it. First {b} domain on that list. "
                                "https://hazard.mf.gov.pl/"))
    st["brands"], st["n"], st["at"] = sorted(seen), len(rows), iso(t)
    return alerts


def block_brands(domains):
    """{watched brand: the first domain on the list that carries it}."""
    found = {}
    for dom in domains:
        label = dom.lower().split("/")[0]
        for b in BLOCK_BRANDS:
            if b in label and (len(b) > 5 or re.search(r"(^|[^a-z])" + re.escape(b) + r"([^a-z]|$)|^" + re.escape(b), label)) \
                    and not (b == "sportsbet" and "sportsbetting" in label):
                found.setdefault(b, dom)
    return found


BLOCKLISTS = [  # national lists of gambling domains that internet providers must block, each read from the regulator's own site
    {"id": "be", "country": "Belgium", "body": "the Gaming Commission", "kind": "html", "min": 300,
     "url": "https://www.gamingcommission.be/en/gaming-commission/illegal-games-of-chance/list-of-illegal-gambling-sites"},
    {"id": "cy", "country": "Cyprus", "body": "the National Betting Authority", "kind": "text", "min": 300,
     "url": "https://nba.gov.cy/wp-content/uploads/BlockingListLatest.txt", "page": "https://nba.gov.cy/en/"},
    {"id": "gr", "country": "Greece", "body": "the Hellenic Gaming Commission", "kind": "xlsx", "min": 300,
     "url": "https://hgc.gov.gr/wp-content/uploads/blacklist_en.xlsx", "page": "https://hgc.gov.gr/en/public-players/blacklist/"},
]
DOMAIN_RE = re.compile(r"(?<![\w@/.-])((?:[a-z0-9-]+\.)+[a-z]{2,12})(?![\w-])")


def blocklist_domains(b, http):
    r = http.get(b["url"], retry=False, timeout=40)
    r.raise_for_status()
    if b["kind"] == "xlsx":  # a spreadsheet is a zip of XML: the cell texts are in one file
        import io
        import zipfile
        z = zipfile.ZipFile(io.BytesIO(r.content))
        text = " ".join(z.read(n).decode("utf-8", "replace") for n in z.namelist() if n.endswith("sharedStrings.xml") or "worksheets/sheet" in n)
        text = re.sub(r"<[^>]+>", " ", text)
    elif b["kind"] == "html":
        text = re.sub(r"<script.*?</script>|<style.*?</style>|<[^>]+>", " ", r.text, flags=re.S | re.I)
    else:
        text = r.text
    return sorted(set(DOMAIN_RE.findall(text.lower())))


def blocklists(cfg, regs, http, t, lists=None):
    """Only the first appearance of a watched brand on a country's list is news: the day that country starts
    blocking it. Mirrors of the same brand are added all the time and say nothing."""
    alerts = []
    for b in lists or BLOCKLISTS:
        try:
            doms = blocklist_domains(b, http)
            if len(doms) < b.get("min", 300):
                raise ValueError("list not read")
        except Exception as e:
            log(f"blocklist {b['id']}: {type(e).__name__}")
            continue
        st = regs.setdefault("block_" + b["id"], {})
        first = "at" not in st  # the first read only records what is there
        seen = set(st.get("brands") or [])
        for brand, dom in sorted(block_brands(doms).items()):
            if brand in seen:
                continue
            seen.add(brand)
            if not first:
                alerts.append(Alert(HIGH, "register", f"reg:{b['id']}:{brand}", f"{b['country'].upper()} BLOCKS A {brand.upper()} DOMAIN: {dom} is now on "
                                    f"{b['body']}'s list of illegal gambling sites that internet providers must block. First {brand} domain on that "
                                    f"list. {b.get('page') or b['url']}"))
        st["brands"], st["n"], st["at"] = sorted(seen), len(doms), iso(t)
    return alerts


def check_registers(cfg, state, http, t, budget=None):
    rcfg = cfg.get("registers", {})
    regs = state.setdefault("registers", {})
    jobs = state.setdefault("jobs", {})
    brands = cfg.get("forum", {}).get("brands", [])
    alerts = []
    # Anjouan: one page holds the whole register
    if due(jobs, "anjouan", t, rcfg.get("anjouan_every_minutes", 360)):
        try:
            new = fetch_anjouan(http)
            old = regs.get("anjouan")
            if old and len(new) > 0.5 * len(old):
                alerts += diff_register("anjouan", old, new, brands, t)
            regs["anjouan"] = new
        except Exception as e:
            jobs.pop("anjouan", None)
            log(f"anjouan: {e}")
    # Curacao: certificate pages, slowly (the server rate-limits)
    cur = regs.setdefault("curacao", {})
    cst = state.setdefault("curacao_crawl", {"next": rcfg.get("curacao_first_id", 1), "miss": 0})
    max_id = rcfg.get("curacao_max_id", 3000)
    per_run = rcfg.get("curacao_per_run", 12)
    known_ids = sorted(int(k.split("/")[-1]) for k in cur)
    # half the slots go to new ids, half to re-checking known licences
    ids = []
    for _ in range(per_run // 2):
        ids.append(cst["next"])
        cst["next"] = cst["next"] + 1 if cst["next"] < max_id else 1
    ids += rotate(known_ids, state.setdefault("cursors", {}), "curacao_known", per_run - len(ids))
    for i in ids:
        if budget and not budget.ok(6):
            break
        try:
            r = http.get(f"https://cert.cga.cw/token?id={i}", timeout=10)
        except Exception as e:
            log(f"curacao {i}: {e}")
            continue
        if r.status_code == 429:
            log("curacao: rate limited, stopping for this run")
            break
        rec = parse_cga(r.text) if r.status_code == 200 else None
        time.sleep(rcfg.get("curacao_delay_s", 2.5))
        if not rec:
            continue
        num = rec.pop("number")
        old = cur.get(num)
        cur[num] = rec
        if old:
            alerts += diff_register("curacao", {num: old}, {num: rec}, brands, t)
        elif cst.get("seeded"):
            # a licence id we had never seen, after the first full pass: a new licence
            alerts += diff_register("curacao", {}, {num: rec}, brands, t)
    if cst["next"] == 1 and known_ids:
        cst["seeded"] = True
    if rcfg.get("poland", True) and due(jobs, "poland", t, rcfg.get("poland_every_minutes", 720)) and not (budget and not budget.ok(40)):
        try:
            alerts += poland_blocklist(cfg, regs, http, t)
        except Exception as e:
            log(f"poland: {type(e).__name__}")  # tried again at the next turn, half a day on
    if rcfg.get("blocklists", True) and due(jobs, "blocklists", t, rcfg.get("blocklists_every_minutes", 360)) and not (budget and not budget.ok(40)):
        alerts += blocklists(cfg, regs, http, t)
    return alerts


# ---------------------------------------------------------------- news
class Lanes:
    """Ways out to the internet for searches that get rate limited: the runner's own address
    plus any proxies in RADAR_PROXIES (comma separated http://user:pass@host:port). Each lane is
    paced, and a lane that gets a 429 rests while the others carry on."""

    def __init__(self, gap=1.2, rest=240):
        px = [p.strip() for p in os.environ.get("RADAR_PROXIES", "").split(",") if p.strip()]
        self.lanes = [None] + px
        self.gap, self.rest = gap, rest
        self.next_at = {i: 0.0 for i in range(len(self.lanes))}
        self.blocked = {}
        self.lock = threading.Lock()
        self.i = 0

    def take(self):
        """Wait for a free lane; None when every lane is resting."""
        while True:
            with self.lock:
                now_t = time.time()
                live = [i for i in range(len(self.lanes)) if self.blocked.get(i, 0) <= now_t]
                if not live:
                    return None
                i = min(live, key=lambda j: self.next_at[j])
                wait = self.next_at[i] - now_t
                if wait <= 0:
                    self.next_at[i] = now_t + self.gap
                    return i
            time.sleep(min(wait, 1.0))

    def block(self, i):
        with self.lock:
            self.blocked[i] = time.time() + self.rest

    def proxies(self, i):
        p = self.lanes[i]
        return {"http": p, "https": p} if p else None


LANES = None


def gnews(http, query, lang, country, ceid=None, lanes=None):
    q = urllib.parse.quote(query + " when:12h")  # the freshest hits: with two days Google mostly returned what Bing had already found
    ceid = ceid or f"{country}:{lang.split('-')[0]}"
    url = f"https://news.google.com/rss/search?q={q}&hl={lang}&gl={country}&ceid={ceid}"
    if lanes is None:
        r = http.get(url, retry=False)
    else:
        while True:
            i = lanes.take()
            if i is None:
                raise RuntimeError("rate limited")
            try:
                r = http.get(url, retry=False, proxies=lanes.proxies(i))
            except requests.exceptions.ProxyError:
                lanes.block(i)
                continue
            if r.status_code in (429, 503):
                lanes.block(i)
                log("newslane: rate limited")
                continue
            break
    if r.status_code in (429, 503):
        raise RuntimeError("rate limited")
    r.raise_for_status()
    out = []
    for m in re.finditer(r"<item>(.*?)</item>", r.text, re.S):
        it = m.group(1)

        def g(tag):
            mm = re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", it, re.S)
            return html.unescape(mm.group(1)).strip() if mm else ""
        su = re.search(r'<source[^>]+url=["\']([^"\']+)', it)
        out.append({"title": g("title"), "link": g("link"), "date": g("pubDate"), "source": g("source"),
                    "source_url": su.group(1) if su else ""})
    return out


GDELT_LANG = {"english": "en", "spanish": "es", "portuguese": "pt", "german": "de", "french": "fr", "italian": "it",
              "dutch": "nl", "turkish": "tr", "russian": "ru", "polish": "pl", "czech": "cs", "slovak": "sk",
              "swedish": "sv", "finnish": "fi", "danish": "da", "norwegian": "no", "japanese": "ja", "korean": "ko",
              "chinese": "zh", "thai": "th", "vietnamese": "vi", "indonesian": "id", "malay": "ms", "tagalog": "tl",
              "hungarian": "hu", "romanian": "ro", "greek": "el", "hebrew": "he", "arabic": "ar", "ukrainian": "uk",
              "hindi": "hi", "bulgarian": "bg", "croatian": "hr", "serbian": "sr"}


def gdelt(http, names, minutes=90):
    """GDELT indexes news sites worldwide every 15 minutes, in every language, without the
    Google rate limits. One search covers all countries."""
    q = "(" + " OR ".join(f'"{n}"' if (" " in n or "." in n) else n for n in names) + ")"
    url = ("https://api.gdeltproject.org/api/v2/doc/doc?query=" + urllib.parse.quote(q) +
           f"&mode=artlist&maxrecords=250&timespan={max(15, minutes)}min&format=json&sort=datedesc")
    r = http.get(url, timeout=20)
    if r.status_code == 429:
        raise RuntimeError("rate limited")
    r.raise_for_status()
    try:
        arts = r.json().get("articles") or []
    except ValueError:
        return []  # GDELT answers plain text for queries it rejects
    out = []
    for a in arts:
        try:
            d = dt.datetime.strptime(a.get("seendate", ""), "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc)
        except ValueError:
            continue
        out.append({"title": html.unescape(a.get("title") or "").strip(), "link": a.get("url") or "",
                    "date": email.utils.format_datetime(d), "source": a.get("domain") or "",
                    "source_url": "https://" + (a.get("domain") or ""),
                    "lang": GDELT_LANG.get((a.get("language") or "").lower(), "")})
    return out


def bing_news(http, query, mkt="en-US"):
    """Bing News RSS: a second search engine, often minutes ahead of Google News for wire stories."""
    url = f"https://www.bing.com/news/search?q={urllib.parse.quote(query)}&format=RSS&qft=sortbydate%3d%221%22&setmkt={mkt}"
    r = http.get(url, timeout=12)
    if r.status_code == 429:
        raise RuntimeError("rate limited")
    r.raise_for_status()
    if "<rss" not in r.text[:800] and "<item>" not in r.text:
        raise RuntimeError("no feed in answer")  # a block page instead of results
    out = []
    for m in re.finditer(r"<item>(.*?)</item>", r.text, re.S):
        it = m.group(1)

        def g(tag):
            mm = re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", it, re.S)
            return html.unescape(mm.group(1)).strip() if mm else ""
        link = g("link")
        u = urllib.parse.parse_qs(urllib.parse.urlparse(link).query).get("url")
        link = u[0] if u else link
        src = g("News:Source")
        out.append({"title": g("title") + (" - " + src if src else ""), "link": link, "date": g("pubDate"), "source": src,
                    "source_url": "https://" + urllib.parse.urlparse(link).netloc})
    return out


def extra_engines(cfg, http, state, eds, budget=None):
    """GDELT (worldwide index, all languages): one group of big names per cycle. It refuses most cloud
    servers with a rate-limit answer, so it is a bonus when it works, never relied on."""
    ncfg = cfg.get("news", {})
    names = ncfg.get("big_brands", [])
    res = []
    lang_ed = {}
    for i, ed in enumerate(eds):
        lang_ed.setdefault(ed["lang"].split("-")[0], i)
    us = lang_ed.get("en", 0)
    ecfg = ncfg.get("engines", {}) or {}
    st = state.setdefault("news", {})
    if ecfg.get("gdelt", True) and names and not (st.get("gdelt_rest") and now() < parse_iso(st["gdelt_rest"])):
        size = ecfg.get("gdelt_per_query", 10)
        groups = [names[k:k + size] for k in range(0, len(names), size)]
        for grp in rotate(groups, state.setdefault("cursors", {}), "gdelt", 1):
            try:
                for it in gdelt(http, grp, ecfg.get("gdelt_minutes", 120)):
                    if it["source"]:
                        it["title"] += " - " + it["source"]
                    res.append(((lang_ed.get(it.pop("lang", ""), us), "gdelt", "big"), [it]))
            except Exception as ex:
                if "rate limited" in str(ex):
                    st["gdelt_rest"] = iso(now() + dt.timedelta(minutes=ecfg.get("gdelt_rest_min", 30)))
                log(f"gdelt: {ex}")
    if ecfg.get("gdelt_list", True) and not (budget and not budget.ok(35)):
        try:
            for kind, it in gdelt_list(cfg, http, eds, ecfg.get("gdelt_list_max", 80)):
                res.append(((us, "gal", kind), [it]))
        except Exception as ex:
            log(f"gal: {type(ex).__name__}")
    return res


GAMBLE_NOUNS = re.compile(
    r"casino|kasino|cassino|gambl|betting|sportsbook|bookmaker|prediction market|sweepstakes|lotter|apuestas|apostas|jogo de azar|jogos de azar|"
    r"\bbets\b|scommess|azzardo|gl[üu]cksspiel|sportwetten|wettanbieter|paris sportifs|jeux d.argent|jeux de hasard|hazardu|hazardow|hazardzi|kansspel|gokken|"
    r"spelbolag|rahapel|pengespill|kumarhane|bahis|\bjudi\b|judol|togel|c[ờo] b[ạa]c|sugal|казино|азартн|букмекер|хазарт|kladion|"
    r"τζόγο|στοίχημα|hazardn|szerencsej|jocuri de noroc|pariuri|賭博|カジノ|賭場|赌博|赌场|博彩|도박|카지노|พนัน|คาสิโน|जुआ|सट्टा|قمار|مراهن|קזינו|הימורים", re.I)


def gdelt_list(cfg, http, eds, most=80):
    """GDELT's article list: every article its crawler picked up worldwide in the last quarter of an hour,
    with the headline in its own language, in one download. Headlines that name a watched brand, or a
    gambling word next to a trouble word of any edition, go into the same pipeline as search results.
    Searches only find what they ask for; this also finds the story nobody thought to search for."""
    r = http.get("https://data.gdeltproject.org/gdeltv3/gal/feed.rss", retry=False, timeout=30)
    r.raise_for_status()
    brand_re = outlet_terms(cfg)[0]
    words = sorted({w.lower() for ed in eds for w in ed.get("words", []) if len(w) >= 4}, key=len, reverse=True)
    trouble = re.compile("|".join(re.escape(w) for w in words), re.I) if words else None
    word_re = outlet_terms(cfg)[1]
    out = []
    for m in re.finditer(r"<item>(.*?)</item>", r.text, re.S):
        g = lambda tag: html.unescape(re.sub(r"<!\[CDATA\[|\]\]>", "", (re.search(rf"<{tag}>(.*?)</{tag}>", m.group(1), re.S) or [0, ""])[1])).strip()
        title, link = g("title"), g("link")
        if not title or not link.startswith("http"):
            continue
        b = brand_re.search(title)
        kind = None
        if b and b.group(0).lower() not in AMBIGUOUS_BRANDS:
            kind = "big"
        elif GAMBLE_NOUNS.search(title) and (word_re.search(title) or (trouble is not None and trouble.search(title))) \
                and not TIPS_RE.search(title) and not PROMO_RE.search(title):
            kind = "generic"
        if not kind:
            continue
        dom = re.sub(r"^www\.", "", link.split("/")[2])
        out.append((kind, {"title": title + " - " + dom, "link": link, "date": g("pubDate"), "source": dom, "source_url": "https://" + dom}))
        if len(out) >= most:
            break
    return out


def news_jobs(ncfg, extra_brands=()):
    brands = list(ncfg.get("brands", []))
    have = {b.lower() for b in brands}
    more = [b for b in extra_brands if b.lower() not in have and b.lower() not in AMBIGUOUS_BRANDS and len(b) >= 4]
    harvest = ncfg.get("harvest_words", [])
    size = ncfg.get("brands_per_query", 10)
    chunks = [brands[i:i + size] for i in range(0, len(brands), size)]
    jobs = []
    for e, ed in enumerate(ncfg.get("editions", [])):
        words = ed.get("words", [])
        ek = f"{ed.get('lang')}/{ed.get('country')}"
        more_q = ((ncfg.get("more_queries") or {}).get(ek, []) + (ncfg.get("more_queries_native") or {}).get(ek, [])) if not ed.get("name") else []
        for q in list(dict.fromkeys(ed.get("queries", []) + more_q)):
            jobs.append((e, q, "generic"))
        for w in ed.get("words", [])[:harvest and 4 or 0]:
            jobs.append((e, w, "harvest"))  # broad local searches: mostly to learn new outlets
        for c, ch in enumerate(chunks if not ed.get("name") else []):  # a named extra edition only runs its own searches
            q = "(" + " OR ".join(f'"{b}"' for b in ch) + ")"
            if words:
                q += " (" + " OR ".join(f'"{w}"' if " " in w else w for w in words) + ")"
            jobs.append((e, q, "brand"))
        if ed.get("lang", "").startswith("en") and more and not ed.get("name"):
            # every other casino we track, searched in the English editions with that edition's trouble words
            for i in range(0, len(more), size):
                q = "(" + " OR ".join(f'"{b}"' for b in more[i:i + size]) + ")"
                if words:
                    q += " (" + " OR ".join(f'"{w}"' if " " in w else w for w in words) + ")"
                jobs.append((e, q, "brand"))
    return jobs


def big_jobs(ncfg):
    """Big names, no keyword filter: one search per group of names per edition."""
    names = ncfg.get("big_brands", [])
    size = ncfg.get("big_per_query", 6)
    out = []
    for e, ed in enumerate(ncfg.get("editions", [])):
        if ed.get("name"):
            continue  # a named extra edition only runs its own searches
        for i in range(0, len(names), size):
            out.append((e, " OR ".join(f'"{b}"' for b in names[i:i + size]), "big"))
    return out


def bing_market(ed):
    lang = ed.get("lang", "en").split("-")[0]
    return f"{ {'no': 'nb', 'tl': 'fil'}.get(lang, lang) }-{ed.get('country', 'US')}"


def check_news(cfg, state, http, t, budget=None):
    """News searches. Bing News carries the load: it answers from cloud servers without limits we have hit,
    in every market, so the whole list of searches comes round about twice an hour and the big names are
    searched one by one on every cycle. Google News only allows a server about 15 searches a minute and
    then blocks it for a long time, so it gets a small, steady share (more with proxies), and a block is
    remembered between cycles instead of being hammered. GDELT refuses cloud servers; one try per cycle."""
    ncfg = cfg.get("news", {})
    st = state.setdefault("news", {"seen": []})
    seen = Seen(st.get("seen", []))
    first_run = not seen
    warm = warming(st, t, 45)
    eds = ncfg.get("editions", [])
    core = set(ncfg.get("core_editions", ["US", "GB"]))
    big = big_jobs(ncfg)
    big_core = [j for j in big if eds[j[0]].get("country") in core]
    big_rest = [j for j in big if eds[j[0]].get("country") not in core]
    us = next((i for i, ed in enumerate(eds) if ed.get("country") == "US"), 0)
    gb = next((i for i, ed in enumerate(eds) if ed.get("country") == "GB"), us)
    cursors = state.setdefault("cursors", {})
    exclude = [x.lower() for x in ncfg.get("exclude_sources", [])]
    hot = re.compile("|".join(re.escape(b.lower()) for b in ncfg.get("brands", []) + ncfg.get("hot_words", [])), re.I)
    topic_re_news = outlet_terms(cfg)[2]
    rotation = big_rest + news_jobs(ncfg, cfg.get("wallet_brands", []) + ncfg.get("extra_brands", []))
    # the list of searches changed (config edit): a new search brings up days of older headlines the first
    # time it runs, so for one full rotation only items from the last 3 hours count as new
    sig = hashlib.sha1(repr(sorted((eds[e].get("lang"), eds[e].get("country"), q) for e, q, _ in big_core + rotation)).encode()).hexdigest()[:12]
    if st.get("jobs_sig") != sig:
        if st.get("jobs_sig") or seen:
            st["warm_until"] = iso(t + dt.timedelta(minutes=ncfg.get("warm_minutes", 45)))
            warm = True
        st["jobs_sig"] = sig
    results = []
    stats = {"bing": 0, "bing_fail": 0, "google": 0}

    # ---- Bing: top names one by one (every cycle), then the rotation
    ecfg = ncfg.get("engines", {}) or {}
    solo = [(e, f'"{n}"' if " " in n or "." in n else n, "big") for n in ncfg.get("solo_names", []) for e in dict.fromkeys((us, gb))]
    bing_batch, bing_rot = [], 0
    # Bing allows one server roughly 1,400 searches before it starts refusing. Every job runs on a new
    # server, so the count and any rest start again with each job; near the limit only the top names run.
    job_id = os.environ.get("GITHUB_RUN_ID", "local")
    used = st.get("bing_used") or {}
    if used.get("job") != job_id:
        used = {"job": job_id, "n": 0}
        st.pop("bing_rest", None)
    if ecfg.get("bing", True) and not (st.get("bing_rest") and t < parse_iso(st["bing_rest"])):
        bing_batch = solo + [(us, q, "brand") for q in ncfg.get("priority", [])]
        room = ncfg.get("bing_per_job", 1150) - used["n"] - len(bing_batch)
        if room > 0:
            rot = rotate(big_core + rotation, cursors, "news_bing", min(room, ncfg.get("bing_per_run", 110)))
            bing_rot = len(rot)
            bing_batch += rot
    fails = [0]
    gap = ecfg.get("bing_gap_s", 0.25)

    SKIP = object()  # out of time this cycle: not a failure, the search comes round again

    def run_bing(job):
        e, q, kind = job
        if fails[0] >= 6 or (budget and not budget.ok(14)):
            return job, SKIP
        time.sleep(gap)
        try:
            return job, bing_news(http, q, bing_market(eds[e]))
        except Exception as ex:
            fails[0] += 1
            log(f"bing: {ex}")
            return job, None

    # ---- Google: a small paced share, one connection (plus one per proxy), alongside Bing
    lanes = Lanes(ncfg.get("google_gap_s", 5), ncfg.get("google_rest_s", 900))
    g_all = big_core + rotation
    g_batch = []
    if not (st.get("google_rest") and t < parse_iso(st["google_rest"])):
        g_batch = rotate(g_all, cursors, "news_google", ncfg.get("google_per_run", 10) * len(lanes.lanes))

    def run_google():
        got, limited, done = [], False, 0
        for job in g_batch:
            if budget and not budget.ok(TIMEOUT + 6):
                break
            e, q, kind = job
            try:
                got.append((job, gnews(http, q, eds[e]["lang"], eds[e]["country"], eds[e].get("ceid"), lanes)))
            except Exception as ex:
                if "rate limited" in str(ex):
                    limited = True
                    break
                log(f"news {eds[e]['lang']}: {ex}")
            done += 1
        return got, limited, done

    with ThreadPoolExecutor(2) as pool:
        extra = pool.submit(extra_engines, cfg, http, state, eds, budget)
        goog = pool.submit(run_google)
        skipped = 0
        with ThreadPoolExecutor(ecfg.get("bing_threads", 8)) as ex:
            for job, items in ex.map(run_bing, bing_batch):
                if items is SKIP:
                    skipped += 1
                elif items is None:
                    stats["bing_fail"] += 1
                else:
                    stats["bing"] += 1
                    results.append((job, items))
        try:
            g_got, g_limited, g_done = goog.result()
        except Exception as ex2:
            log(f"news google: {type(ex2).__name__}")
            g_got, g_limited, g_done = [], False, len(g_batch)
        results += g_got
        stats["google"] = len(g_got)
        if g_done < len(g_batch):  # the searches not reached go first next cycle
            cursors["news_google"] = (cursors.get("news_google", 0) - (len(g_batch) - g_done)) % max(1, len(g_all))
        if g_limited:
            st["google_rest"] = iso(t + dt.timedelta(seconds=ncfg.get("google_rest_s", 900)))
            log("newslimit: google rate limited")
        try:
            more = extra.result()
        except Exception as ex2:
            log(f"engines: {type(ex2).__name__}")
            more = []
    if fails[0] >= 6:
        st["bing_rest"] = iso(t + dt.timedelta(minutes=15))
    if skipped and bing_rot:
        # the rotation's tail did not run: step the cursor back so those searches lead the next cycle
        cursors["news_bing"] = (cursors.get("news_bing", 0) - min(skipped, bing_rot)) % max(1, len(big_core + rotation))
    used["n"] += stats["bing"] + stats["bing_fail"]
    st["bing_used"] = used
    results += more
    print(f"news searches: bing {stats['bing']} of {len(bing_batch)} ({stats['bing_fail']} failed, {skipped} left for the next cycle), "
          f"google {stats['google']} of {len(g_batch)}, other engines {sum(len(i) for _, i in more)} items, rotation {len(rotation)}")
    if bing_batch and not stats["bing"] and not stats["google"]:
        raise RuntimeError("no news search engine answered")
    alerts = []
    learned = state.setdefault("learned_outlets", {})
    for (e, q, kind), items in results:
        ed = eds[e]
        for it in items:
            dom = norm_domain(it.get("source_url") or "")
            if dom and "." in dom and dom not in learned and len(learned) < ncfg.get("learn_max", 8000):
                learned[dom] = ed["country"]
            k = hashlib.sha1(re.sub(r"\W+", "", it["title"].lower()).encode()).hexdigest()[:16]
            if k in seen:
                continue
            seen.add(k)
            if first_run:
                continue
            if any(x in (it["source"] or "").lower() for x in exclude):
                continue
            try:
                age = t - parsedate_to_datetime(it["date"])
            except Exception:
                age = None
            if age is not None and age > dt.timedelta(hours=ncfg.get("max_age_hours", 36)):
                continue
            if warm and (age is None or age > dt.timedelta(hours=3)):
                continue
            if kind == "harvest" and not hot.search(it["title"]) and not topic_re_news.search(it["title"]):
                continue
            level = HIGH if kind in ("brand", "big") or hot.search(it["title"]) else LOW
            alerts.append(Alert(level, "news", f"n:{k}", f"[{ed['lang']}] {it['title']} ({it['date'][5:16]}) {it['link']}"))
    st["seen"] = seen.tail(ncfg.get("seen_max", 80000))
    return alerts


# ---------------------------------------------------------------- forum
TOPIC_RE = re.compile(r'<span id="msg_\d+"><a href="[^"]*topic=(\d+)\.0">([^<]+)</a>')


TROUBLE_RE = re.compile(r"scam|not pay|won.?t pay|withdraw|locked|frozen|confiscat|kyc|stuck|delay|exit|hack|"
                        r"rigged|closed|shut|disappear|stole|stolen|refus|ban+ed|blocked|missing|lost", re.I)


def ninjastic_topics(http, board):
    """New threads on a BitcoinTalk board from the Ninjastic archive (it mirrors every post within minutes).
    Used when BitcoinTalk itself answers a cloud server with a bot check. [(topic id, title)], newest first."""
    d = http.json(f"https://api.ninjastic.space/posts?board={board}&limit=100", timeout=15)
    data = d.get("data") or {}
    rows = data.get("posts") if isinstance(data, dict) else data
    out, seen_t = [], set()
    for r in rows or []:
        title, tid = str(r.get("title") or "").strip(), str(r.get("topic_id") or "")
        if not tid or tid in seen_t or re.match(r"^re\s*:", title, re.I):
            continue  # replies: only a thread's opening post names a new story
        seen_t.add(tid)
        out.append((tid, title))
    return out


def check_forum(cfg, state, http, t, budget=None):
    fcfg = cfg.get("forum", {})
    st = state.setdefault("forum", {"seen": [], "hits": {}})
    seen = Seen(st.get("seen", []))
    first_run = not seen
    brands = [b.lower() for b in fcfg.get("brands", [])]
    brand_res = [(b, re.compile(r"(?<![a-z0-9])" + re.escape(b) + r"(?![a-z0-9])")) for b in brands]
    words = re.compile("|".join(fcfg.get("words", ["withdraw", "scam", "hack", "frozen", "rigged"])), re.I)
    alerts = []
    got_any = False
    for board in fcfg.get("boards", [83]):
        bid, pages = (board, 1) if isinstance(board, int) else (board["id"], board.get("pages", 1))
        for p in range(pages):
            topics = []
            if not st.get("direct_blocked") or t - parse_iso(st["direct_blocked"]) > dt.timedelta(hours=6):
                try:
                    h = http.get(f"https://bitcointalk.org/index.php?board={bid}.{p * 40}", timeout=12).text
                    topics = TOPIC_RE.findall(h)
                    if topics:
                        st.pop("direct_blocked", None)
                    else:
                        st["direct_blocked"] = iso(t)  # a bot check instead of the board: use the archive for a while
                except Exception as e:
                    log(f"forum {bid}: {e}")
                time.sleep(1)
            if not topics and p == 0:
                try:
                    topics = ninjastic_topics(http, bid)
                except Exception as e:
                    log(f"forum archive {bid}: {e}")
            got_any = got_any or bool(topics)
            for tid, title in topics:
                title = html.unescape(title).strip()
                if tid in seen:
                    continue
                seen.add(tid)
                if first_run:
                    continue
                tl = title.lower()
                brand = next((b for b, rx in brand_res if rx.search(tl)), None)
                scam_board = bid in fcfg.get("scam_boards", [83])
                trouble = TROUBLE_RE.search(title)
                gambling = re.search(r"casino|gambl|bet|dice|slots?|poker|sportsbook|crash|plinko|bankroll", tl)
                if not brand and not (scam_board and (words.search(title) or gambling)) and not (gambling and trouble):
                    continue
                if not brand:
                    alerts.append(Alert(HIGH if scam_board and trouble and gambling else LOW, "forum", f"bt:{tid}",
                                        f"BitcoinTalk: {title} https://bitcointalk.org/index.php?topic={tid}.0"))
                    continue
                url = f"https://bitcointalk.org/index.php?topic={tid}.0"
                if brand:
                    hits = [x for x in st["hits"].get(brand, []) if t - parse_iso(x) < dt.timedelta(days=7)]
                    if scam_board:
                        hits.append(iso(t))
                    st["hits"][brand] = hits
                    many = len(hits) >= fcfg.get("repeat_threshold", 2)
                    level = HIGH if (scam_board and many) or (scam_board and words.search(title) and fcfg.get("brand_scam_is_high", True)) else LOW
                    extra = f" ({len(hits)} scam threads on {brand} this week)" if many else ""
                    alerts.append(Alert(level, "forum", f"bt:{tid}", f"BitcoinTalk: {title}{extra} {url}"))
                else:
                    alerts.append(Alert(LOW, "forum", f"bt:{tid}", f"BitcoinTalk: {title} {url}"))
    st["seen"] = seen.tail(12000)
    if not got_any:
        raise RuntimeError("forum boards could not be read")
    return alerts


# ---------------------------------------------------------------- pages
PAGE_SKIP_RE = re.compile(r"facebook\.com|twitter\.com|//x\.com|linkedin\.com|instagram\.com|youtube\.com|youtu\.be|whatsapp|"
                          r"t\.me/share|tiktok\.com|^mailto:|^javascript:|^tel:|/log-?in\b|/sign-?in\b|/search\b|/cookie|/privacy|"
                          r"/accessib|/sitemap|/contact|/terms|/legal\b|/rss\b|\.(css|js|png|jpe?g|gif|svg|ico|woff2?)(\?|$)", re.I)
# gambling words in the languages of the watched bodies (police, prosecutors and tax offices publish on everything)
PAGE_BEAT_RE = re.compile(
    r"casino|gambl|betting|\bbets?\b|bookmak|sportsbook|wager|lotter|loter|slot machine|poker|igaming|sweepstake|prediction market|"
    r"match[- ]fixing|gaming licen|kasino|kasyno|casin[oò]|cassino|kaszin|apuesta|aposta|jogos? de azar|juegos? de azar|"
    r"juego (online|ilegal)|azar|jeux d.argent|paris sportifs?|jeux en ligne|gl[uü]cksspiel|sportwett|wettb[uü]ro|gokken|gokk|"
    r"kansspel|spelbolag|spellicens|olagligt spel|pengespill|rahapeli|hazard|\bbahis|kumar|judi|togel|sabong|pogo\b|e-sabong|"
    r"c[oờ] b[aạ]c|đánh bạc|พนัน|การพนัน|カジノ|賭博|ギャンブル|카지노|도박|赌|賭|博彩|казино|азартн|букмекер|ставк|"
    r"قمار|مراهنات|जुआ|सट्टा|জুয়া|জুয়া|τζόγο|στοίχημα|qumar|loto\b|tombola|crypto|cripto|krypto|bitcoin|stablecoin|"
    r"money launder|lavado|branqueamento|blanchiment|geldw[aä]sche|witwas", re.I)
GENERIC_LINK_RE = re.compile(r"^(read more|more|details?|view|here|learn more|continue|weiterlesen|mehr|lees (meer|verder)|"
                             r"leer m[aá]s|ver m[aá]s|saiba mais|leia mais|lire la suite|en savoir plus|l[aä]s mer|"
                             r"czytaj (więcej|dalej)|więcej|devam[ıi]|подробнее|далее|selengkapnya|pdf|download|»|›|>+|\.\.\.)?[\s»›>.]*$", re.I)


def page_links(p, h, beat_re=None):
    """Links on a watched page. The address or the link text must match link_pattern and, when the page
    has one, text_pattern too. A general body (beat) only counts links with a gambling word or a watched
    brand. "Read more" links are named after the address, so the AI has something to judge."""
    rx = re.compile(p.get("link_pattern") or ".", re.I)
    tx = re.compile(p["text_pattern"], re.I) if p.get("text_pattern") else None
    links, got = [], set()
    for _, href, text in re.findall(r"""<a\b[^>]*?\bhref=(["'])([^"'#]+)\1[^>]*>(.*?)</a>""", h, re.S | re.I):
        href = html.unescape(href).strip()
        if PAGE_SKIP_RE.search(href):
            continue
        text = re.sub(r"<[^>]+>|\s+", " ", html.unescape(text)).strip()
        full = urllib.parse.urljoin(p["url"], href)
        if full in got or not full.startswith("http"):
            continue
        slug = urllib.parse.unquote(urllib.parse.urlparse(full).path.rstrip("/").rsplit("/", 1)[-1])
        slug = re.sub(r"\.(html?|aspx?|php|pdf)$", "", slug, flags=re.I)
        slug = re.sub(r"[-_+]+", " ", slug).strip()
        if GENERIC_LINK_RE.match(text) or len(text) < 8:
            if len(slug) < 8 or slug.isdigit():
                if p.get("link_pattern") in (None, "", "."):
                    continue  # nothing to read in it: a menu arrow, a page number
            else:
                text = slug
        if not (rx.search(full) or rx.search(text)):
            continue
        if tx and not (tx.search(text) or tx.search(full)):
            continue
        if p.get("beat") and not (PAGE_BEAT_RE.search(text + " " + slug) or (beat_re is not None and beat_re.search(text))):
            continue
        got.add(full)
        links.append((full, text[:160]))
    return links


def load_pages(cfg, base_dir="."):
    """Pages from config.yaml (first, hand-tuned) plus the long list in pages_global.txt."""
    pcfg = cfg.get("pages", {}) or {}
    pages = list(pcfg.get("list", []))
    names = {p["name"] for p in pages}
    path = os.path.join(base_dir, pcfg["file"]) if pcfg.get("file", "pages_global.txt") else None
    if path and os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [x.strip() for x in line.split("|")]
            if len(parts) < 2 or not parts[1].startswith("http") or parts[0] in names:
                continue
            opts = parts[2].split() if len(parts) > 2 else []
            pg = {"name": parts[0], "url": parts[1], "link_pattern": ".", "beat": "beat" in opts, "high": "high" in opts}
            for o in opts:
                if o.startswith("p="):
                    pg["link_pattern"] = o[2:]
            names.add(parts[0])
            pages.append(pg)
    return pages


def check_pages(cfg, state, http, t, budget=None, base_dir="."):
    """Regulator, police, prosecutor and court pages around the world: alert on new links.
    Read in rotation (pages.per_run each cycle), so every page is seen several times an hour."""
    pcfg = cfg.get("pages", {}) or {}
    pages = load_pages(cfg, base_dir)
    if not pages:
        return []
    st = state.setdefault("pages", {})
    fails = state.setdefault("pages_fail", {})
    alerts = []
    batch = rotate(pages, state.setdefault("cursors", {}), "pages", pcfg.get("per_run", 60))

    def one(p):
        if budget and not budget.ok(14):
            return p, None, "budget"
        try:
            r = http.get(p["url"], timeout=pcfg.get("timeout_s", 12))
            if not r.ok or len(r.text) < 500:
                return p, None, f"http {r.status_code}"
            return p, r.text, None
        except Exception as e:
            return p, None, type(e).__name__

    with ThreadPoolExecutor(pcfg.get("threads", 12)) as ex:
        results = list(ex.map(one, batch))
    sigs = state.setdefault("pages_sig", {})
    beat_re = outlet_terms(cfg)[0]
    ok = 0
    for p, h, err in results:
        if err == "budget":
            continue
        if not h:
            fails[p["name"]] = fails.get(p["name"], 0) + 1
            continue
        ok += 1
        fails.pop(p["name"], None)
        links = page_links(p, h, beat_re)
        sig = hashlib.sha1("|".join([p["url"], p.get("link_pattern") or ".", p.get("text_pattern", ""), str(bool(p.get("beat")))]).encode()).hexdigest()[:10]
        # first read of a page, or its address or patterns changed: record, do not alert
        first = p["name"] not in st or sigs.get(p["name"]) != sig
        sigs[p["name"]] = sig
        old = set() if first else set(st.get(p["name"], []))
        cur = {l for l, _ in links}
        fresh = [(l, txt) for l, txt in links if l not in old]
        if not first and len(fresh) > max(8, len(cur) // 2):
            fresh = []  # the whole page changed at once: a redesign, not 30 enforcement actions
        if not first:
            for l, txt in fresh:
                alerts.append(Alert(HIGH if p.get("high") else LOW, "pages", f"pg:{l}",
                    f"{p['name']}: new item: {txt or l} {l}"))
        st[p["name"]] = sorted(old | cur)[-1500:]
    for gone in [n for n in list(st) if n not in {p["name"] for p in pages}]:
        st.pop(gone, None)
        sigs.pop(gone, None)
        fails.pop(gone, None)
    dead = sum(1 for n, c in fails.items() if c >= 3)
    state["pages_stats"] = {"watched": len(pages), "failing": dead}
    print(f"pages: {ok} of {len(batch)} read this cycle, {len(pages)} watched, {dead} not answering")
    if batch and not ok and not any(e == "budget" for _, _, e in results):
        raise RuntimeError("no watched page could be read")
    return alerts


# ---------------------------------------------------------------- courts and filings
FEDREG_PI_RE = re.compile(r"event contract|prediction market|gambl|gaming|wager|sweepstake|betting|sports book|sportsbook|lotter", re.I)
PACER_SKIP_RE = re.compile(r"pro hac|appearance|summons|certificate|scheduling|extension of time|to extend|referring|referral|clerk|disclosure statement|"
                           r"filing fee|minute (order|entry)|set/reset|waiver of service|seal|exhibit|declaration|affidavit|letter|notice \(other\)|"
                           r"consent to|electronic notice|transcript|mail returned|substitut|withdraw as attorney|pretrial|status report|~util", re.I)
PACER_DOC_RE = re.compile(r"complaint|notice of removal|petition|indictment|information|order|opinion|judgment|injunction|restraining|"
                          r"motion to dismiss|summary judgment|compel arbitration|notice of appeal|consent decree|settlement|"
                          r"dismissal|verdict|plea|sentenc|class certif|multidistrict|transfer", re.I)


def pacer_feeds(ccfg, st, seen, http, t, cur, budget=None):
    """The federal courts' own filing feeds (every docket entry of the last day, per court), read directly:
    a new suit or order in a case that names a watched company is seen 30 to 90 minutes after it is filed,
    hours before the docket archive or any outlet has it. A few courts per cycle, in rotation."""
    names = ccfg.get("pacer_names") or []
    courts = ccfg.get("pacer_courts") or []
    if not names or not courts:
        return []
    name_re = re.compile(r"(?<![A-Za-z])(" + "|".join(re.escape(n) for n in names) + r")(?![A-Za-z])", re.I)
    alerts = []
    for court in rotate(courts, cur, "pacer", ccfg.get("pacer_per_run", 5)):
        if budget and not budget.ok(25):
            break
        try:
            # the appeals courts (ca4, cadc...) run another system with its own feed; the entries have the same shape
            path = "cmecf/servlet/TransportRoom?servlet=RSSGenerator" if re.match(r"ca(\d+|dc|fc)$", court) else "cgi-bin/rss_outside.pl"
            r = http.get(f"https://ecf.{court}.uscourts.gov/{path}", retry=False, timeout=20)
            r.raise_for_status()
            body = r.text
        except Exception as e:
            log(f"pacer: {type(e).__name__}")
            continue
        first = "pacer:" + court not in st.setdefault("queries", [])
        if first:
            st["queries"] = (st["queries"] + ["pacer:" + court])[-300:]
        for item in re.findall(r"<item>(.*?)</item>", body, re.S):
            title = html.unescape(re.sub(r"<!\[CDATA\[|\]\]>", "", (re.search(r"<title>(.*?)</title>", item, re.S) or [0, ""])[1])).strip()
            if not name_re.search(title):
                continue
            desc = html.unescape(html.unescape(re.sub(r"<!\[CDATA\[|\]\]>", "", (re.search(r"<description>(.*?)</description>", item, re.S) or [0, ""])[1])))
            doc = (re.search(r"\[([^\]]{3,120})\]", desc) or [0, ""])[1].strip()
            link = html.unescape((re.search(r"<link>(.*?)</link>", item, re.S) or [0, ""])[1]).strip()
            case = (re.match(r"\S+", title) or [""])[0]
            d = parse_any_date((re.search(r"<pubDate>(.*?)</pubDate>", item, re.S) or [0, ""])[1])
            # the day is part of the key: the second "Opinion and Order" in a case has the same name as the first
            k = "pc:" + hashlib.sha1(f"{court}|{case}|{doc.lower()}|{d.date().isoformat() if d else ''}".encode()).hexdigest()[:14]
            if k in seen:
                continue
            seen.add(k)
            if first or not doc or PACER_SKIP_RE.search(doc) or not PACER_DOC_RE.search(doc):
                continue
            when = f" Filed {d.day} {d:%b %Y}." if d else ""
            alerts.append(Alert(LOW, "pages", "court:" + k, f"US FEDERAL COURT FILING ({court.upper()}): {title[:170]}: {doc}.{when} {link}"))
    return alerts


def check_courts(cfg, state, http, t, budget=None):
    """Primary documents, before any outlet writes them up:
    - new US federal court cases naming a watched company (CourtListener's RECAP archive of PACER dockets),
    - new Federal Register documents (CFTC, FinCEN, Treasury rules and notices) on the beat.
    One search per cycle in rotation, because the court search is slow."""
    ccfg = cfg.get("courts", {}) or {}
    st = state.setdefault("courts", {"seen": []})
    if st.get("v") != 2:
        st["v"], st["queries"] = 2, []  # cases are now remembered by docket: every search records once more first
    seen = Seen(st.get("seen", []))
    alerts = []
    cur = state.setdefault("cursors", {})
    again = st.pop("retry", None)
    if again and again.get("q") in ccfg.get("recap", []):
        todo = [again["q"]]  # the rotation waits one cycle
    else:
        again = None
        todo = rotate(ccfg.get("recap", []), cur, "recap", ccfg.get("recap_per_run", 1))
    for q in todo:
        if budget and not budget.ok(35):
            break
        qk = hashlib.sha1(q.encode()).hexdigest()[:8]
        first = qk not in st.setdefault("queries", [])
        try:
            r = http.get("https://www.courtlistener.com/feed/search/?q=" + urllib.parse.quote(q) + "&type=r&order_by=dateFiled+desc",
                         retry=False, timeout=ccfg.get("timeout_s", 30))
            r.raise_for_status()
            items = parse_feed(r.text)
        except Exception as e:
            n = (again or {}).get("n", 0) + 1
            if n <= 2:
                st["retry"] = {"q": q, "n": n}  # slow the first time, cached after: ask again next cycle
            else:
                log(f"courts: {type(e).__name__}")
            continue
        st["ok"] = iso(t)
        if not items:
            continue
        st["queries"] = (st["queries"] + [qk])[-200:] if first else st["queries"]
        names = [w.strip().strip('"') for w in re.split(r"\s+OR\s+", q)]
        by_name = all(" " not in n for n in names)
        for it in items[:25]:
            dk = re.search(r"/docket/(\d+)/", it["link"] or "")
            k = "c:d" + dk.group(1) if dk else "c:" + hashlib.sha1((it["link"] or it["title"]).encode()).hexdigest()[:14]
            if k in seen:
                continue
            seen.add(k)
            d = parse_any_date(it["date"])
            if first or (d and t - d > dt.timedelta(days=ccfg.get("max_age_days", 10))):
                continue
            blob = (it["title"] + " " + it.get("summary", "")).lower()
            if by_name and not any(n.lower() in blob for n in names):
                continue  # the name only appears somewhere deep in a document: not a case about it
            when = f" Latest filing {d.day} {d:%b %Y}." if d else ""
            note = cut(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(html.unescape(it.get("summary", ""))))).strip(), 160)
            link = re.sub(r"(/docket/\d+/)\d+/", r"\1", it["link"] or "")  # the case page, not one document in it
            alerts.append(Alert(LOW, "pages", f"court:{k}",
                                f"US FEDERAL COURT DOCKET: {it['title'][:180]}.{when} "
                                + (f"{note} " if note else "") + f"Found by docket search for {q}. {link}"))
    if due(state.setdefault("jobs", {}), "fedreg", t, ccfg.get("fedreg_every_minutes", 120)):
        for term in ccfg.get("federal_register", []):
            if budget and not budget.ok(15):
                break
            try:
                res = http.json("https://www.federalregister.gov/api/v1/documents.json?conditions%5Bterm%5D="
                                + urllib.parse.quote(term) + "&order=newest&per_page=20", timeout=15).get("results") or []
            except Exception as e:
                log(f"fedreg: {type(e).__name__}")
                continue
            first = "fr:" + term not in st.setdefault("queries", [])
            if first:
                st["queries"] = (st["queries"] + ["fr:" + term])[-200:]
            for x in res:
                k = "fr:" + str(x.get("document_number"))
                if k in seen:
                    continue
                seen.add(k)
                d = parse_any_date(x.get("publication_date") or "")
                if first or (d and t - d > dt.timedelta(days=7)):
                    continue
                ag = ", ".join(a.get("name") or a.get("raw_name") or "" for a in (x.get("agencies") or [])[:2])
                alerts.append(Alert(LOW, "pages", f"fedreg:{k}",
                                    f"FEDERAL REGISTER ({x.get('type') or 'document'}, {ag}): {str(x.get('title') or '')[:200]}. "
                                    f"Published {x.get('publication_date')}. {x.get('html_url') or ''}"))
        try:  # documents on public inspection: readable one working day before they are published
            res = http.json("https://www.federalregister.gov/api/v1/public-inspection-documents/current.json", timeout=20).get("results") or []
        except Exception as e:
            log(f"fedreg: {type(e).__name__}")
            res = []
        first = "frpi" not in st.setdefault("queries", [])
        if first and res:
            st["queries"] = (st["queries"] + ["frpi"])[-200:]
        for x in res:
            k = "frpi:" + str(x.get("document_number"))
            if k in seen:
                continue
            seen.add(k)
            title = str(x.get("title") or "")
            if first or not FEDREG_PI_RE.search(title):
                continue
            ag = ", ".join(a.get("name") or a.get("raw_name") or "" for a in (x.get("agencies") or [])[:2])
            alerts.append(Alert(LOW, "pages", k, f"FEDERAL REGISTER, NOT YET PUBLISHED ({x.get('type') or 'document'}, {ag}): {title[:200]}. "
                                                 f"On public inspection, to be published {x.get('publication_date')}. "
                                                 f"{x.get('pdf_url') or x.get('html_url') or ''}"))
    alerts += pacer_feeds(ccfg, st, seen, http, t, state.setdefault("cursors", {}), budget)
    st["seen"] = seen.tail(20000)
    st.setdefault("ok", iso(t))
    if ccfg.get("recap") and t - parse_iso(st["ok"]) > dt.timedelta(hours=8):
        raise RuntimeError("the court archive has not answered for 8 hours")
    return alerts


# ---------------------------------------------------------------- chain watcher
RPC = {
    "eth": "https://ethereum-rpc.publicnode.com",
    "polygon": "https://polygon-bor-rpc.publicnode.com",
    "bsc": "https://bsc-rpc.publicnode.com",
    "arbitrum": "https://arbitrum-one-rpc.publicnode.com",
    "base": "https://base-rpc.publicnode.com",
    "optimism": "https://optimism-rpc.publicnode.com",
    "etherlink": "https://node.mainnet.etherlink.com",
}
TOPIC = {
    "Transfer": "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef",
    "OwnershipTransferred": "0x8be0079c531659141344cd1fd0a4f28419497f9722a3daafe3b4186f6b6457e0",
    "RoleGranted": "0x2f8788117e7eff1d82e926ec794901d17c78024a50270940304540a733656f0d",
    "RoleRevoked": "0xf6391f5c32d9c69d2a47ea670b442974b53935d1edc7fd64eb21e047a839171b",
    "Upgraded": "0xbc7cd75a20ee27fd9adebab32041f755214dbc6bffa90cc0225b39da2e5c2d3b",
    "AdminChanged": "0x7e644d79422f17c01e4894b5f4f588d331ebfa28653d42ae832dc59e38c9798f",
    "Paused": "0x62e78cea01bee320cd4e420270b5ea74000d11b0c9f74754ebdbfc544b05a258",
    "Unpaused": "0x5db9ee0a495bf2e6ff9c91a7834c1ba4fdd244a5e8aa4e537bd38aeae4b073aa",
    "BeaconUpgraded": "0x1cf3b03a6cf19fa2baba4df148e9dcabedea7f8a5c07840e207e5c089be95d3e",
}
ADMIN_TOPICS = {v: k for k, v in TOPIC.items() if k != "Transfer"}
# major tokens per chain: address -> (symbol, decimals, usd per unit or None = use native price)
MAJOR = {
    "eth": {"0xdac17f958d2ee523a2206206994597c13d831ec7": ("USDT", 6, 1), "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48": ("USDC", 6, 1),
            "0x6b175474e89094c44da98b954eedeac495271d0f": ("DAI", 18, 1), "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2": ("WETH", 18, None)},
    "polygon": {"0xc2132d05d31c914a87c6611c10748aeb04b58e8f": ("USDT", 6, 1), "0x3c499c542cef5e3811e1192ce70d8cc03d5c3359": ("USDC", 6, 1),
                "0x2791bca1f2de4661ed88a30c99a7a9449aa84174": ("USDC.e", 6, 1), "0x8f3cf7ad23cd3cadbd9735aff958023239c6a063": ("DAI", 18, 1),
                "0x7ceb23fd6bc0add59e62ac25578270cff1b9f619": ("WETH", 18, None)},
    "bsc": {"0x55d398326f99059ff775485246999027b3197955": ("USDT", 18, 1), "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d": ("USDC", 18, 1)},
    "arbitrum": {"0xfd086bc7cd5c481dcc9c85ebe478a1c0b69fcbb9": ("USDT", 6, 1), "0xaf88d065e77c8cc2239327c5edb3a432268e5831": ("USDC", 6, 1),
                 "0x82af49447d8a07e3bd95bd0d56f35241523fbab1": ("WETH", 18, None)},
    "base": {"0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": ("USDC", 6, 1), "0x4200000000000000000000000000000000000006": ("WETH", 18, None)},
    "optimism": {"0x0b2c639c533813f4aa9d7837caf62653d097ff85": ("USDC", 6, 1), "0x94b008aa00579c1307b0ef2c499ad98a8ce58e58": ("USDT", 6, 1),
                 "0x4200000000000000000000000000000000000006": ("WETH", 18, None)},
    "etherlink": {"0x796ea11fa2dd751ed01b53c372ffdb4aaa8f00f9": ("USDC", 6, 1), "0x2c03058c8afc06713be23e58d2febc8337dbfe6a": ("USDT", 6, 1),
                  "0x6bde51212203ae5d592cc5180da2abbd41c922de": ("USDSM", 18, 1)},
}
EXPLORER = {"eth": "https://etherscan.io", "polygon": "https://polygonscan.com", "bsc": "https://bscscan.com",
            "arbitrum": "https://arbiscan.io", "base": "https://basescan.org", "optimism": "https://optimistic.etherscan.io",
            "etherlink": "https://explorer.etherlink.com"}


# Where the free node refuses log searches outright, the chain's own public node is asked instead.
RPC_LOGS = {"arbitrum": "https://arb1.arbitrum.io/rpc"}
# The free nodes only search the latest ~10,000 blocks for logs (older ones need a paid key).
CHAIN_WINDOW = {"eth": 9500, "bsc": 9500, "optimism": 9500}


RPC_WAITS = {}  # chain -> times a busy node made a request wait, this run


def rpc(http, chain, method, params, logs=False):
    url = RPC_LOGS.get(chain, RPC[chain]) if method == "eth_getLogs" or logs else RPC[chain]
    j = None
    for wait in (1.5, 3.0, 0):
        r = getattr(http, "rpc_post", http.post)(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=12)
        try:
            j = r.json() if r.status_code not in (429, 502, 503) else None
        except ValueError:
            j = None  # a busy node answers with an empty or HTML page
        if isinstance(j, dict):
            break
        if wait:
            with LOCK:
                RPC_WAITS[chain] = RPC_WAITS.get(chain, 0) + 1
            time.sleep(wait)  # asked too fast: a short pause, then the same request again
    if not isinstance(j, dict):
        raise RuntimeError(f"{chain} {method}: rate limited")
    if "error" in j:
        raise RuntimeError(f"{chain} {method}: {j['error'].get('message', j['error'])}")
    return j["result"]


def pad(a):
    return "0x" + a.lower().replace("0x", "").rjust(64, "0")


def unpad(t):
    return "0x" + t[-40:]


def eth_price(http):
    try:
        d = http.json("https://api.geckoterminal.com/api/v2/simple/networks/eth/token_price/0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2")
        return float(list(d["data"]["attributes"]["token_prices"].values())[0])
    except Exception:
        return 0.0


def watched_evm(cfg, state, base_dir="."):
    """chain -> {address: name} for every EVM wallet we watch (pinned, csv, discovered)."""
    pinned, disc = load_wallets(cfg, state, base_dir)
    out = {}
    for w in pinned + disc:
        if w["chain"] in RPC:
            out.setdefault(w["chain"], {})[w["address"].lower()] = (w["name"], w.get("kind", "hot"), float(w.get("min_usd") or 0))
    now = dt.datetime.now(dt.timezone.utc)
    sus = state.setdefault("suspects", {})
    for key in [k for k, v in sus.items() if parse_iso(v["until"]) < now]:
        del sus[key]
    for key, v in sus.items():
        chain, addr = key.split(":", 1)
        if chain in RPC and addr not in out.get(chain, {}) and not is_infra(addr):
            out.setdefault(chain, {})[addr] = (v["name"], "suspect", 10000.0)
    return out


def fan_in(state, moves, t, cfg):
    """A new wallet receiving big money from two or more different watched wallets is the
    clearest hack shape (Betmode, Nov 17: two bankrolls, then 20 operator wallets, one receiver)."""
    rec = state.setdefault("receivers", {})
    for k in [k for k, v in rec.items() if t - parse_iso(v["last"]) > dt.timedelta(hours=12)]:
        del rec[k]
    out = []
    min_total = cfg.get("chains", {}).get("fan_in_min_usd", 50_000)
    for chain, src, dst, usd, fresh, name in moves:
        if not fresh:
            continue
        r = rec.setdefault(f"{chain}:{dst}", {"sources": {}, "total": 0, "first": iso(t), "last": iso(t), "sent": False})
        r["sources"][src] = name
        r["total"] += usd
        r["last"] = iso(t)
    for key, r in rec.items():
        if not r["sent"] and len(r["sources"]) >= 2 and r["total"] >= min_total:
            r["sent"] = True
            chain, dst = key.split(":", 1)
            names = ", ".join(sorted(set(r["sources"].values()))[:6])
            out.append(Alert(HIGH, "chain", f"fan:{key}",
                f"POSSIBLE HACK: a brand-new wallet got ${r['total']:,.0f} from {len(r['sources'])} watched casino wallets "
                f"within hours ({names}) on {chain}. {EXPLORER.get(chain, '')}/address/{dst}"))
    return out


def scan_logs(http, chain, frm, to, address, topics, step=2000):
    logs = []
    b = frm
    while b <= to:
        e = min(to, b + step - 1)
        logs += rpc(http, chain, "eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(e), "address": address, "topics": topics}])
        b = e + 1
    return logs


def deposit_drops(cfg, state, watched, t):
    """Once a day: a hot wallet whose deposits yesterday fell below drop_share of its 7-day average."""
    ccfg = cfg.get("chains", {})
    share, min_avg = ccfg.get("deposit_drop_share", 0.25), ccfg.get("deposit_min_avg_usd", 50000)
    flows = state.setdefault("flows", {})
    out = []
    y = (t - dt.timedelta(days=1)).strftime("%Y-%m-%d")
    prior = [(t - dt.timedelta(days=d)).strftime("%Y-%m-%d") for d in range(2, 9)]
    since = state.setdefault("flow_since", {})
    checked = state.setdefault("flow_checked", {})
    for key, rec in flows.items():
        since.setdefault(key, min(rec, default=f"{t:%Y-%m-%d}"))
        for d in [d for d in rec if d < prior[-1]]:
            del rec[d]  # keep 8 days
        if checked.get(key) == y or since[key] > prior[-1]:
            continue  # already checked today, or less than 8 days of history
        state["flow_checked"][key] = y
        avg = sum(rec.get(d, 0) for d in prior) / 7
        got = rec.get(y, 0)
        if avg >= min_avg and got < avg * share:
            chain, addr = key.split(":", 1)
            name = watched.get(chain, {}).get(addr, ("?",))[0]
            out.append(Alert(HIGH, "chain", f"flow:{key}:{y}",
                f"DEPOSITS COLLAPSED: {name} received ${got:,.0f} on {y}, down {1 - got / avg:.0%} from its 7-day average "
                f"of ${avg:,.0f} a day ({chain}). {EXPLORER.get(chain, '')}/address/{addr}"))
    # Feed health: several unrelated casinos never stop taking deposits on the same day.
    # If that is what the data says, our data source broke: one quiet line, no alerts.
    feed_min = ccfg.get("deposit_outage_min", 3)
    if len(out) >= feed_min:
        chains = sorted({a.key.split(":")[1] for a in out})
        return [Alert(LOW, "chain", f"feed:deposits:{y}",
                      f"DATA FEED: deposit data came back empty for {len(out)} casino wallets on {y} "
                      f"({', '.join(CHAIN_NAMES.get(c, c) for c in chains)}). Probably our data source, not the casinos.")]
    return out


CHAIN_STEP = {"etherlink": 500}  # blocks per log request where the node allows fewer than 2,000
# Blocks left unread behind the newest one (about 15 seconds' worth). Public nodes sit behind load balancers:
# the server that answers the log search is often a few blocks behind the one that gave the newest block,
# and refuses a search that reaches past its own.
CHAIN_LAG = {"eth": 2, "polygon": 8, "bsc": 40, "arbitrum": 60, "base": 8, "optimism": 8, "etherlink": 8}


# Roughly how many blocks each chain makes in five minutes (measured from a GitHub server, Dec 2026).
CHAIN_5MIN = {"eth": 25, "polygon": 220, "bsc": 670, "arbitrum": 1040, "base": 1500, "optimism": 150, "etherlink": 230}


def balance_at(http, chain, token, holder, block, head):
    """Token balance of `holder` right after `block`. A transfer read hours late must be measured against
    the balance of that moment: against today's balance every old payout looks like 100% of it. Free nodes
    forget old balances, so for a recent block the current balance stands in; for an old one this raises."""
    call = {"to": token, "data": "0x70a08231" + pad(holder)[2:]}
    try:
        return int(rpc(http, chain, "eth_call", [call, hex(block)]), 16)
    except Exception:
        if head - block > 2 * CHAIN_5MIN.get(chain, 300):
            raise
        return int(rpc(http, chain, "eth_call", [call, "latest"]), 16)


def funded_then_paid(http, chain, token, holder, block, head, step):
    """True when the money leaving `holder` had only just been put there: in the two hours before `block`
    it received at least 80% of what it sent. That is a pass-through contract doing its job (a treasury
    tops it up, it pays out in chunks until it is empty again), not a drain."""
    span = 24 * CHAIN_5MIN.get(chain, 300)
    if chain in CHAIN_WINDOW:  # these nodes only search their latest blocks
        span = min(span, CHAIN_WINDOW[chain] - 200 - max(0, head - block))
    if span <= 0:
        return False
    frm = block - span
    came = sum(int(l["data"], 16) for l in scan_logs(http, chain, frm, block, token, [TOPIC["Transfer"], None, pad(holder)], step))
    left = sum(int(l["data"], 16) for l in scan_logs(http, chain, frm, block, token, [TOPIC["Transfer"], pad(holder)], step))
    return left > 0 and came >= 0.8 * left


NODE_BEHIND = ("beyond current head", "invalid block range", "header not found", "unknown block")  # what nodes say then


def chain_step(state, chain, t):
    """Blocks per log request for this chain. A size lowered after a node complained is tried at full size
    again a day later, so one bad hour never slows a chain for good."""
    steps = state.setdefault("chain_step", {})
    full = CHAIN_STEP.get(chain, 2000)
    rec = steps.get(chain)
    if not isinstance(rec, dict) or t - parse_iso(rec["at"]) > dt.timedelta(hours=24):
        steps.pop(chain, None)
        return full
    return max(50, min(full, int(rec["n"])))


def chain_gap(state, chain, blocks, t):
    g = state.setdefault("chain_gaps", {}).get(chain)
    state["chain_gaps"][chain] = {"blocks": blocks + (g["blocks"] if g else 0), "at": iso(t)}


def check_chains(cfg, state, http, t, budget=None, base_dir="."):
    """Per chain, new blocks since last run:
    - big stablecoin/WETH outflows from any watched wallet; HIGH when the receiver
      is a fresh address or a known mixer/bridge (classic hot wallet hack shape)
    - admin events on watched contracts (owner/role change, upgrade, pause)
    - a watched contract sending out most of a token balance (Betfin LP drain shape)
    Blocks are read in spans; the place is kept after every finished span, so a cycle that runs out of
    time, or a node that fails half-way, costs nothing: the next cycle reads on from there."""
    ccfg = cfg.get("chains", {})
    st = state.setdefault("chainwatch", {})
    alerts = []
    watched = watched_evm(cfg, state, base_dir)
    contracts = {}
    for c in cfg.get("contracts", []):
        contracts.setdefault(c["chain"], []).append(c)
    mixers = {k.lower(): v for k, v in (ccfg.get("mixers") or {}).items()}
    min_usd = ccfg.get("outflow_min_usd", 250000)
    fresh_max = ccfg.get("fresh_max_txs", 3)
    ethp = None
    moves = []
    hist_all = state.setdefault("outhist", {})
    chains = [c for c in RPC if c in watched or c in contracts]
    max_run = ccfg.get("max_blocks_per_run", 20000)
    day = f"{t:%Y-%m-%d}"
    stats = {}
    if state.get("chain_step_v") != 2:  # sizes lowered by earlier rules (a slow node, a node a few blocks behind) start afresh
        state["chain_step"], state["chain_step_v"] = {}, 2

    def span(chain, frm, to, step, undo, head):
        """Everything in blocks frm..to of one chain: (alerts, moves, deposits). Raises when the node fails."""
        nonlocal ethp
        out, mv, dep = [], [], {}
        addrs = list(watched.get(chain, {}))
        toks = list(MAJOR.get(chain, {}))
        # 1. outflows from watched wallets, major tokens, wallets OR-ed in chunks
        for i in range(0, len(addrs), 100):
            part = addrs[i:i + 100]
            for l in scan_logs(http, chain, frm, to, toks, [TOPIC["Transfer"], [pad(a) for a in part]], step):
                sym, dec, px = MAJOR[chain][l["address"].lower()]
                if px is None:
                    if ethp is None:
                        ethp = eth_price(http)
                    px = ethp
                usd = int(l["data"], 16) / 10 ** dec * px
                src, dst = unpad(l["topics"][1]), unpad(l["topics"][2])
                name, kind, wmin = watched[chain].get(src, ("?", "hot", 0))
                floor = wmin if kind in ("parked", "suspect") and wmin else min_usd
                if usd < min(floor, ccfg.get("look_min_usd", 25000)):
                    continue  # too small to matter for anyone
                tag, level, fresh, extra = "", LOW, False, ""
                if dst in mixers:
                    tag, level = f" to {mixers[dst]}", HIGH
                else:
                    try:
                        n = int(rpc(http, chain, "eth_getTransactionCount", [dst, "latest"]), 16)
                        code = rpc(http, chain, "eth_getCode", [dst, "latest"])
                        if n <= fresh_max and code in ("0x", "0x0"):
                            tag, level, fresh = f" to a FRESH address ({n} txs)", HIGH, True
                    except Exception:
                        pass
                # how much of the wallet's balance left in one go (hacks empty wallets; withdrawals don't)
                try:
                    bal = balance_at(http, chain, l["address"], src, int(l["blockNumber"], 16), head) / 10 ** dec * px
                    share = usd / (usd + bal) if usd + bal else 0
                    if share >= ccfg.get("share_urgent", 0.4) and not funded_then_paid(
                            http, chain, l["address"], src, int(l["blockNumber"], 16), head, step):
                        extra += f" [{share:.0%} OF ITS BALANCE]"
                except Exception:
                    pass
                # compared with this wallet's own payments over the last 30 days
                hk = f"{chain}:{src}"
                undo.setdefault(hk, list(hist_all[hk]) if hk in hist_all else None)
                hist = [h for h in hist_all.get(hk, []) if t - parse_iso(h[0]) < dt.timedelta(days=30)]
                biggest = max((h[1] for h in hist), default=0)
                if biggest and usd >= 3 * biggest:
                    extra += f" [{usd / biggest:.0f}X ITS BIGGEST IN 30 DAYS]"
                hist.append((iso(t), usd))
                hist_all[hk] = sorted(hist, key=lambda h: -h[1])[:20]
                if usd < floor and "OF ITS BALANCE" not in extra and not ("ITS BIGGEST" in extra and fresh) \
                        and dst not in mixers:
                    continue  # below the size bar and nothing unusual about it
                if kind == "parked":
                    level = HIGH
                elif kind == "suspect":
                    level, extra = HIGH, extra + " [SUSPECT WALLET MOVED]"
                elif not tag and usd >= ccfg.get("big_payout_usd", 2_000_000):
                    tag, level = " (possible big win payout or treasury move)", HIGH
                mv.append((chain, src, dst, usd, fresh, name))
                if fresh and usd >= ccfg.get("suspect_min_usd", 100_000):
                    state.setdefault("suspects", {}).setdefault(f"{chain}:{dst}", {
                        "name": f"New wallet that got ${usd:,.0f} from {name}", "until": iso(t + dt.timedelta(hours=72))})
                out.append(Alert(level, "chain", f"out:{l['transactionHash']}:{l['logIndex']}",
                    f"OUTFLOW: {name} sent ${usd:,.0f} {sym}{tag}{extra} on {chain}. "
                    f"{EXPLORER[chain]}/tx/{l['transactionHash']}"))
        # 1b. deposits into hot wallets: daily USD tally, used to spot a collapse in deposits (Betfin shape)
        hot = [a for a in addrs if watched[chain][a][1] not in ("parked", "suspect")]
        for i in range(0, len(hot), 100):
            part = hot[i:i + 100]
            for l in scan_logs(http, chain, frm, to, toks, [TOPIC["Transfer"], None, [pad(a) for a in part]], step):
                if len(l.get("topics", [])) < 3:
                    continue
                dst = unpad(l["topics"][2])
                if dst not in watched[chain]:
                    continue
                sym, dec, px = MAJOR[chain][l["address"].lower()]
                if px is None:
                    if ethp is None:
                        ethp = eth_price(http)
                    px = ethp
                dep[f"{chain}:{dst}"] = dep.get(f"{chain}:{dst}", 0) + int(l["data"], 16) / 10 ** dec * px
        # 2 + 3. watched contracts: all of a chain's contracts in two searches per span
        cs = {c["address"].lower(): c for c in contracts.get(chain, [])}
        if cs:
            for l in scan_logs(http, chain, frm, to, list(cs), [list(ADMIN_TOPICS)], step):
                a = l["address"].lower()
                if a not in cs:
                    continue
                ev = ADMIN_TOPICS.get(l["topics"][0], "admin event")
                out.append(Alert(HIGH, "chain", f"adm:{l['transactionHash']}:{l['logIndex']}",
                    f"CONTRACT {ev.upper()}: {cs[a]['name']} ({chain} {a[:10]}…) {EXPLORER[chain]}/tx/{l['transactionHash']}"))
            toks_of = {a: {x.lower() for x in c.get("tokens", [])} | set(MAJOR.get(chain, {})) for a, c in cs.items()}
            sent = {}
            for l in scan_logs(http, chain, frm, to, sorted(set().union(*toks_of.values())), [TOPIC["Transfer"], [pad(a) for a in cs]], step):
                a, tok = unpad(l["topics"][1]).lower(), l["address"].lower()
                if a in cs and tok in toks_of[a] and int(l["data"], 16) > 0:
                    sent.setdefault((a, tok), []).append(l)
            for (a, tok), logs in sent.items():
                c = cs[a]
                # a drain is among the biggest transfers; of equal ones the latest left the least behind
                logs.sort(key=lambda l: (-int(l["data"], 16), -int(l["blockNumber"], 16)))
                for l in logs[:5]:
                    amt = int(l["data"], 16)
                    blk = int(l["blockNumber"], 16)
                    try:
                        bal = balance_at(http, chain, tok, a, blk, head)
                    except Exception:
                        continue  # read too late to know what the contract held at that moment
                    share = amt / (amt + bal) if amt + bal else 0
                    if share >= c.get("drain_share", 0.5):
                        try:
                            if funded_then_paid(http, chain, tok, a, blk, head, step):
                                continue  # topped up and paid out again: what this contract is for
                        except Exception:
                            pass
                        sym = MAJOR.get(chain, {}).get(tok, (tok[:10],))[0]
                        # one alert per contract and day, however many transfers the money leaves in
                        out.append(Alert(HIGH, "chain", f"drain:{chain}:{a}:{day}",
                            f"CONTRACT DRAINED: {c['name']} sent {share:.0%} of its {sym} balance to {unpad(l['topics'][2])} "
                            f"on {chain}. {EXPLORER[chain]}/tx/{l['transactionHash']}"))
                        break
        return out, mv, dep

    def one(chain):
        out = []
        try:
            head = int(rpc(http, chain, "eth_blockNumber", []), 16)
            if chain in RPC_LOGS:  # the node that searches logs has its own newest block
                head = min(head, int(rpc(http, chain, "eth_blockNumber", [], logs=True), 16))
        except Exception as e:
            log(f"chain {chain}: {e}")
            record_health(state, f"chain:{chain}", False, t)
            return out
        head -= CHAIN_LAG.get(chain, 5)
        cur = st.get(chain)
        if cur is None:
            st[chain] = head
            return out
        window = min(max_run, CHAIN_WINDOW.get(chain, max_run))
        if head - cur > window:
            # Too far behind (the radar was off, or the node refused for a while). Free nodes only serve
            # recent blocks, so an older gap can never be read: the watch resumes at the oldest block that
            # can still be read, instead of asking for the same old blocks, and failing, forever.
            chain_gap(state, chain, head - cur - (window - 500), t)
            cur = st[chain] = head - (window - 500)
        step = chain_step(state, chain, t)
        flows = state.setdefault("flows", {})
        b, to, failed, back = cur + 1, head, None, 0
        t0, first = time.time(), b
        stats[chain] = lambda: (-(-(st[chain] + 1 - first) // step), time.time() - t0, head - st[chain])
        while b <= to:
            if budget and not budget.ok(8):
                break  # out of time: the place is kept, the next cycle reads on
            e = min(to, b + step - 1)
            undo = {}
            try:
                got, mv, dep = span(chain, b, e, step, undo, head)
            except Exception as ex:
                for hk, was in undo.items():  # a half-read span is read again: nothing of it is kept
                    if was is None:
                        hist_all.pop(hk, None)
                    else:
                        hist_all[hk] = was
                if back < 2 and any(w in str(ex).lower() for w in NODE_BEHIND):
                    # the node that answered has not seen the newest blocks yet: read up to a little earlier
                    # now, and the rest next cycle, instead of reading nothing at all
                    back += 1
                    to = min(to, e) - 4 * CHAIN_LAG.get(chain, 5) * back
                    continue
                failed = ex
                break
            out += got
            moves.extend(mv)
            for k, usd in dep.items():
                rec = flows.setdefault(k, {})
                rec[day] = rec.get(day, 0) + usd
            st[chain] = e
            b = e + 1
        if failed is None:
            record_health(state, f"chain:{chain}", True, t)
            return out
        msg = str(failed).lower()
        if any(w in msg for w in NODE_BEHIND):
            # the node that answered is a few blocks behind the newest block: not a fault, the next cycle reads on
            record_health(state, f"chain:{chain}", True, t)
            return out
        log(f"chain {chain}: {failed}")
        if any(w in msg for w in ("archive", "pruned", "missing trie")):
            # the node no longer serves the blocks the place points at: resume near the head
            chain_gap(state, chain, max(0, head - 300 - st[chain]), t)
            st[chain] = max(st[chain], head - 300)
            record_health(state, f"chain:{chain}", False, t)
        else:
            record_health(state, f"chain:{chain}", False, t)
            # only when the node says the request was too big; a slow or busy node is not helped by more, smaller requests
            if "rate" not in msg and any(w in msg for w in ("too large", "too many", "block range", "limit", "more than", "exceed",
                                                            "response size")):
                state["chain_step"][chain] = {"n": max(50, step // 2), "at": iso(t)}  # smaller requests for a day
        return out

    with ThreadPoolExecutor(len(chains) or 1) as ex:
        for got in ex.map(lambda c: (one(c), stats.__setitem__(c, stats[c]()) if c in stats else None)[0], chains):
            alerts += got
    seen = set()
    alerts = [a for a in alerts if not (a.key in seen or seen.add(a.key))]  # e.g. one drain alert per contract and day
    if stats:  # chain names, counts and seconds only
        print("chain watch: " + ", ".join(
            f"{c} {n} spans {sec:.0f}s" + (f" {left} blocks left" if left > 0 else "") + (f" {RPC_WAITS[c]} waits" if RPC_WAITS.get(c) else "")
            for c, (n, sec, left) in sorted(stats.items())))
    alerts += fan_in(state, moves, t, cfg)
    alerts += deposit_drops(cfg, state, watched, t)
    return alerts


# ---------------------------------------------------------------- on-chain messages
def decode_message(raw):
    """Readable text in a transaction's input (how hack negotiations happen on chain)."""
    if not raw or len(raw) < 26:
        return None
    try:
        b = bytes.fromhex(raw[2:] if raw.startswith("0x") else raw)
    except ValueError:
        return None
    try:
        s = b.decode("utf-8")
    except UnicodeDecodeError:
        return None
    printable = sum(ch.isprintable() or ch in "\n\r\t" for ch in s)
    if printable / max(len(s), 1) < 0.95 or " " not in s or len(s.strip()) < 12:
        return None
    return re.sub(r"\s+", " ", s).strip()


MSG_RE = re.compile(r"hack|exploit|return|refund|bounty|reward|white ?hat|negotiat|contact|funds|stolen|drain|%|email|telegram|"
                    r"law enforcement|police|fbi|lawsuit|deal|keep|ransom|seize", re.I)


def check_messages(cfg, state, http, t, budget=None, base_dir="."):
    """Readable messages sent to or from watched wallets (pinned + rotation)."""
    st = state.setdefault("messages", {"seen": []})
    es_key = os.environ.get("ETHERSCAN_API_KEY")  # optional: the free explorers turn cloud servers away
    if not es_key and http.resting("eth.blockscout.com"):
        raise Resting("block explorer")
    seen = Seen(st["seen"])
    pinned, disc = load_wallets(cfg, state, base_dir)
    src = ETHERSCAN_CHAIN if es_key else BLOCKSCOUT
    per_run = cfg.get("messages_per_run", 40)
    # stolen and parked money every run; casino wallets in rotation
    batch = [w for w in pinned if w["chain"] in src and w.get("kind") in ("parked", "suspect")] + \
        rotate([w for w in pinned + disc if w["chain"] in src and w.get("kind") not in ("parked", "suspect")],
               state.setdefault("cursors", {}), "messages", per_run)
    first = not seen
    alerts = []
    spam_seen = set()

    def one(w):
        if budget and not budget.ok(3):
            return w, []
        try:
            if es_key:
                d = http.json(f"https://api.etherscan.io/v2/api?chainid={ETHERSCAN_CHAIN[w['chain']]}&module=account&action=txlist"
                              f"&address={w['address']}&page=1&offset=50&sort=desc&apikey={es_key}")
                rows = d.get("result") if isinstance(d.get("result"), list) else []
                return w, [{"hash": x.get("hash"), "raw_input": x.get("input"), "from": {"hash": x.get("from")}} for x in rows]
            return w, http.json(f"{BLOCKSCOUT[w['chain']]}/api/v2/addresses/{w['address']}/transactions").get("items") or []
        except Exception as e:
            log(f"messages {w['name']}: {e}")
            return w, []

    with ThreadPoolExecutor(3 if es_key else 8) as ex:
        for w, items in ex.map(one, batch):
            for x in items[:50]:
                h = x.get("hash")
                if not h or h in seen:
                    continue
                seen.add(h)
                msg = decode_message(x.get("raw_input") or "")
                if not msg or first:
                    continue
                frm = ((x.get("from") or {}).get("hash") or "")
                direction = "from" if frm.lower() == w["address"].lower() else "to"
                letters = sum(ch.isalpha() for ch in msg)
                if letters < 12 or letters < len(msg) * 0.5:
                    continue  # symbol spam ("-----", address poisoning)
                if w.get("kind") not in ("parked", "suspect") and direction == "to" and not MSG_RE.search(msg):
                    continue  # strangers writing to a big casino wallet: only hack-related words count
                if msg in spam_seen:
                    continue
                spam_seen.add(msg)
                alerts.append(Alert(HIGH if w.get("kind") == "parked" else LOW, "message", f"msg:{h}",
                    f"ON-CHAIN MESSAGE {direction} {w['name']} ({w['chain']}): \"{msg[:300]}\" "
                    f"{EXPLORER.get(w['chain']) or BLOCKSCOUT[w['chain']]}/tx/{h}"))
    st["seen"] = seen.tail(40000)
    return alerts


# ---------------------------------------------------------------- hacks database + freeze proposals
def check_hacks(cfg, state, http, t, budget=None):
    """New entries in DefiLlama's hack database. Gambling targets are HIGH."""
    hcfg = cfg.get("hacks", {})
    if not due(state.setdefault("jobs", {}), "hacks", t, hcfg.get("every_minutes", 60)):
        return []
    st = state.setdefault("hacks", {"seen": []})
    try:
        rows = http.json("https://api.llama.fi/hacks", timeout=20)
    except Exception as e:
        log(f"hacks: {e}")
        return []
    seen = set(st["seen"])
    first = not seen
    hot = re.compile(hcfg.get("high_pattern", r"casino|gambl|bet|dice|lotter|bankroll|sportsbook|poker|stake|game"), re.I)
    alerts = []
    for r in rows:
        k = f"{r.get('name')}:{r.get('date')}"
        if k in seen:
            continue
        seen.add(k)
        if first:
            continue
        text = " ".join(str(r.get(x) or "") for x in ("name", "targetType", "description", "classification"))
        level = HIGH if hot.search(text) or (r.get("amount") or 0) >= hcfg.get("high_usd", 20_000_000) else LOW
        day = dt.datetime.fromtimestamp(int(r.get("date") or 0), dt.timezone.utc).strftime("%Y-%m-%d")
        alerts.append(Alert(level, "hacks", f"hk:{k}",
            f"HACK LOGGED: {r.get('name')} ({r.get('targetType')}) ${float(r.get('amount') or 0):,.0f} on "
            f"{', '.join(r.get('chain') or [])}, {day}. {r.get('technique') or r.get('classification') or ''} {r.get('source') or ''}".strip()))
    st["seen"] = list(seen)
    return alerts


def check_freeze_proposals(cfg, state, http, t, budget=None):
    """Tether's multisig proposes a freeze or seizure before it executes."""
    st = state.setdefault("proposals", {"seen": []})
    seen = Seen(st["seen"])
    first = not seen
    alerts = []
    for chain in cfg.get("freeze_rules", {}).get("proposal_chains", ["tron", "ethereum"]):
        try:
            items = http.json(f"https://stablescan.achivx.com/v1/freezes/proposals?chain={chain}&status=pending&limit=50").get("items") or []
        except Exception as e:
            log(f"proposals {chain}: {e}")
            continue
        for p in items:
            k = f"{chain}:{p.get('submitted_at')}:{p.get('action')}:{p.get('selector')}"
            if k in seen:
                continue
            seen.add(k)
            if first:
                continue
            act = p.get("action") or p.get("selector")
            level = HIGH if act == "seize" else LOW
            alerts.append(Alert(level, "freeze", f"prop:{k}",
                f"PENDING {p.get('token')} {str(act).upper()} on {chain}: multisig proposal submitted {p.get('submitted_at')}, "
                f"{p.get('confirmations')}/{p.get('required')} signatures (address hidden until it executes)."))
    st["seen"] = seen.tail(3000)
    return alerts


# ---------------------------------------------------------------- outlets (RSS)
FEED_LINK_RE = re.compile(r'<link[^>]+type=["\']application/(?:rss|atom)\+xml["\'][^>]*>', re.I)


def load_outlets(cfg, base_dir=".", state=None):
    ocfg = cfg.get("outlets", {})
    files = ocfg.get("files") or [ocfg.get("file", "outlets.txt")]
    out, seen = [], set()
    for fn in files:
        path = os.path.join(base_dir, fn)
        if not os.path.exists(path):
            continue
        for line in open(path, encoding="utf-8"):
            line = line.split("#", 1)[0].strip() if not line.lstrip().startswith("http") else line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if parts[0] not in seen:
                seen.add(parts[0])
                out.append({"src": parts[0], "tags": parts[1:]})
    known = {norm_domain(o["src"]) for o in out}
    known |= {x.lower() for x in (cfg.get("news", {}) or {}).get("low_trust", [])}  # sites that rewrite others are not read directly
    for dom, cc in sorted((state or {}).get("learned_outlets", {}).items()):
        if dom not in known:
            out.append({"src": dom, "tags": [f"cc:{cc}", "learned"]})
    return out


def discover_feed(http, src):
    if src.startswith("http") and re.search(r"(rss|feed|atom|\.xml)", src, re.I):
        return src
    home = src if src.startswith("http") else f"https://{src}"
    try:
        r = http.snippet(home, limit=200000)
        for tag in FEED_LINK_RE.findall(getattr(r, "_snip", "")):
            m = re.search(r'href=["\']([^"\']+)["\']', tag)
            if m:
                return urllib.parse.urljoin(r.url, html.unescape(m.group(1)))
    except Exception:
        pass
    for p in ("/feed", "/rss", "/feed/", "/rss.xml", "/feed.xml", "/index.xml", "/atom.xml"):
        try:
            r = http.snippet(home.rstrip("/") + p, limit=3000)
            s = getattr(r, "_snip", "")
            if r.status_code == 200 and ("<rss" in s or "<feed" in s or "<rdf" in s):
                return r.url
        except Exception:
            continue
    return None


def parse_feed(text):
    items = []
    for m in re.finditer(r"<(item|entry)\b.*?</\1>", text, re.S | re.I):
        it = m.group(0)

        def g(tag):
            mm = re.search(rf"<{tag}\b[^>]*>(.*?)</{tag}>", it, re.S | re.I)
            v = mm.group(1) if mm else ""
            v = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", v, flags=re.S)
            return html.unescape(re.sub(r"<[^>]+>", " ", v)).strip()
        link = g("link")
        if not link:
            mm = re.search(r'<link[^>]+href=["\']([^"\']+)', it)
            link = mm.group(1) if mm else ""
        items.append({"title": re.sub(r"\s+", " ", g("title")), "link": link.strip(),
                      "date": g("pubDate") or g("published") or g("dc:date") or g("updated"),
                      "summary": re.sub(r"\s+", " ", g("description") or g("summary"))[:400]})
    return items


AMBIGUOUS_BRANDS = {"stake", "shuffle", "duel", "thrill", "lucky", "moon", "shock", "degen", "flush", "yeet", "gamba", "toshi",
                    "limitless", "myriad", "ignition", "spartans", "easygo", "dicey", "bluff", "chancer", "winz", "yolo", "dope",
                    "lottery", "casino", "gambling", "sportsbook", "kick", "oshi", "weiss", "goated", "vave", "rugs", "acebet", "razed"}


TIPS_RE = re.compile(r"\b(odds|picks?|prediction|predictions|best bets?|betting tips?|tips|preview|parlay|props?|"
                     r"promo code|bonus code|free bets?|sign[- ]?up offer|how to watch|live stream|vs\.?|v\.)\b", re.I)


def outlet_terms(cfg):
    brands = {b.lower() for b in cfg.get("news", {}).get("brands", []) + cfg.get("forum", {}).get("brands", [])
              + cfg.get("wallet_brands", []) if len(b) >= 4}
    words = set(cfg.get("outlets", {}).get("trigger_words", []))
    for ed in cfg.get("news", {}).get("editions", []):
        words |= {w.lower() for w in ed.get("words", [])}
    brand_re = re.compile(r"(?<![\w.])(" + "|".join(sorted((re.escape(b) for b in brands), key=len, reverse=True)) + r")(?![\w])", re.I) if brands else re.compile(r"(?!x)x")
    word_re = re.compile("|".join(sorted((re.escape(w) for w in words if w), key=len, reverse=True)), re.I) if any(words) else re.compile(r"(?!x)x")
    topic_re = re.compile(cfg.get("outlets", {}).get("topic_pattern",
        r"casino|gambl|betting|sportsbook|bookmaker|bankroll|igaming|prediction market|sweepstakes|kasino|kasyno|casin[oò]|apuesta|aposta|bahis|cassino|kaszin|hazard|พนัน|カジノ|카지노|赌|賭|казино|ставк"), re.I)
    return brand_re, word_re, topic_re


def check_outlets(cfg, state, http, t, budget=None, base_dir="."):
    """Hundreds of outlets' own RSS feeds, read in rotation. Alerts when a casino
    brand appears with a trigger word; security/crypto outlets also alert on any
    gambling story with a trigger word."""
    ocfg = cfg.get("outlets", {})
    outlets = load_outlets(cfg, base_dir, state)
    if not outlets:
        return []
    st = state.setdefault("outlets", {"feeds": {}, "seen": []})
    feeds = st["feeds"]
    seen = Seen(st["seen"])
    first = not seen
    warm = warming(st, t)
    brand_re, word_re, topic_re = outlet_terms(cfg)
    cur = state.setdefault("cursors", {})
    # discover feeds for outlets not yet resolved (or retry failures weekly)
    todo = [o for o in outlets if o["src"] not in feeds or
            (feeds[o["src"]] is None and t - parse_iso(st.get("disc_at", {}).get(o["src"], "2000-01-01T00:00:00Z")) > dt.timedelta(days=7))]
    disc_batch = todo[:ocfg.get("discover_per_run", 30)]

    def disc(o):
        if budget and not budget.ok(TIMEOUT + 2):
            return o, "skip"
        return o, discover_feed(http, o["src"])

    with ThreadPoolExecutor(16) as ex:
        for o, f in ex.map(disc, disc_batch):
            if f == "skip":
                continue
            feeds[o["src"]] = f
            st.setdefault("disc_at", {})[o["src"]] = iso(t)
    live = [o for o in outlets if feeds.get(o["src"])]
    batch = rotate(live, cur, "outlets", ocfg.get("feeds_per_run", 150))

    def fetch(o):
        if budget and not budget.ok(TIMEOUT + 2):
            return o, []
        try:
            r = http.snippet(feeds[o["src"]], limit=400000)
            return o, parse_feed(getattr(r, "_snip", ""))
        except Exception as e:
            return o, []

    alerts = []
    with ThreadPoolExecutor(ocfg.get("threads", 32)) as ex:
        for o, items in ex.map(fetch, batch):
            special = any(x in o["tags"] for x in ("security", "crypto", "igaming"))
            for it in items[:40]:
                key = hashlib.sha1((it["link"] or it["title"]).encode()).hexdigest()[:16]
                if key in seen:
                    continue
                seen.add(key)
                if first:
                    continue
                age = None
                d = parse_any_date(it["date"])
                if d:
                    age = t - d
                if age is not None and age > dt.timedelta(hours=ocfg.get("max_age_hours", 48)):
                    continue
                if warm and (age is None or age > dt.timedelta(hours=3)):
                    continue
                text = f"{it['title']} {it['summary']}"
                b = brand_re.search(text)
                weak = b is not None and b.group(0).lower() in AMBIGUOUS_BRANDS and not topic_re.search(text)
                w = word_re.search(text)
                if b and w and not weak:
                    level = HIGH
                elif special and topic_re.search(text) and w:
                    level = HIGH if "security" in o["tags"] else LOW
                elif b:
                    level = HIGH if any(x in o["tags"] for x in ("court", "regulator")) else LOW
                elif topic_re.search(it["title"]) and not TIPS_RE.search(it["title"]):
                    level = LOW  # any gambling story, even about a casino we don't know yet
                else:
                    continue
                src = o.get("src") or ""
                src = norm_domain(src) if src.startswith("http") or "/" in src else src
                src = src or norm_domain(it["link"] or "") or "news"
                alerts.append(Alert(level, "outlets", f"o:{key}", f"[{src}] {it['title'][:200]} {it['link']}"))
    st["seen"] = seen.tail(ocfg.get("seen_max", 250000))
    state["outlets_meta"] = {"outlets": len(outlets), "feeds": len(live)}
    return alerts


# ---------------------------------------------------------------- telegram channels
HACK_RE = re.compile(r"hack|exploit|drain|stolen|attack|compromis|breach|suspicious|rug|frozen|laundr|tornado", re.I)
TG_MSG_RE = re.compile(r'data-post="([^"]+)".*?<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.S)


def check_telegram(cfg, state, http, t, budget=None):
    """Public Telegram channels (t.me/s/<name> web preview): casino announcement
    channels and hack/security channels."""
    tcfg = cfg.get("telegram_channels", {})
    chans = tcfg.get("list", [])
    if not chans:
        return []
    st = state.setdefault("tg", {"seen": []})
    seen = Seen(st["seen"])
    first = not seen
    brand_re, word_re, topic_re = outlet_terms(cfg)
    batch = rotate(chans, state.setdefault("cursors", {}), "tg", tcfg.get("per_run", 40))

    def one(c):
        name = c if isinstance(c, str) else c["name"]
        if budget and not budget.ok(TIMEOUT + 2):
            return c, ""
        try:
            return c, http.get(f"https://t.me/s/{name}").text
        except Exception as e:
            log(f"telegram: {e}")
            return c, ""

    alerts = []
    small = st.setdefault("small", {})
    with ThreadPoolExecutor(8) as ex:
        for c, h in ex.map(one, batch):
            kind = "" if isinstance(c, str) else c.get("kind", "")
            name = c if isinstance(c, str) else c["name"]
            # Names on Telegram are taken over: a dead brand channel becomes a lookalike with a few hundred
            # subscribers and a "verify now" lure. A channel under the floor is read but never believed.
            m = re.search(r'counter_value">\s*([\d.,]+)\s*([KM]?)\s*</span>\s*<span class="counter_type">\s*subscriber', h)
            if m:
                subs = float(m.group(1).replace(",", "")) * {"K": 1e3, "M": 1e6}.get(m.group(2), 1)
                if subs < tcfg.get("min_subscribers", 1000):
                    small[name] = int(subs)
                    for post, _ in TG_MSG_RE.findall(h):
                        seen.add(post)
                    continue
                small.pop(name, None)
            for post, body in TG_MSG_RE.findall(h):
                if post in seen:
                    continue
                seen.add(post)
                if first:
                    continue
                text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", body))).strip()
                b, w = brand_re.search(text), word_re.search(text)
                if kind == "casino" and (w or MAINT_RE.search(text) or NOTICE_RE.search(text)):
                    level = HIGH
                elif b and w:
                    level = HIGH
                elif kind == "security" and topic_re.search(text):
                    level = HIGH
                elif b:
                    level = LOW
                elif kind == "security" and HACK_RE.search(text):
                    level = LOW  # every hack a tracker posts; a casino may not be named yet
                else:
                    continue
                marker = "casino channel " if kind == "casino" and level == HIGH else ""
                alerts.append(Alert(level, "telegram", f"tg:{post}", f"[{marker}t.me/{post}] {text[:280]}"))
    st["seen"] = seen.tail(20000)
    return alerts


# ---------------------------------------------------------------- X (Twitter)
X_NEWSY_RE = re.compile(r"licen[cs]|regulat|acqui|partner|sponsor|statement|announc|launch|restrict|withdraw|maintenance|hack|"
                        r"exploit|security|incident|lawsuit|court|ruling|appeal|injunction|\bban|block|refund|\brtp\b|audit|"
                        r"proof of reserves|we are aware|investigat|approv|subpoena|cease|settle|fine[ds]?\b|arrest|charg|"
                        r"seiz|frozen|freez|leav|exit|shut|clos|new market|now live in|no longer|terms of service|kyc|"
                        r"bankrupt|insolv|stolen|drain|compromis|scam|rigged|payout|record|billion|million|\$\d", re.I)


def x_timeline(http, name):
    """Latest posts of a public X account, from the page X serves for embedded timelines (no login, no key)."""
    r = http.get(f"https://syndication.twitter.com/srv/timeline-profile/screen-name/{name}", retry=False, timeout=10)
    if r.status_code == 429:
        raise RuntimeError("rate limited")
    r.raise_for_status()
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
    if not m:
        return []
    try:
        ents = json.loads(m.group(1))["props"]["pageProps"]["timeline"]["entries"]
    except (ValueError, KeyError, TypeError):
        return []
    out = []
    for e in ents or []:
        tw = (e.get("content") or {}).get("tweet") if e.get("type") == "tweet" else None
        if not tw:
            continue
        try:
            d = dt.datetime.strptime(tw.get("created_at") or "", "%a %b %d %H:%M:%S %z %Y")
        except ValueError:
            d = parse_any_date(tw.get("created_at") or "")
        user = ((tw.get("user") or {}).get("screen_name") or name)
        out.append({"id": str(tw.get("id_str") or tw.get("id") or ""), "date": d, "user": user,
                    "text": re.sub(r"\s+", " ", html.unescape(tw.get("full_text") or tw.get("text") or "")).strip(),
                    "rt": bool(tw.get("retweeted_status")) or user.lower() != name.lower(),
                    "reply": bool(tw.get("in_reply_to_status_id_str") or tw.get("in_reply_to_screen_name"))})
    return out


def check_x(cfg, state, http, t, budget=None):
    """Posts on X by casinos, their founders, prediction markets, regulators and on-chain investigators.
    Casinos and founders often say it on X first (a new licence, a market exit, an incident), hours before
    any outlet writes it up. Promo posts are skipped: a post needs a news word, or must come from a person
    or investigator and touch the beat."""
    xcfg = cfg.get("x_accounts", {}) or {}
    accts = xcfg.get("list", [])
    if not accts:
        return []
    st = state.setdefault("x", {"seen": [], "known": []})
    if st.get("rest") and t < parse_iso(st["rest"]):
        raise Resting("X")
    st.pop("rest", None)
    seen, known = Seen(st.get("seen", [])), set(st.get("known", []))
    brand_re, word_re, topic_re = outlet_terms(cfg)
    batch = rotate(accts, state.setdefault("cursors", {}), "x", xcfg.get("per_run", 30))
    alerts, ok, empty = [], 0, 0
    for c in batch:
        name, kind = (c, "") if isinstance(c, str) else (c["name"], c.get("kind", ""))
        if budget and not budget.ok(12):
            break
        try:
            posts = x_timeline(http, name)
        except Exception as e:
            if "rate limited" in str(e):
                st["rest"] = iso(t + dt.timedelta(minutes=xcfg.get("rest_minutes", 20)))
                log("x: rate limited")
                break
            log(f"x: {e}")
            continue
        time.sleep(xcfg.get("gap_s", 0.6))
        if not posts:
            empty += 1
            continue
        ok += 1
        first = name.lower() not in known  # the first read of an account only records what is there
        known.add(name.lower())
        for p in posts:
            if not p["id"] or p["id"] in seen:
                continue
            seen.add(p["id"])
            if first or not p["date"] or t - p["date"] > dt.timedelta(hours=xcfg.get("max_age_hours", 12)):
                continue
            text = p["text"]
            if p["rt"] and kind not in ("person", "security"):
                continue
            if p["reply"] and kind != "person":
                continue
            b, w, tp, newsy = brand_re.search(text), word_re.search(text), topic_re.search(text), X_NEWSY_RE.search(text)
            if kind in ("casino", "market"):
                if not (newsy or w):
                    continue  # promos, giveaways, odds
                level = HIGH if (w or MAINT_RE.search(text) or NOTICE_RE.search(text)) else LOW
            elif kind == "person":
                if not (newsy or w or b or tp):
                    continue
                level = HIGH if (w and (b or tp)) else LOW
            elif kind == "security":
                if not (b or tp):
                    continue
                level = HIGH
            else:  # regulators, agencies, outlets
                if not (b or tp):
                    continue
                level = HIGH if w else LOW
            alerts.append(Alert(level, "x", f"x:{p['id']}", f"[x.com/{p['user']}] {text[:280]} https://x.com/{p['user']}/status/{p['id']}"))
    st["seen"], st["known"] = seen.tail(20000), sorted(known)
    print(f"x: {ok} accounts read, {empty} empty, of {len(batch)}")
    if batch and not ok:
        raise Resting("X") if st.get("rest") else RuntimeError("no X account could be read")
    return alerts


# ---------------------------------------------------------------- health
def record_health(state, name, ok, t):
    with LOCK:
        rec = state.setdefault("health", {}).setdefault(name, {})
    rec.setdefault("first", iso(t))
    if ok:
        rec["ok"] = iso(t)
    else:
        rec["fail"] = iso(t)


HEALTH_NAMES = {
    "x": ("X posts", "X limits cloud servers"),
    "markets": ("Prediction market disputes", ""), "complaints": ("Complaint boards", ""),
    "forum": ("BitcoinTalk", ""),
    "messages": ("On-chain messages", "the free block explorer blocks cloud servers; add ETHERSCAN_API_KEY to turn this back on"),
    "discover": ("Wallet discovery", "the free block explorer blocks cloud servers"),
    "news": ("News search", ""), "outlets": ("Outlet feeds", ""), "pages": ("Regulator pages", ""),
    "courts": ("Court filings", ""), "registers": ("Licence registers", ""), "telegram": ("Telegram channels", ""),
    "wallets": ("Wallet balances", ""), "chains": ("Chain watcher", ""), "sites": ("Site checks", ""),
}


def health_lines(state, t):
    out = []
    for name, rec in sorted(state.get("health", {}).items()):
        ok = rec.get("ok")
        last = max(x for x in (ok, rec.get("fail"), rec.get("first")) if x) if (ok or rec.get("fail") or rec.get("first")) else None
        if last and t - parse_iso(last) > dt.timedelta(hours=24):
            continue  # a source that is no longer run at all (renamed or removed): not a warning for ever
        if (ok and t - parse_iso(ok) > dt.timedelta(hours=6)) or (not ok and t - parse_iso(rec.get("first") or rec.get("fail") or iso(t)) > dt.timedelta(hours=6)):
            label, why = HEALTH_NAMES.get(name, (name, ""))
            if name.startswith("chain:"):
                label, why = f"Chain watcher ({name[6:]})", "its public node is not answering"
            since = f"since {parse_iso(ok):%d %b %H:%M} UTC" if ok else "so far"
            out.append(f"{label}: nothing read {since}" + (f" ({why})" if why else ""))
    return out


# ---------------------------------------------------------------- delivery
ORDER = ["chain", "message", "wallet", "sites", "freeze", "hacks", "token", "telegram", "x", "register", "outlets", "news", "forum", "pages", "wallets"]
URGENT = "URGENT"
STRONG_EN = (r"hack|exploit|drain|stolen|steal|breach|attacker|arrest|raid|charged|charges?|indicted|detain|seiz|frozen|freez|"
             r"insolven|bankrupt|exit scam|rug ?pull|shut(s|ting)? down|withdrawals? (paused|suspended|halted|frozen)")



REL_RE = re.compile(r"casino|gambl|betting|bookmaker|sportsbook|igaming|i-gaming|slot machine|online slots|poker|lotter|"
                    r"prediction market|sweepstakes|wager|bet365|betway|draftkings|fanduel|betmgm|kalshi|polymarket|"
                    r"crypto casino|gaming licen|gaming commission|gaming authority|curacao|curaçao|anjouan|ukgc|"
                    r"responsible gaming|match.fixing|spot.fixing|illegal betting|online gaming|"
                    r"\bpagcor\b|\bmga\b|kansspelautoriteit|\banj\b|spelinspektionen|\bagco\b|\bacma\b|\bdgoj\b|\bonjn\b|\bgrai\b|"
                    r"gambling (commission|regulator|authority)|gaming (control|regulator)|player funds|payout delays?", re.I)
CRYPTO_RE = re.compile(r"crypto|bitcoin|ethereum|solana|tron|usdt|usdc|stablecoin|token|defi|wallet|exchange|bridge|protocol|"
                       r"blockchain|web3|on-chain|onchain", re.I)
SPORT_RE = re.compile(r"\b(vs\.?|match|league|season|coach|striker|goal|fans|player|derby|clásico|classico|semifinal|final|"
                      r"tournament|playoff|kick-?off|lineup|transfer window|preview|highlights)\b", re.I)


NON_LATIN = re.compile(r"[\u0400-\u04FF\u0590-\u06FF\u0900-\u097F\u0E00-\u0E7F\u3040-\u30FF\u3400-\u9FFF\uAC00-\uD7AF]")
SPORT_EXTRA = re.compile(r"\b(libertadores|home runs?|innings|touchdown|quarterback|standings|reclassification|relegation|"
                         r"premier league|la liga|serie a|bundesliga|champions league|copa|world cup|grand prix|nba|nfl|mlb|nhl|"
                         r"ufc|duel|matchday|scored|halftime|overtime|hat-?trick|squad|olympic)\b", re.I)
BUSINESS_RE = re.compile(r"casino|gambl|igaming|licen|regulat|illegal|crypto|hack|police|arrest|raid|\bfined?\b|\bbans?\b|banned|"
                         r"court|lawsuit|sued|\btax|sponsor|acqui|merger|\bceo\b|layoff|fixing|integrity|suspicious bet|prediction market|"
                         # "player" is a sport word and a gambling word: a regulator, payouts or funds next to it make it ours
                         r"\bpagcor\b|\bmga\b|kansspelautoriteit|\banj\b|spelinspektionen|\bagco\b|\bacma\b|\bdgoj\b|\bonjn\b|"
                         r"operators?\b|payouts?\b|withdrawals?\b|player funds|\bfrozen\b", re.I)
GAMBLING_HACK_RE = re.compile(r"casino|gambl|\bbet|dice|lotter|bankroll|sportsbook|poker|\bstake\b|prediction|kalshi|polymarket|"
                              r"igaming|slots?\b|wager", re.I)


CASINO_INCIDENT_RE = re.compile(r"maintenance|withdraw\w* (are |is )?(paused|suspended|delayed|disabled|unavailable)|"
                                r"hack|exploit|breach|security (incident|issue)|incident|outage|downtime|suspend|"
                                r"shut(ting)? down|closing|we are aware|investigat|compromis|stolen|drain", re.I)
PROMO_RE = re.compile(r"\b(best|top \d+|top-rated|recommend\w*|review|reviews|bonus(es)?|free spins|no deposit|promo|"
                      r"guide|how to|ranked|ranking|list of|sign.?up|welcome offer|vip program)\b", re.I)


_BIG_RE = {}


def big_re(cfg):
    names = tuple((cfg.get("news", {}) or {}).get("big_brands", []))
    if names not in _BIG_RE:
        alts = set()
        for n in names:
            n = n.lower()
            alts.add(n)
            for suf in (".com", ".us", ".io", " casino"):
                if n.endswith(suf) and len(n) - len(suf) >= 4:
                    alts.add(n[: -len(suf)])  # "Stake.com" also matches "Stake casino", "Roobet.com" matches "Roobet"
        alts -= {"stake", "kick", "duel", "yeet", "gamdom casino"}  # common words: only the full brand forms count
        safe = [a for a in alts if a not in AMBIGUOUS_BRANDS]
        _BIG_RE[names] = re.compile(r"(?<![\w.])(" + "|".join(sorted(map(re.escape, safe), key=len, reverse=True)) + r")s?(?![\w])", re.I) if safe else re.compile(r"(?!x)x")
    return _BIG_RE[names]


def classify(cfg, it):
    """After translation: is it clearly about our beat (update), or only maybe (report only)?"""
    if it["check"] == "wallets":
        return "minor"  # housekeeping: shown in the report
    if it["check"] == "hacks":
        # the hack feeds list every DeFi hack; only gambling ones belong in the update
        return "major" if (GAMBLING_HACK_RE.search(it["text"]) or outlet_terms(cfg)[0].search(it["text"])) else "minor"
    if it["check"] not in ("news", "outlets", "telegram", "forum", "x"):
        return "major"
    head = news_parts(it["text"])[0] if it["check"] in ("news", "outlets") else URL_RE.sub("", it["text"])
    if it.get("foreign") or NON_LATIN.search(head):
        # not translated (the free translator has limits). The AI reads every language and writes the
        # English line itself, so anything naming a brand or the beat in its own language still goes to it.
        if not ai_on():
            return "minor"
        if big_re(cfg).search(head):
            it["big"] = True
            return "major"
        b0, _, topic0 = outlet_terms(cfg)
        m0 = b0.search(head)
        if (m0 is not None and m0.group(0).lower() not in AMBIGUOUS_BRANDS) or topic0.search(head):
            return "major"
        return "minor"
    if (SPORT_RE.search(head) or SPORT_EXTRA.search(head)) and not BUSINESS_RE.search(head):
        return "minor"  # match reports, standings and tips, even when a betting brand sponsors the league
    if big_re(cfg).search(head):
        it["big"] = True
        return "major"  # a big name: no keyword filter, the AI decides
    brand_re = outlet_terms(cfg)[0]
    b = brand_re.search(head)
    strong_brand = b is not None and b.group(0).lower() not in AMBIGUOUS_BRANDS
    if it["check"] == "telegram" and "[casino channel" in it["text"]:
        # a casino's own channel is mostly promos: only incidents count
        return "major" if CASINO_INCIDENT_RE.search(head) else "minor"
    if it["check"] == "x":
        return "major"  # already filtered when read: only posts with news words get this far
    if it["check"] == "forum":
        return "major" if (strong_brand or REL_RE.search(head) or TROUBLE_RE.search(head)) else "minor"
    if strong_brand or REL_RE.search(head):
        if SPORT_RE.search(head) and not (strong_brand or BUSINESS_RE.search(head)):
            return "minor"  # match reports and tips that mention betting in passing
        if TIPS_RE.search(head) and not strong_brand:
            return "minor"
        if PROMO_RE.search(head) and not HACK_RE.search(head) and not re.search(r"police|raid|arrest|charged|court|sued|fined|regulat|ban", head, re.I):
            return "minor"  # paid listicles and casino promos
        return "major"
    if HACK_RE.search(head) and CRYPTO_RE.search(head):
        return "major"  # crypto hacks: a casino is often named only later
    return "minor"


PREDICTION_BRANDS = {"kalshi", "polymarket", "limitless", "myriad", "novig", "underdog", "prizepicks", "sleeper", "fliff"}
HACK_STRONG = re.compile(r"hack|exploit|drain|stolen|breach|insolven|bankrupt|exit scam|withdrawals? (paused|suspended|halted|frozen)", re.I)


def is_urgent(cfg, a):
    """The one place that decides what gets a 🚨. Rules are listed in the README."""
    k, txt = a.key, a.text
    if a.level == URGENT:
        return True
    if k.startswith(("feed:", "flow:")):
        return False  # deposit drops: a story to check, never an alarm (and often our own data feed)
    if k.startswith(("drain:", "adm:", "lic:", "cluster:", "fzl:", "tok:", "fan:")):
        return True
    if k.startswith("w:"):
        return True  # parked money moved, or hot wallet / bankroll drained
    if k.startswith("out:"):
        if "possible big win" in txt:
            return False  # casino paying a winner is news, not an emergency
        mixers = [m for m in (cfg.get("chains", {}).get("mixers") or {}).values() if m]
        if "PARKED" in txt or "SUSPECT WALLET MOVED" in txt or any(m in txt for m in mixers):
            return True
        usd = re.search(r"sent \$([\d,]+)", txt)
        usd = float(usd.group(1).replace(",", "")) if usd else 0
        if "OF ITS BALANCE]" in txt and ("FRESH" in txt or usd >= cfg.get("chains", {}).get("share_urgent_min_usd", 250_000)):
            return True  # emptied a big part of the wallet in one payment (small hot wallets sweep all the time)
        if "FRESH" in txt and "ITS BIGGEST IN 30 DAYS]" in txt:
            return True  # far bigger than this wallet's normal payments, to a new wallet
        return "FRESH" in txt and usd >= cfg.get("chains", {}).get("fresh_urgent_usd", 1_000_000)
    if k.startswith("msg:"):
        return a.level == HIGH  # message to or from a parked/attacker wallet
    if k.startswith("site:"):
        return " is seized:" in txt or (a.level == HIGH and re.search(r" is (down|maintenance|notice|parked):", txt) is not None)
    if k.startswith("hk:"):
        return a.level == HIGH and re.search(cfg.get("hacks", {}).get("high_pattern",
            r"casino|gambl|bet|dice|lotter|bankroll|sportsbook|poker|stake"), txt, re.I) is not None
    if k.startswith("reg:") and (":gone:" in k or ":status:" in k):
        return a.level == HIGH
    if k.startswith("bt:"):
        return "scam threads on" in txt
    if k.startswith("tg:"):
        return "[casino channel " in txt and CASINO_INCIDENT_RE.search(URL_RE.sub("", txt)) is not None
    if k.startswith(("n:", "o:")):
        brand_re, _, _ = outlet_terms(cfg)
        title = news_parts(txt)[0]
        b = brand_re.search(title)
        if not b or b.group(0).lower() in AMBIGUOUS_BRANDS:
            return False
        if b.group(0).lower() in PREDICTION_BRANDS:
            return bool(HACK_STRONG.search(title))  # Kalshi/Polymarket court news is news, not an emergency
        return bool(re.search(STRONG_EN, title, re.I))
    return False


CATS = {  # check -> (icon, label, hashtag, topic)
    "chain": ("⛓", "On-chain", "onchain", "onchain"), "message": ("✉️", "On-chain message", "message", "onchain"),
    "wallet": ("👛", "Wallet", "wallet", "onchain"), "wallets": ("👛", "Wallets", "wallet", "onchain"),
    "freeze": ("🧊", "Freeze", "freeze", "onchain"), "hacks": ("💥", "Hack", "hack", "onchain"),
    "token": ("📉", "Token", "token", "onchain"), "sites": ("🌐", "Sites", "site", "sites"),
    "register": ("📜", "Licences", "licence", "sites"), "pages": ("🏛", "Regulators", "regulator", "sites"),
    "outlets": ("📰", "News", "news", "news"), "news": ("📰", "News", "news", "news"),
    "forum": ("💬", "Forums", "forum", "forums"), "telegram": ("💬", "Telegram", "telegram", "forums"),
    "x": ("𝕏", "X posts", "x", "forums"),
}
GROUP = {"outlets": "news", "news": "news", "telegram": "forum", "x": "forum", "wallets": "wallet"}
URL_RE = re.compile(r"https?://[^\s\]\)>\"']+")
STOP = set("the and for with from that this into over after says said will have been their about more than news".split())


def esc(s):
    return html.escape(s, quote=False)


def brand_tags(cfg, text):
    tl = text.lower()
    out = []
    for b in cfg.get("forum", {}).get("brands", []):
        if len(b) >= 4 and re.search(r"(?<![a-z0-9])" + re.escape(b.lower()) + r"(?![a-z0-9])", tl):
            tag = re.sub(r"[^a-z0-9]", "", b.lower())
            if tag and tag not in out:
                out.append(tag)
    return out[:3]


CHAIN_NAMES = {"solana": "Solana", "eth": "Ethereum", "polygon": "Polygon", "bsc": "BNB Chain", "arbitrum": "Arbitrum", "base": "Base",
               "optimism": "Optimism", "etherlink": "Etherlink", "gnosis": "Gnosis", "tron": "Tron"}


def money(m):
    v = float(m.group(1).replace(",", ""))
    return "$" + (f"{v / 1e6:.1f}M" if v >= 1e6 else f"{v / 1e3:.0f}K" if v >= 1e4 else f"{v:,.0f}")


def plain(text):
    """Turn the radar's internal wording into a sentence a person reads at a glance."""
    t = text
    t = re.sub(r"^OUTFLOW:\s*", "", t)
    t = re.sub(r"^CONTRACT DRAINED:\s*", "Contract drained: ", t)
    t = re.sub(r"to a FRESH address \(\d+ txs?\)", "to a brand-new wallet", t)
    t = re.sub(r"\s*\(possible big win payout or treasury move\)", " (big win or treasury move?)", t)
    t = re.sub(r" \[(\d+)% OF ITS BALANCE\]", r", \1% of what the wallet held", t)
    t = re.sub(r" \[(\d+)X ITS BIGGEST IN 30 DAYS\]", r", \1x its biggest payment this month", t)
    t = t.replace(" [SUSPECT WALLET MOVED]", ", money on the move again")
    t = re.sub(r"^POSSIBLE HACK:\s*", "Possible hack: ", t)
    t = re.sub(r"^(\S+\.\w+) is maintenance: ", r"\1 is in maintenance: ", t)
    t = re.sub(r"^(\S+\.\w+) is (down|in maintenance|seized|parked|blocked): (?:page says: )?(.+)$", r"\1 is \2 (\3)", t)
    t = re.sub(r"\$([\d,]{5,})", money, t)
    t = re.sub(r" on (eth|polygon|bsc|arbitrum|base|optimism|etherlink|gnosis|tron|solana)\b", lambda m: " (" + CHAIN_NAMES[m.group(1)] + ")", t)
    t = re.sub(r"^\[\s*([A-Z]{2})\]\s*", r"\1: ", t)
    t = re.sub(r"^Wallet discovery: (\d+) new labelled casino wallets, (\d+) watched in total",
               r"Now watching \2 casino wallets found on block explorers (\1 new)", t)
    return t


def split_text(text):
    links = URL_RE.findall(text)
    body = plain(URL_RE.sub("", text).strip()).rstrip(".").strip()
    m = re.match(r"^([A-Z0-9 /&'().-]{6,60}):\s*(.*)$", body, re.S)
    if m:
        return m.group(1).strip().capitalize(), m.group(2).strip(), links
    return body, "", links


def short_line(a, limit=150):
    head, rest, links = split_text(a["text"])
    line = head if not rest else f"{head}: {rest}"
    if a.get("line"):
        line = a["line"]
    line = re.sub(r"\s+", " ", line)
    if len(line) > limit:
        line = line[:limit - 1].rsplit(" ", 1)[0] + "…"
    return line, (links[0] if links else "")


def story_sig(a):
    """Signature used to merge the same story across sources and runs."""
    check = GROUP.get(a["check"], a["check"])
    if check == "news":
        title = re.sub(r"^\[[^\]]*\]\s*", "", URL_RE.sub("", a["text"]).lower())
        title = re.sub(r"\s[-|–]\s[^-|–]{2,40}$", "", title)  # drop " - Outlet name"
        words = {w for w in re.findall(r"[^\W\d_]{4,}", title) if w not in STOP}
        return check, words
    return check, {a["key"]}


def same_story(s1, s2):
    if s1[0] != s2[0]:
        return False
    a, b = s1[1], s2[1]
    if not a or not b:
        return False
    return len(a & b) / len(a | b) >= 0.45 if s1[0] == "news" else a == b


HEAD_STOP = {"the", "and", "for", "its", "new", "are", "was", "has", "had", "not", "but", "who", "how", "why", "can", "may", "now", "out", "off",
             "per", "via", "all", "any", "get", "got", "say", "set", "one", "two", "amid", "into", "from", "with", "that", "this", "have", "over",
             "after", "will", "been", "their", "about", "more", "than", "were", "what", "when", "which", "says", "said"}


def hstem(w):
    return (w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)[:6]


PLACES = {hstem(w) for w in """afghanistan albania algeria argentina armenia australia austria azerbaijan bahamas bangladesh belarus belgium belize
bolivia bosnia brazil bulgaria cambodia cameroon canada chile china colombia congo costa croatia cuba curacao cyprus czech denmark dominican
ecuador egypt estonia ethiopia finland france georgia germany ghana gibraltar greece guatemala honduras hungary iceland india indonesia iran iraq
ireland israel italy jamaica japan jordan kazakhstan kenya korea kosovo kuwait laos latvia lebanon lithuania luxembourg macau malaysia malta
mexico moldova mongolia montenegro morocco myanmar nepal netherlands nicaragua nigeria norway pakistan panama paraguay peru philippines poland
portugal qatar romania russia rwanda saudi senegal serbia singapore slovakia slovenia somalia spain sudan sweden swedish switzerland syria taiwan
tanzania thailand tunisia turkey uganda ukraine uruguay uzbekistan venezuela vietnam zambia zimbabwe anjouan kahnawake ontario alberta quebec
alabama alaska arizona arkansas california colorado connecticut delaware florida hawaii idaho illinois indiana iowa kansas kentucky louisiana
maine maryland massachusetts michigan minnesota mississippi missouri montana nebraska nevada jersey york carolina dakota ohio oklahoma oregon
pennsylvania tennessee texas utah vermont virginia washington wisconsin wyoming london dubai british french german italian spanish dutch
thai indian chinese japanese korean turkish brazilian mexican nigerian kenyan australian canadian american""".split()}


def head_stems(text):
    """Key words of a headline: lowercase, plural s dropped, cut to 6 letters, filler words removed."""
    head = news_parts(text)[0] if " http" in text else text
    return {hstem(w) for w in re.findall(r"[a-z]{3,}|\d{2,}[a-z]*", URL_RE.sub(" ", head).lower()) if w not in HEAD_STOP}


GENERIC_STEMS = {hstem(w) for w in """prediction market markets gambling casino casinos crypto online betting sports sportsbook illegal legal court
police arrest arrested arrests million billion company platform players people their after over says report reports amid""".split()}


def same_headline(a, b):
    """Two headlines report the same thing. Only words that name something count (not "casino", "court",
    "prediction market"): four shared ones, or three that make up 60% of the shorter headline, and neither
    headline names a country or state the other does not (a Serbia licence is not a Brazil licence)."""
    a, b = a - GENERIC_STEMS, b - GENERIC_STEMS
    common = a & b
    if len(common) < 3:
        return False
    pa, pb = a & PLACES, b & PLACES
    if pa and pb and not (pa <= pb or pb <= pa):
        return False
    if (pa - b and pb) or (pb - a and pa):
        return False
    return len(common) >= 4 or len(common) / max(1, min(len(a), len(b))) >= 0.6


def fg_match(state, text):
    """(headline, shared key words, fresh) of the FairGambling headline this text repeats, or None.
    Our newest headlines are tried first."""
    a = head_stems(text)
    fg = (state or {}).get("fg_index", {}) or {}
    fresh = set(fg["fresh"]) if "all" in fg and "fresh" in fg else None  # no sitemap: only the news page, all of it fresh
    for title in fg.get("all") or fg.get("recent") or []:
        b = head_stems(title)
        if same_headline(a, b):
            return title, (a & b) - GENERIC_STEMS, fresh is None or title in fresh
    return None


def on_fairgambling(state, text):
    """The FairGambling headline this item repeats, if any (our own headlines, from the site)."""
    m = fg_match(state, text)
    return m[0] if m else None


def fg_related(state, texts, skip=40, limit=12):
    """Older FairGambling headlines that share two naming words with one of these texts: shown to the AI
    next to the newest ones, so that it can tell a late re-report of an old story of ours from news."""
    fg = (state or {}).get("fg_index", {}) or {}
    stems = [head_stems(x) - GENERIC_STEMS for x in texts if x]
    out = []
    for title in (fg.get("all") or [])[skip:]:
        b = head_stems(title) - GENERIC_STEMS
        if any(len(a & b) >= 2 for a in stems):
            out.append(title)
            if len(out) >= limit:
                break
    return out


def event_twin(stories, it, t, days=10):
    """An earlier story about the same event (the AI names every event with the same few words).
    Stricter than the digest merge: three shared words, or every word of the shorter name. A real
    new step (novelty follow_up) is never merged away: it becomes its own story."""
    f = it.get("facts") or {}
    name = f.get("story")
    if f.get("novelty") == "follow_up" or it["check"] in HARD_CHECKS:
        return None
    wa = story_words(name) if name else set()
    ha = head_stems(it["text"])
    for s in reversed(stories):
        if s["check"] in HARD_CHECKS or s.get("minor") or t - parse_iso(s["first"]) > dt.timedelta(days=days):
            continue
        wb = story_words((s.get("facts") or {}).get("story") or s.get("dstory") or "")
        common = wa & wb
        if len(wa) >= 2 and (len(common) >= 3 or (len(common) >= 2 and len(common) == min(len(wa), len(wb)))):
            return s
        if len(ha) >= 3 and same_headline(ha, head_stems(s["text"])):
            return s  # the same headline in other words, whatever the AI called it
    return None


def led_attach(state, it, st, t):
    """Keep the ledger in step with a story the judge has just placed: a new event gets a record, a new
    step is written on its story's record, another report of a known story is counted on it."""
    link = it.get("link")
    if not link or st["check"] in HARD_CHECKS:
        return
    rec = led_get(state, it.get("sid"))
    if link == "new_event" and it.get("v"):
        rec = led_new(state, t, it.get("line") or id_clean(it["text"]), id_clean(it["text"]), it["v"], it.get("ai_score") or 0, seed=it["key"])
        if (it.get("facts") or {}).get("origin") == "official_document":
            rec["official"] = True
        st["sid"] = rec["id"]
        if st.get("facts"):
            st["facts"]["story"] = rec["id"]
    elif rec is not None:
        rec["last"], rec["n"] = iso(t), rec.get("n", 1) + 1
        if link == "new_step" and it.get("step"):
            rec["steps"] = (rec.get("steps") or [])[-7:] + [[iso(t), (it.get("v") or {}).get("act") or "", it["step"]]]
            if (it.get("facts") or {}).get("origin") == "official_document":
                rec["official"] = True


def literal_copy(it, m):
    """The same headline with no number and no step word that the stored story lacks."""
    return not (id_numbers(it["text"]) - id_numbers(m["text"] + " . " + (m.get("line") or ""))) \
        and not ((head_stems(it["text"]) & STEP_STEMS) - head_stems(m["text"]))


OBJ_STOP = {"gambling", "online", "betting", "casino", "website", "site", "sites", "illegal", "ring", "network", "case", "probe", "the", "of", "in"}


def led_twin(state, v, t, hours=36):
    """A record made in the last day and a half for the same event (same actor, same kind of act, a shared naming
    word in the other party). The judge reads a batch without the records that batch is about to create, so two
    outlets on one new event both come back as new events."""
    for r in reversed(state.get("ledger", [])):
        if r.get("fg") or not r.get("who") or t - parse_iso(r["first"]) > dt.timedelta(hours=hours):
            continue
        shared = (set(str(v.get("obj") or "").lower().split()) & set(r.get("obj", "").lower().split())) - OBJ_STOP
        if shared and same_key(r, v, t):
            return r
    return None


def prefold(state, items, t):
    """A literal copy of a story that is already judged (the same headline from another site) is counted as
    one more source without asking the AI again. One event used to be judged, and paid for, seventeen times,
    and each time was a new chance to judge it wrongly. A copy that carries a number or a step word the
    story does not have is not a copy: it is judged."""
    recent = [(s, (GROUP.get(s["check"], s["check"]), set(s["sig"]))) for s in state.get("stories", [])
              if GROUP.get(s["check"], s["check"]) == "news" and s.get("rubric") == RUBRIC and s.get("ai_keep")
              and t - parse_iso(s["last"]) <= dt.timedelta(hours=72)]
    n = 0
    for it in items:
        if GROUP.get(it["check"], it["check"]) != "news" or it.get("ai_keep") or it.get("minor"):
            continue
        sig = story_sig(it)
        m = next((s for s, g in reversed(recent) if same_story(g, sig)), None)
        if m is None or id_numbers(it["text"]) - id_numbers(m["text"] + " . " + (m.get("line") or "")) \
                or (head_stems(it["text"]) & STEP_STEMS) - head_stems(m["text"]):
            continue
        it["ai_keep"], it["folded"] = "dup", True
        if not date_settled(m):
            it["of_score"] = m.get("ai_score") or 0
        n += 1
    return n


def add_to_stories(state, items, t, keep_hours=48, low_cap=65):
    """Returns the items that start a new story; others are counted as extra sources."""
    def kept(x):
        age = t - parse_iso(x["last"])
        if age >= dt.timedelta(hours=keep_hours):
            return False
        noise = x.get("minor") or x.get("ai_keep") in ("drop", "dup") or \
            (x["check"] not in HARD_CHECKS and (x.get("ai_score") or 0) < 40 and x.get("ai_keep") is not None)
        return age < dt.timedelta(hours=30) if noise else True  # noise is only kept long enough to merge repeats

    stories = [x for x in state.get("stories", []) if kept(x)]
    new = []
    for it in items:
        sig = story_sig(it)
        match = next((s for s in stories if same_story((s["check"], set(s["sig"])), sig)), None)
        if match is not None and it.get("v") and it.get("link") in ("new_step", "new_event") and not literal_copy(it, match):
            # The judge read it and called it a new step or a new event, and it is not a plain copy: shared headline
            # words are no reason to count it as a source (a ruling shares most of its headline with the suit, a
            # second raid with the first; both used to vanish here without ever being told).
            match = None
        if match is None and it.get("link") == "new_event" and it.get("v") and it["check"] not in HARD_CHECKS:
            twin = led_twin(state, it["v"], t)
            if twin is not None:
                match = next((s for s in reversed(stories) if s.get("sid") == twin["id"] and not s.get("step")), None)
        if match is None and it.get("link") == "same_report" and it.get("sid"):
            # the AI placed it on a story it was shown: one more source of that story, whatever the headline says
            match = next((s for s in reversed(stories) if s.get("sid") == it["sid"] and not s.get("step")), None)
        if match is None and "link" not in it and it.get("ai_keep") not in (None, "drop", "dup") and not it.get("old_article"):
            match = event_twin(stories, it, t)
        if match:
            led_attach(state, dict(it, link="same_report", sid=match.get("sid")), match, t)
            match["sources"] += 1
            match["last"] = iso(t)
            if match["first"] != iso(t):
                match["bumped"] = iso(t)  # an older story got news this run
            match["urgent"] = match["urgent"] or it["urgent"]
            src = src_of(it["text"]) if sig[0] == "news" else ""
            if src and src not in match.setdefault("also", []):
                match["also"].append(src)
            if match["check"] in ("news", "outlets") and it.get("old_article") and not date_settled(match):
                # the same article, and this copy of it could be read: it is old
                match["old_article"], match["ai_keep"], match["urgent"] = it["old_article"], "report", False
                match["ai_score"] = min(match.get("ai_score") or 0, 15)
                match.pop("date_unsure", None)
            if match["check"] in ("news", "outlets") and not match.get("old_article") and not it.get("old_article"):
                # a later source can settle what the first one left open: a confirmed date, or a proper
                # outlet behind a story first seen on a site that rewrites others
                clean = not (it.get("low_trust") or it.get("analysis") or it.get("fg_dup") or it.get("date_unsure"))
                if match.get("low_trust") and clean and it.get("ai_keep") in ("urgent", "update"):
                    match.pop("low_trust")
                    match["ai_score"] = max(match.get("ai_score") or 0, it.get("ai_score") or 0)
                    match["upgraded"] = iso(t)
                if not date_settled(match) and (it.get("pub_checked") not in (None, "skipped", "unknown", "sources") or outlets(match) >= 3):
                    date_confirm(match, it["pub_checked"] if date_settled(it) else "sources", low_cap)
                    match["upgraded"] = iso(t)
            continue
        st = {"check": sig[0], "sig": sorted(sig[1]), "text": it["text"], "key": it["key"], "urgent": it["urgent"], "minor": it.get("minor", False),
              "level": it["level"], "first": iso(t), "last": iso(t), "sources": 1}
        for f in ("line", "ai_keep", "ai_score", "why", "also", "topic", "summary", "details", "foreign", "ai_failed", "rubric", "facts",
                  "pub_checked", "old_article", "date_unsure", "early", "origin", "analysis", "low_trust", "fg_dup", "ai_raw", "pub_url",
                  "sid", "link", "v", "step"):
            if it.get(f) is not None:
                st[f] = it[f]
        led_attach(state, it, st, t)
        stories.append(st)
        new.append(st)
    if len(stories) > 9000:  # over the cap the oldest noise goes first, never a real story
        extra = len(stories) - 9000
        drop = {id(x) for x in [x for x in stories if x.get("minor") or (x.get("ai_score") or 0) < 40][:extra]}
        stories = [x for x in stories if id(x) not in drop][-9000:]
    state["stories"] = stories
    return new


def format_urgent(cfg, s, t):
    """One urgent story, on its own, with sound: headline, a short summary, the details, the link."""
    head, meta, link = disp(s, 200)
    lt = t.astimezone(local_tz(cfg))
    tp = topic(s)
    lines = [f"🚨 <b>BREAKING</b> · {TOPIC_ICON[tp]} {tp.replace('onchain', 'on-chain').capitalize()} · {lt.day} {lt:%b %H:%M}", "",
             f"<b>{esc(head)}</b>"]
    if s.get("summary"):
        lines += ["", esc(s["summary"])]
    details = s.get("details") or []
    if not details and not s.get("line") and GROUP.get(s["check"], s["check"]) not in ("news", "forum"):
        rest = split_text(s["text"])[1]
        details = [rest[:300]] if rest else []
    if details:
        lines += [""] + [f"• {esc(d)}" for d in details[:5]]
    if s.get("why"):
        lines += ["", f"<i>Why it matters: {esc(s['why'])}</i>"]
    note = own_note(cfg, s)
    if note:
        lines += ["", f"🧭 {esc(note)}"]
    if meta:
        lines += ["", f"<i>{esc(meta)}</i>"]
    if link:
        lines.append(f'🔗 <a href="{esc(link)}">{esc(re.sub(r"^https?://(www[.])?", "", link)[:50])}</a>')
    return "\n".join(lines)


def merge_same_wallet(stories):
    """Several outflows from one wallet in one message become one line with a total."""
    out, by = [], {}
    for s in stories:
        m = re.match(r"^OUTFLOW: (.+?) sent \$([\d,]+) (\S+)", s["text"]) if s["check"] == "chain" else None
        if not m:
            out.append(s)
            continue
        by.setdefault(m.group(1), []).append((s, float(m.group(2).replace(",", ""))))
    for name, items in by.items():
        if len(items) == 1:
            out.append(items[0][0])
            continue
        total = sum(v for _, v in items)
        first = items[0][0]
        chain = re.search(r" on (\w+)\.", first["text"])
        link = URL_RE.findall(first["text"])
        merged = dict(first)
        merged["text"] = (f"OUTFLOW: {name} sent ${total:,.0f} in {len(items)} transfers"
                          + (f" on {chain.group(1)}." if chain else ".") + (" " + link[0] if link else ""))
        merged["urgent"] = any(x["urgent"] for x, _ in items)
        out.append(merged)
    return out


LANG_SET = set()  # filled below: every language label a headline can carry
LANG_NAMES = {"es": "Spanish", "pt": "Portuguese", "it": "Italian", "de": "German", "fr": "French", "nl": "Dutch",
              "cs": "Czech", "sk": "Slovak", "pl": "Polish", "tr": "Turkish", "ru": "Russian", "uk": "Ukrainian",
              "th": "Thai", "ja": "Japanese", "ko": "Korean", "zh-CN": "Chinese", "zh-TW": "Chinese", "zh": "Chinese",
              "vi": "Vietnamese", "id": "Indonesian", "ms": "Malay", "tl": "Filipino", "hi": "Hindi", "ar": "Arabic",
              "he": "Hebrew", "sv": "Swedish", "no": "Norwegian", "da": "Danish", "fi": "Finnish", "el": "Greek",
              "ro": "Romanian", "hu": "Hungarian", "bg": "Bulgarian", "hr": "Croatian", "sr": "Serbian", "lt": "Lithuanian",
              "lv": "Latvian", "et": "Estonian", "sl": "Slovenian", "fa": "Persian", "ka": "Georgian"}
LANG_SET.update(LANG_NAMES.values())
FOREIGN_HINT = re.compile(r"\b(de|la|el|los|las|del|que|para|con|una|por|und|der|die|das|mit|für|ist|le|les|des|est|une|pour|dans|na|se|je|za|ve|od|il|della|che|per|em|os|ao|um|não|het|een|van|og|på|och|att)\b", re.I)
EN_HINT = re.compile(r"\b(the|of|and|to|in|for|on|with|is|after|over|says|from)\b", re.I)


def translate_en(http, text, cache):
    """Free Google Translate endpoints (two, with a retry); returns (english, language name),
    (text, None) when it is already English, or (text, "?") when translation failed."""
    if text in cache:
        return tuple(cache[text])
    q = urllib.parse.quote(text[:400])
    urls = [f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=en&dt=t&q={q}",
            f"https://clients5.google.com/translate_a/t?client=dict-chrome-ex&sl=auto&tl=en&q={q}"]
    res = None
    for attempt in range(3):
        u = urls[attempt % 2]
        try:
            j = http.json(u)
            if "translate_a/single" in u:
                en = "".join(seg[0] for seg in j[0] if seg and seg[0]).strip()
                lang = j[2] if len(j) > 2 and isinstance(j[2], str) else None
            else:  # [["translation","lang"]] or ["translation"]
                first = j[0]
                en, lang = (first[0], first[1]) if isinstance(first, list) else (first, None)
            if en:
                res = (en, LANG_NAMES.get(lang, lang)) if lang and not str(lang).startswith("en") else (text, None)
                break
        except Exception:
            time.sleep(1 + attempt)
    if res is None:
        res = (text, "?")
    else:
        cache[text] = list(res)
        if len(cache) > 3000:
            for k in list(cache)[:1000]:
                del cache[k]
    return res


def news_parts(text):
    """'[es-419] Title - Source (20 Nov 2026) link' or '[source] Title link' -> headline, meta, link."""
    links = URL_RE.findall(re.sub(r"^\[[^\]]*\]\s*", "", text)) or URL_RE.findall(text)  # not the feed URL in the tag
    body = URL_RE.sub("", text).strip()
    tag = re.match(r"^\[([^\]]*)\]\s*", body)
    tag = tag.group(1).strip() if tag else ""
    body = re.sub(r"^\[[^\]]*\]\s*", "", body)
    date = re.search(r"\s*\((\d{1,2} \w{3} \d{4})[^)]*\)\s*$", body)
    if date:
        body = body[:date.start()].strip()
    lang = re.search(r"\s*\{(\w[\w ]*)\}", body)
    if lang:
        body = (body[:lang.start()] + body[lang.end():]).strip()
    src = re.search(r"\s+[-|–]\s+([^-|–]{2,60})$", body)
    source = src.group(1).strip() if src else ("" if re.match(r"^[a-z]{2}(-\w+)?$", tag or "x") else tag)
    if src:
        body = body[:src.start()].strip()
    meta = " · ".join(x for x in [source, lang.group(1) if lang else "", date.group(1)[:6] if date else ""] if x)
    return body, meta, (links[0] if links else "")


def translate_items(http, state, items, limit=80):
    """Headlines in other languages become English, with the language noted."""
    cache = state.setdefault("translations", {})
    done = 0
    for it in items:
        if it["check"] not in ("news", "outlets", "telegram", "forum", "x"):
            continue
        if done >= limit or time.time() > DEADLINE[0] - 40:
            it["foreign"] = not news_parts(it["text"])[0].isascii()
            continue
        head, meta, link = news_parts(it["text"])
        tagged = re.match(r"^\[(es|pt|it|de|fr|nl|cs|sk|pl|tr|ru|uk|th|ja|ko|zh|vi|id|ms|tl|hi|ar|he|sv|no|da|fi|el|ro|hu|bg|hr|sr|lt|lv|et|sl|fa|ka)", it["text"])
        if not tagged and head.isascii() and len(EN_HINT.findall(head)) >= 2:
            continue  # already English
        en, lang = translate_en(http, head, cache)
        done += 1
        if lang == "?":
            it["foreign"] = True  # could not translate: report only, never urgent
        elif lang:
            it["text"] = it["text"].replace(head, f"{en} {{{lang}}}", 1)



def format_group_list(cfg, stories, per_type, with_sources=True):
    groups = {}
    for s in merge_same_wallet(stories):
        groups.setdefault(s["check"], []).append(s)
    blocks = []
    for check in sorted(groups, key=lambda c: ORDER.index(c) if c in ORDER else 99):
        icon, label, tag, _ = CATS.get(check, ("•", check, check, "news"))
        items = sorted(groups[check], key=lambda s: (not s["urgent"], s["level"] != HIGH, -s["sources"]))
        lines = []
        newsy = check in ("news", "forum")
        for s in items[:per_type]:
            mark = "🚨 " if s["urgent"] else ""
            src = f" (+{s['sources'] - 1} source{'s' if s['sources'] > 2 else ''})" if with_sources and s["sources"] > 1 else ""
            if newsy:
                head, meta, link = disp(s, 160)
                sub = " · ".join(x for x in [meta, src.strip(" ()")] if x)
                lines.append(f"• {mark}{esc(head)}" + (f'\n   <i>{esc(sub)}</i>' if sub else "")
                             + (f' <a href="{esc(link)}">↗</a>' if link else ""))
            else:
                line, link = short_line(s)
                lines.append(f"• {mark}{esc(line)}{src}" + (f' <a href="{esc(link)}">↗</a>' if link else ""))
        more = f"\n<i>+{len(items) - len(lines)} more</i>" if len(items) > len(lines) else ""
        blocks.append(f"{icon} <b>{esc(label)}</b> ({len(items)})\n\n" + ("\n\n" if newsy else "\n").join(lines) + more)
    return "\n\n".join(blocks)


def local_tz(cfg):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(cfg.get("telegram", {}).get("timezone", "Europe/Madrid"))
    except Exception:
        return dt.timezone.utc


def importance(cfg, s):
    """Score used to sort the update: money at stake, hack and police words, known brands, how many sources."""
    txt = s["text"]
    head = news_parts(txt)[0] if s["check"] in ("news", "outlets") else URL_RE.sub("", txt)
    sc = 100 if s.get("urgent") else 0
    sc += {"chain": 40, "freeze": 35, "hacks": 35, "sites": 30, "register": 30, "message": 30, "token": 25,
           "telegram": 20, "x": 20, "pages": 20, "outlets": 15, "news": 15, "forum": 15, "wallets": 0}.get(s["check"], 10)
    m = re.search(r"\$([\d,]+)", txt)
    if m:
        usd = float(m.group(1).replace(",", ""))
        sc += 10 if usd >= 1e5 else 0
        sc += 10 if usd >= 1e6 else 0
        sc += 10 if usd >= 1e7 else 0
    if HACK_RE.search(head):
        sc += 25
    if re.search(r"police|raid|arrest|charged|seiz|court|sued|lawsuit|fined|licen[cs]e (revoked|suspended)|regulat|banned|block", head, re.I):
        sc += 15
    if re.search(r"withdraw|frozen|freez|maintenance|down|offline|paused|insolven|exit", head, re.I):
        sc += 15
    if "OF ITS BALANCE" in txt or "ITS BIGGEST" in txt or "FRESH" in txt:
        sc += 15
    b = outlet_terms(cfg)[0].search(head)
    if b and b.group(0).lower() not in AMBIGUOUS_BRANDS:
        sc += 10
    sc += min(4, s.get("sources", 1) - 1) * 5
    if s.get("level") == HIGH:
        sc += 5
    return sc


def cut(text, limit):
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[:limit - 1].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def src_of(text):
    """The outlet named in a news item ("" when it names none: a language label or a date is not an outlet)."""
    src = news_parts(text)[1].split(" · ")[0].strip()
    if not src or src in LANG_SET or re.fullmatch(r"\d{1,2} \w{3}|[a-z]{2}(-[A-Za-z]{2,4})?", src):
        return ""
    return src


def src_norm(name):
    """One spelling per outlet: "Decrypt", "decrypt.co" and "www.decrypt.co" are the same source."""
    n = re.sub(r"^(https?://)?((www|m|amp|news|[a-z]{2})\.)?(?=[^.]+\.[^.]+)", "", (name or "").strip().lower())
    n = re.sub(r"\.(com|co|org|net|io|news|info|tv|me|uk|us|ca|au|in|de|fr|es|it|br|ru|tr|th|id|jp|kr)(\.[a-z]{2})?$", "", n)
    return re.sub(r"[^a-z0-9]+", "", n)


def src_keys(name):
    """Spellings an outlet can be matched by: "Crypto News" and "crypto.news" are the same source too."""
    full = re.sub(r"[^a-z0-9]+", "", re.sub(r"^(https?://)?(www\.)?", "", (name or "").strip().lower()))
    return {k for k in (src_norm(name), full) if k}


def own_keys(s):
    head, meta, link = news_parts(s["text"])
    keys = src_keys(meta.split(" · ")[0]) if meta else set()
    if link and "news.google.com" not in link and "bing.com" not in link:
        keys |= src_keys(norm_domain(link))
    return keys


def outlets(s):
    """How many different outlets carry this story (the one shown plus the ones merged into it)."""
    if s.get("check") not in ("news", "outlets"):
        return 1
    seen, n = own_keys(s), 1
    for a in s.get("also", []) or []:
        k = src_keys(a)
        if k and not (k & seen):
            n += 1
        seen |= k
    return n


def disp(s, limit=130):
    """(headline, small grey line, link) for any story, in plain English."""
    if GROUP.get(s["check"], s["check"]) in ("news", "forum") or s["check"] == "news":
        head, meta, link = news_parts(s["text"])
        if s.get("line"):
            head = s["line"]
        meta = re.sub(r"(^|\s*·\s*)(" + "|".join(set(LANG_NAMES.values())) + r")\b", "", meta).strip(" ·")  # no language labels
        meta = " · ".join(p for p in meta.split(" · ") if p and not NON_LATIN.search(p))  # no unreadable source names
        also, had = [], own_keys(s)
        for a in s.get("also", []):
            k = src_keys(a)
            if not NON_LATIN.search(a) and a not in LANG_SET and k and not (k & had):
                also.append(a)
            had |= k
        if also:
            meta = (meta + " · " if meta else "") + "also " + ", ".join(also[:3])
        return cut(head, limit), meta, link
    line, link = short_line(s, 400)
    return cut(line, limit), "", link


def is_english(s):
    """Only English reaches Telegram. Text the radar wrote itself (wallets, sites) is English;
    headlines must be AI-written, translated, or clearly English already."""
    head = disp(s, 400)[0]
    if NON_LATIN.search(head):
        return False
    if s.get("line"):
        return True
    if GROUP.get(s["check"], s["check"]) not in ("news", "forum"):
        return True
    if s.get("foreign"):
        return False
    if re.search(r"\{\w[\w ]*\}", s["text"]):
        return True  # translated
    words = re.findall(r"[^\W\d_]+", head)
    nonascii = sum(1 for w in words if not w.isascii())
    foreign = len(FOREIGN_HINT.findall(head))
    return len(words) < 4 or (nonascii <= max(1, len(words) // 8) and foreign < 2 and foreign <= len(EN_HINT.findall(head)))


TOPIC_ICON = {"hack": "💥", "down": "🔴", "onchain": "⛓", "police": "🚔", "court": "⚖️", "regulation": "🏛",
              "business": "💼", "players": "🎰", "forum": "💬", "site": "🌐", "licence": "📜", "other": "🔹"}


def topic(s):
    """What kind of story it is: the AI says so when it is on, otherwise simple rules."""
    if s.get("topic") in TOPIC_ICON:
        return s["topic"]
    head = disp(s, 400)[0]
    c = s["check"]
    if c == "hacks" or (HACK_RE.search(head) and not re.search(r"hackathon", head, re.I)):
        return "hack"
    if c in ("chain", "message", "wallet", "freeze", "token"):
        return "onchain"
    if c == "sites":
        return "down" if re.search(r" is (down|in maintenance|seized|parked|blocked)", head) else "site"
    if c == "register":
        return "licence"
    if re.search(r"police|arrest|raid|detain|charged|charges|indict|seiz|prosecut|jail|prison", head, re.I):
        return "police"
    if re.search(r"court|judge|lawsuit|sued|suit\b|ruling|injunction|restraining order|shutdown order|emergency order|appeal", head, re.I):
        return "court"
    if re.search(r"regulat|licen[cs]|\bban|banned|\blaw\b|bill\b|tax|ministry|commission|authority|legislat|cftc|ukgc", head, re.I):
        return "regulation"
    if c in ("forum", "telegram", "x"):
        return "forum"
    if re.search(r"won'?t pay|withdraw|player|scam|complain|refund|frozen", head, re.I):
        return "players"
    if re.search(r"deal|acqui|merger|partner|launch|revenue|earnings|profit|ceo|layoff|ipo|invest|sponsor", head, re.I):
        return "business"
    return "other"


def still_urgent(cfg, s):
    """Re-check a stored story with today's rules, so old mistakes don't stay in the log."""
    if s["key"].startswith("w:") and "WALLET DRAIN" in s["text"] and "sent out in 24h" not in s["text"]:
        return False  # drain alerts from before the confirmation check
    if s.get("ai_keep"):
        return s["ai_keep"] == "urgent" or (s["check"] in HARD_CHECKS and s.get("urgent") and s.get("ai_keep") != "update")
    it = {"check": s["check"], "text": s["text"], "key": s["key"], "level": s["level"]}
    if classify(cfg, it) == "minor":
        return False
    return is_urgent(cfg, Alert(s["level"], s["check"], s["key"], s["text"]))


def urgent_today_block(cfg, state, t, limit=5):
    """'Urgent today' at the top of every update: today's urgent stories, newest first."""
    tz = local_tz(cfg)
    today = t.astimezone(tz).date()
    items = [s for s in state.get("stories", []) if s.get("urgent") and parse_iso(s["first"]).astimezone(tz).date() == today
             and still_urgent(cfg, s)]
    if not items:
        return "🚨 <b>Urgent today:</b> none"
    items.sort(key=lambda s: s["first"], reverse=True)
    lines = []
    for s in items[:limit]:
        when = parse_iso(s["first"]).astimezone(tz).strftime("%H:%M")
        head, _, link = disp(s, 90)
        lines.append(f"<code>{when}</code> {esc(head)}" + (f' <a href="{esc(link)}">↗</a>' if link else ""))
    more = f"\n<i>+{len(items) - limit} earlier today</i>" if len(items) > limit else ""
    return "🚨 <b>Urgent today</b>\n" + "\n".join(lines) + more


SECTIONS = [("⛓", "On-chain", {"chain", "message", "wallet", "freeze", "token"}),
            ("💥", "Hacks", {"hacks"}),
            ("🌐", "Sites and licences", {"sites", "register", "pages"}),
            ("📰", "News", {"news", "outlets"}),
            ("💬", "Forums, Telegram and X", {"forum", "telegram", "x"})]


def score(cfg, s):
    return s["ai_score"] + (100 if s.get("urgent") else 0) if s.get("ai_score") is not None else importance(cfg, s)


def main_brand(cfg, s):
    b = outlet_terms(cfg)[0].search(disp(s, 400)[0])
    return b.group(0).lower() if b and b.group(0).lower() not in AMBIGUOUS_BRANDS else None


def format_sections(cfg, stories, limit):
    """Update body: stories grouped by kind, the most important kind first, best story first in each.
    News about the same brand in one update is folded into one line."""
    items = sorted(merge_same_wallet(stories), key=lambda s: -score(cfg, s))
    kept, by_brand = [], {}
    for s in items:
        if s["check"] in ("news", "outlets", "telegram", "forum", "x"):
            b = main_brand(cfg, s)
            if b and b in by_brand:
                by_brand[b]["_more"].append(s)
                continue
            s = dict(s, _more=[])
            if b:
                by_brand[b] = s
        kept.append(s)
    shown, blocks = kept[:limit], []
    for icon, title, checks in sorted(SECTIONS, key=lambda sec: -max([score(cfg, s) for s in shown if s["check"] in sec[2]] or [-1])):
        group = [s for s in shown if s["check"] in checks]
        if not group:
            continue
        lines = []
        for s in group:
            head, meta, link = disp(s)
            arrow = f' <a href="{esc(link)}">↗</a>' if link else ""
            more = s.get("_more") or []
            if more:
                srcs = [src_of(m["text"]) for m in more]
                meta = (meta + " · " if meta else "") + f"+{len(more)} more on this: " + ", ".join(x for x in srcs if x)[:80]
            if title == "News":
                lines.append(f"• <b>{esc(head)}</b>" + (f"\n   <i>{esc(meta)}</i>{arrow}" if meta else arrow))
            else:
                lines.append(f"• {esc(head)}{arrow}" + (f"\n   <i>{esc(meta)}</i>" if meta else ""))
        blocks.append(f"{icon} <b>{title}</b>\n" + "\n".join(lines))
    rest = len(kept) - len(shown)
    return "\n\n".join(blocks) + (f"\n\n<i>+{rest} smaller items in the next report</i>" if rest > 0 else "")


def story_lines(cfg, s, tz=None, bold=True, extra=""):
    """One story: icon + headline (+ time) on the first line, source line under it in grey."""
    icon = CATS.get(s["check"], ("•",))[0]
    head, meta, link = disp(s, 120)
    when = f"<code>{parse_iso(s['first']).astimezone(tz):%H:%M}</code> " if tz else ""
    arrow = f' <a href="{esc(link)}">↗</a>' if link else ""
    title = f"<b>{esc(head)}</b>" if bold else esc(head)
    sub = " · ".join(x for x in [meta, extra] if x)
    if sub:
        return f"{when}{icon} {title}\n      <i>{esc(sub)}</i>{arrow}"
    return f"{when}{icon} {title}{arrow}"


def fold_brands(cfg, items, per_brand=1):
    """A brand with many news items keeps its top `per_brand` as lines of their own; the rest fold into
    the first as '+N more on this'. Works on copies (the fold list must not be saved): every copy keeps
    a link to the stored story in _orig so that scores fixed in a digest are written back."""
    kept, by_brand, count = [], {}, {}
    for s in items:
        if s["check"] in ("news", "outlets", "telegram", "forum", "x"):
            b = main_brand(cfg, s)
            if b and count.get(b, 0) >= per_brand:
                by_brand[b]["_more"].append(s)
                continue
            s = dict(s, _more=[], _orig=s)
            if b:
                by_brand.setdefault(b, s)
                count[b] = count.get(b, 0) + 1
        kept.append(s)
    return kept


PIN_FIELDS = ("dfix", "dfixwhy", "dfix_fg", "dfix_r", "dfixstory", "shown")


def write_back(cands):
    """Digest copies -> the stored stories: the fixed score and the 'already shown' mark must survive."""
    for c in cands:
        o = c.get("_orig")
        if o is None:
            continue
        for f in PIN_FIELDS:
            if c.get(f) is not None:
                o[f] = c[f]


def more_note(s):
    more = s.get("_more") or []
    if not more:
        return ""
    srcs = list(dict.fromkeys(x for x in (src_of(m["text"]) for m in more) if x and not NON_LATIN.search(x)))
    names = ""
    for x in srcs:  # whole names only, as many as fit
        if len(names) + len(x) + 2 > 60:
            break
        names += (", " if names else "") + x
    return f"+{len(more)} more on this" + (": " + names if names else "")


def item_block(cfg, s, tz=None, full=True):
    """full: headline in bold + source line under it. compact: one line."""
    head, meta, link = disp(s, 120)
    icon = TOPIC_ICON[topic(s)]
    when = f"<code>{parse_iso(s['first']).astimezone(tz):%H:%M}</code> " if tz else ""
    more = more_note(s)
    srcs = f"+{s['sources'] - 1} more source{'s' if s['sources'] > 2 else ''}" if s.get("sources", 1) > 1 and not s.get("also") else ""
    sub = " · ".join(x for x in [meta, srcs, more] if x)
    arrow = f' <a href="{esc(link)}">↗</a>' if link else ""
    if full:
        return f"{when}{icon} <b>{esc(head)}</b>" + (f"\n      <i>{esc(sub)}</i>{arrow}" if sub else arrow)
    return f"{when}{icon} {esc(head)}" + (f" <i>· {esc(sub)}</i>" if sub else "") + arrow


JUNK_RE = re.compile(r"^Now watching \d+ casino wallets|^Wallet discovery:|opinion was released in case", re.I)
DOCKET_RE = re.compile(r"\bv\. [A-Z]")  # bare case names from the court opinions feed (not headlines that quote a case)


MUTE = []  # digest.mute phrases, lowercase (set when the config is loaded)


def junk(s):
    """Never worth a line: housekeeping, spam messages, recoveries, docket titles, muted stories."""
    if MUTE and any(m in s["text"].lower() for m in MUTE):
        return True
    txt = URL_RE.sub("", s["text"])
    head = disp(s, 400)[0]
    if s["check"] in ("wallets",) or JUNK_RE.search(head) or JUNK_RE.search(txt):
        return True
    if s["check"] in ("news", "outlets", "telegram", "x", "forum") and casino_the_grocer(txt):
        return True  # also for stories judged before the rule existed: never listed, never a lead
    if s["text"].startswith("[courtlistener") and DOCKET_RE.search(txt):
        return True
    if s["check"] == "message":
        body = re.search(r'"(.*)"', txt)
        if not body or len(re.findall(r"[A-Za-z]", body.group(1))) < 6:
            return True  # "----" and other symbol spam
    if s["key"].startswith("w:") and "WALLET DRAIN" in s["text"] and "sent out in 24h" not in s["text"]:
        return True  # old unconfirmed drain alerts (the Rainbet false alarm)
    if s["check"] == "sites" and re.search(r" is back (up|online)", head):
        return True  # counted, not listed
    return False


def ai_on():
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def visible(s):
    """Shown in updates: clearly on the beat, readable English, not junk.
    With the AI on, text stories need its 'urgent' or 'update' verdict; 'report' goes to the daily digest."""
    if s.get("minor") or junk(s) or not is_english(s):
        return False
    keep = s.get("ai_keep")
    if keep in ("drop", "dup", "report"):
        return False
    if ai_on() and not keep and s["check"] not in HARD_CHECKS and not s.get("ai_failed"):
        return False  # never judged by the AI: not trusted
    return True


def format_update(cfg, state, t, new_keys, summary=""):
    """The 30-minute update: everything from the last 24 hours, ranked, each story once.
    URGENT (24h) -> NEW since the last update -> HACKS AND CASINOS DOWN -> EVERYTHING ELSE."""
    tz = local_tz(cfg)
    lt = t.astimezone(tz)
    since = t - dt.timedelta(hours=cfg.get("telegram", {}).get("update_window_hours", 24))
    day = [s for s in state.get("stories", []) if parse_iso(s["first"]) > since]
    backup = len({disp(s, 200)[0] for s in day if s["check"] == "sites" and re.search(r" is back (up|online)", disp(s, 200)[0])})
    day = [s for s in day if visible(s)]
    seen_txt, uniq = set(), []
    for s in day:
        k = re.sub(r"\W+", " ", disp(s, 200)[0].lower()).strip()
        if k not in seen_txt:
            seen_txt.add(k)
            uniq.append(s)
    day = uniq
    tcfg = cfg.get("telegram", {})
    rank = lambda s: -score(cfg, s)

    urg = sorted(merge_same_wallet([s for s in day if s.get("urgent") and still_urgent(cfg, s)]), key=lambda s: s["first"], reverse=True)
    used = {id(s) for s in urg}
    # one line per story across the whole update: same-brand news folds into its best item first
    day = [s for s in day if id(s) in used] + fold_brands(cfg, sorted(merge_same_wallet([s for s in day if id(s) not in used]), key=rank))
    new = [s for s in day if id(s) not in used and (s["key"] in new_keys or any(m["key"] in new_keys for m in s.get("_more") or []))]
    used |= {id(s) for s in new}
    hot = [s for s in day if id(s) not in used and topic(s) in ("hack", "down")]
    used |= {id(s) for s in hot}
    rest = [s for s in day if id(s) not in used]

    blocks = [f"🛰 <b>UPDATE · {lt:%H:%M}</b> · last 24 hours" + (f"\n<i>{esc(summary)}</i>" if summary else "")
              + (f"\n⚠️ AI check not working ({esc(state['ai_error'])}), plain filters used" if state.get("ai_error") else "")]
    floor = tcfg.get("min_score", 30)
    rest = [s for s in rest if s.get("ai_score") is None or s["ai_score"] >= floor]
    # urgent, new and hacks/down are never cut (0 = no limit); only the lower-ranked "also today" list is capped
    caps = {"urgent": tcfg.get("max_urgent_lines", 0) or 10**6, "new": tcfg.get("max_new", 0) or 10**6,
            "hot": tcfg.get("max_hot", 0) or 10**6, "rest": tcfg.get("max_rest", 12) or 10**6}
    over = 0

    def capped(items, n):
        nonlocal over
        over += max(0, len(items) - n)
        return items[:n]

    blocks.append(f"🚨 <b>URGENT</b> ({len(urg)})\n" + "\n".join(item_block(cfg, s, tz, full=False) for s in capped(urg, caps["urgent"]))
                  if urg else "🚨 <b>URGENT</b>: none in the last 24 hours")
    if new:
        blocks.append(f"🆕 <b>NEW</b> ({len(new)})\n\n" + "\n\n".join(item_block(cfg, s) for s in capped(sorted(new, key=rank), caps["new"])))
    if hot or backup:
        lines = [item_block(cfg, s, tz, full=False) for s in capped(sorted(hot, key=rank), caps["hot"])]
        if backup:
            lines.append(f"🟢 {backup} site{'s' if backup > 1 else ''} back online")
        blocks.append("💥 <b>HACKS AND CASINOS DOWN</b>\n" + "\n".join(lines))
    if rest:
        blocks.append("📋 <b>ALSO TODAY</b>, most important first\n" + "\n".join(item_block(cfg, s, full=False) for s in capped(sorted(rest, key=rank), caps["rest"])))
    if over:
        blocks.append(f"<i>+{over} lower-ranked items in the daily digest</i>")
    return "\n\n".join(blocks)


# ---------- optional AI check (Claude Haiku), used only when ANTHROPIC_API_KEY is set ----------
HARD_CHECKS = {"chain", "message", "wallet", "freeze", "token", "sites", "register", "pages"}  # facts the radar measured itself
AI_SYSTEM = """You are the night editor for a news alert feed. The reader is a journalist at FairGambling, an independent watchdog that covers crypto casinos, online gambling and iGaming, sportsbooks, and prediction markets (Kalshi, Polymarket). Their edge is breaking stories first and checking what operators claim against on-chain data. They read the feed on a phone, so every line must make sense at a glance.

THE ONE RULE: missing an important story is far worse than showing an extra one. If you are unsure, choose "update", never "drop". Only drop what is clearly off the beat.

ABOUT FAIRGAMBLING (use this to judge and score):
- A watchdog for crypto casino players, not an affiliate site. The edge is on-chain data and documents: checking what operators claim. It covers crypto casinos first, then online gambling regulation and enforcement, then prediction markets (Kalshi, Polymarket) as mainstream finance and law, never as crypto casinos.
- Big names come first. Tier 1: Stake (and Stake.us), Roobet, Shuffle, Rainbet, Rollbit, BC.Game, Gamdom, Duel, Duelbits, MetaWin, Yeet, Goated, Thrill, Winna, Gamba, Kick, Polymarket, Kalshi. The same event at a tier 1 brand scores 10 to 20 points higher than at a small or unknown casino. A small casino only ranks high for a hack, an exit scam or police action.
- What makes news (in this order): money lost or stolen (hacks, drains, bankroll gone, casino vanishing); police, prosecutors and courts acting against crypto casinos, their owners or promoters; regulators blocking, banning or fining a brand; a casino admitting its games paid less than advertised, or paying players back; leaked documents and data about operators; ownership, licences (Curacao, Anjouan) and big deals or sponsorships of tier 1 brands; prediction market rulings, bans and arrests.
- What is NOT news, however it is worded:
  * single players or forum threads saying a casino won't pay, is delaying a withdrawal, closed their account or asked for KYC. This happens every day at every casino. Its event is complaint; keep "report", unless it is huge (over $1M), hits many players at once with the operator confirming it, comes with a casino-wide halt or the site going offline, or a regulator or court is involved.
  * routine casino wallet moves, small sites going down, freeze batches with no casino named
  * streamer drama with no business, legal or data angle; land-based local busts; lottery winners; sports results, odds and tips; affiliate "best casino" lists
  * general crypto hacks and market news with no gambling link
- Being first matters most. A court filing, a regulator's notice, a register change, a founder's own post or a small local outlet reporting something no English outlet has yet is worth more than a story every trade site already ran. Never mark such an item down for coming from a small, local or foreign-language source.
- Who owns, buys, funds or fronts a casino is news (a celebrity or investor buying a casino, a founder's statement, a streamer signing with or leaving a tier 1 casino for money). Everyday streamer drama is not.
- A follow-up only counts with a real new step (charges, a ruling, money moving, a statement). Repeats of old news score low.
- Never invent an angle. Judge the item for what it says, not for what FairGambling might do with it.

SCORING
{facts}

Recent FairGambling headlines (what we cover and how often; a story we already wrote only scores high again with a real new step):
{fg_recent}

SCORE (0-100), be strict and use the whole range:
- 90-100: breaking for FairGambling right now.
- 70-89: a strong story to write today.
- 50-69: worth a look or a follow-up line.
- 30-49: background the journalist may want to know.
- below 30: off the beat or everyday noise.

For every item decide "keep":
- "urgent": could become a story within hours, so the journalist should look now.
  * a hack, drain, exploit or insider theft at a casino, sportsbook, prediction market or gambling platform, or its bankroll or hot wallet
  * player withdrawals frozen, a casino suddenly offline, seized or gone, an exit scam
  * police raids, arrests, charges or asset seizures involving a gambling operator, its owners or payment partners, anywhere in the world
  * a regulator or court banning, blocking, suspending or shutting down a gambling brand, or revoking a licence
  * big money leaving a watched attacker wallet or a casino bankroll
  * a real development in a story listed under "Ongoing stories" (an arrest, a statement, funds moving, a ruling)
- "update": on the beat but not an emergency: lawsuits and court steps, new laws and regulation, licences, tax, company deals and ownership, layoffs, big wins, streamer gambling stories with a business or legal angle, research and data about gambling.
- "report": loosely related or everyday noise: single players or forum threads saying a casino won't pay, local land-based busts (slot machines seized, a poker den raided), court docket entries with no news, industry chatter, podcasts, partnerships of small brands. These are counted, not listed.
- "drop": clearly off the beat: sport results, standings, previews and transfer news; odds, picks and betting tips; promo, bonus and referral codes; casino reviews and best-of lists; celebrity gossip; horse racing results; lottery winner human-interest stories; crypto hacks and market news with no gambling link.

Calibration from real items:
- "Czech police charge 15 over Betfin crypto casino" = urgent the first time; later outlets repeating it = update.
- "Kalshi faces Monday hearing on New York order" = update.
- "Rainbet hot wallet sent $1.0M USDC" to an address that received from it before = update (a player withdrawal), not urgent.
- The same hot wallet sending most of its balance again and again = routine top-up and payout, update.
- "Dutch podcast covers fake KSA website", "Two men arrested for poker gambling in Okayama", "Police seized seven gambling machines in Warsaw" = report.
- "Best unlicensed casinos 2026", "Casino without KYC: top casinos", "Online casino recommendations" = drop (affiliate spam).
- Football or hockey live blogs, elections, oil prices, unrelated company deals = drop.
- Only judge urgency from the item itself. Never call a wallet move part of a hack unless the item says so.

How to judge:
- Small, local and foreign outlets matter. A local Czech news site was the only place that reported the police raid on Betfin in October, and that story was missed. A police or court story about a gambling operator is urgent whatever the language or outlet size.
- An unknown casino name next to a word like hack, drained, frozen, raid, arrested, won't pay or scam still counts. Most casinos on the beat are small.
- Watched brands (anything in this list is on the beat): {brands}
- A brand name in a sports headline (a betting firm sponsoring a league or team) does not make it gambling news.
- Check when the event happened. Raids or arrests from weeks ago that are only now reported or handed to prosecutors are "update", unless there is a real new step (charges, a named brand, money seized).
- Local land-based or phone-betting busts with no online casino, crypto, sportsbook or watched-brand angle are "update", never "urgent".
- Kalshi and Polymarket court and regulation fights are "update". Make them "urgent" only when a ruling, ban or shutdown actually takes effect, or for a hack.
- If several items are the same story, keep the most informative one and give the others "same_as" with its id.

For every item also write:
- "topic": one of hack (hacks, drains, exploits, stolen funds), down (a casino or betting site offline, seized, in maintenance, withdrawals frozen), onchain (wallet and contract moves), police (raids, arrests, charges, seizures), court (lawsuits, rulings, injunctions), regulation (laws, regulators, licences, bans, tax), business (deals, results, launches, people), players (complaints, unpaid winnings, scams against players), forum, other.
- "line": one plain-English sentence, at most 110 characters, that a busy person understands at once. Translate anything not in English. House style: no em dashes, no colon-then-reveal, no scare quotes, no hype words (shocking, massive, game-changing), attribute allegations in the line ("police say", "per the filing"), keep amounts in the item's currency. Start with who did what, then the number, then where: "Czech police raid Betfin office over illegal gambling", "Roobet hot wallet sent $410K USDT to a brand-new wallet (Ethereum)". Use only facts in the item and never guess. Keep amounts short ($110K, $5.3M). No hashtags, emojis, quote marks or clickbait.
- "why": at most 12 words on why it matters to a reader, or why you dropped it. Never mention tiers, scores or these instructions.
- Only for "urgent" items: "summary", two short sentences on what happened and what is known so far, and "details", a list of up to 4 short facts from the item (amounts, wallets, chain, time, who said it, source). Only facts that are in the item.
- event, subject, scale, novelty, story: the fixed questions under SCORING.

Call the judge tool once, with one entry for every numbered item."""

# words that mean a story must never be dropped by the AI, whatever it thinks
NEVER_DROP_RE = re.compile(r"hack|exploit|drain|stolen|theft|raid|arrest|detain|charged|indict|seiz|frozen|freez|"
                           r"insolven|bankrupt|exit scam|won'?t pay|not paying|withdrawals? (paused|suspended|halted|blocked)|"
                           r"licen[cs]e (revoked|suspended|cancel)|shut ?down|banned|blocked", re.I)


# ---- scoring: the AI only answers fixed questions; the score is computed from the answers ----
FACT_PROPS = {
    "event": {"type": "string", "enum": ["money_lost", "criminal", "probe_opened", "operator_fault", "regulator_action",
                                         "market_exit", "lawsuit", "exposé", "business", "law_policy", "big_win",
                                         "data", "complaint", "other"]},
    "subject": {"type": "string", "enum": ["big_brand", "prediction_market", "known_online", "online_general",
                                           "sports_or_landbased", "crypto_other", "not_gambling"]},
    "scale": {"type": "string", "enum": ["major", "normal", "minor"]},
    "novelty": {"type": "string", "enum": ["new", "follow_up", "repeat"]},
    "story": {"type": "string"},
    "fg_covered": {"type": "boolean"},
    "origin": {"type": "string", "enum": ["official_document", "local_outlet", "trade_press", "mainstream", "social"]},
}
FACT_ORIGIN = {"official_document": 6, "local_outlet": 4}  # a chance to be first: a small lift, never a penalty
FACT_BASE = {"money_lost": 82, "criminal": 75, "probe_opened": 65, "operator_fault": 64, "regulator_action": 58,
             "market_exit": 62, "lawsuit": 58, "exposé": 55, "business": 45, "law_policy": 42, "big_win": 40,
             "data": 25, "complaint": 20, "other": 20}
FACT_SUBJ = {"big_brand": 15, "prediction_market": 10, "known_online": 0, "online_general": -25,
             "sports_or_landbased": -35, "crypto_other": -25, "not_gambling": -45}
FACT_SCALE = {"major": 5, "normal": 0, "minor": -10}
FACT_NEW = {"new": 5, "follow_up": 0, "repeat": -40}
FACTS_GUIDE = """Do not invent a score. Answer these fixed questions for each item; the score is computed from your answers, so answer them the same way every time for the same kind of story.
- event: money_lost (hack, drain, exit scam, insolvency, casino-wide frozen withdrawals) | criminal (arrest, detention, raid, charges, conviction, sentence) | probe_opened (police, prosecutor or regulator opens or reopens an investigation, no arrests yet) | operator_fault (operator admits or is shown to have rigged odds, wrong RTP, biased game; refunds or payouts for it) | regulator_action (block, ban, fine, licence suspended or revoked) | market_exit (a brand leaves or stops serving a country or state) | lawsuit (civil suit, state or attorney general sues, or a company sues a regulator) | exposé (media, leak or data reveals hidden owners, deposits or wrongdoing) | business (sponsorship, partnership, funding, acquisition, launch, hiring) | law_policy (new law, bill, tax, rule proposal, policy debate) | big_win | data (statistics, reports, market figures) | complaint (players or forum users say a casino won't pay or is a scam) | other
- subject: big_brand (the brand itself, its owners or staff: Stake, Stake.us, Easygo, Roobet, Shuffle, Rainbet, Rollbit, BC.Game, Gamdom, Duel, Duelbits, MetaWin, Yeet, Kick, Goated, Thrill, Gamba, 500 Casino, 1xBet, Cloudbet, BetFury, Bitcasino, Sportsbet.io, Winna, Razed, Thunderpick) | prediction_market (Polymarket, Kalshi or prediction markets in general) | known_online (another named online or crypto casino or sportsbook; also agents, affiliates or promoters of a big brand, when the brand itself is not the one acting or being targeted) | online_general (online or crypto gambling with no named brand, including police raids on unnamed illegal betting networks, sites or promoters) | sports_or_landbased (match fixing, football or sports betting scandals, land-based casinos, slot halls, local betting rings with no online brand) | crypto_other (a crypto exchange, wallet, bridge, lending or DeFi platform, token or NFT project where nobody gambles or bets: an exchange hack, a token collapse, a frozen stablecoin) | not_gambling
- Borderline cases, answer them this way every time: any named casino, sportsbook, betting or lottery site that operates online is known_online, never not_gambling. A crypto exchange, wallet or DeFi platform is crypto_other, never known_online: known_online is only for sites where people gamble or bet. not_gambling only when nothing in the item involves gambling, betting, prediction markets or crypto. Police, prosecutors or courts acting against a person or company is criminal, never other. A government or regulator blocking, banning, fining or licensing is regulator_action, never business. Use other only when no category fits at all.
- scale: major only for losses or deposits of $10M or more, 50 or more people arrested, or a whole country losing access to a big brand; minor for a single small case, small sums or a local matter; otherwise normal
- novelty: new (first report of this event) | follow_up (a real new step in a known story: charges after arrests, a verdict, a reopened case) | repeat (another outlet re-reporting an event already in the list or already known, with no new fact)
- An explainer, opinion, "what it means" or reaction article about an event that is already known adds no new fact: it is repeat, whoever publishes it and however big the brand. So is a small site rewriting a story days later.
- fg_covered: true when the item reports the same event as one of the Recent FairGambling headlines (even if worded differently, from another outlet or days later), unless it adds a real new step. A late re-report of an event FairGambling already covered is fg_covered true and novelty repeat.
- origin: where the item itself comes from: official_document (a court filing or docket, a regulator's notice, register or press page, a government document, the company's own statement or post, an on-chain record) | local_outlet (a local, regional or non-English outlet reporting it itself) | trade_press (an iGaming, betting or crypto trade outlet) | mainstream (a large international outlet or news wire) | social (forum threads and posts by ordinary users)
- story: 3 to 6 lowercase words naming the event: place or brand plus what happened, for example "turkey polymarket promoter arrests". Use the same words for every item about the same event."""


def fact_score(d, on_fg=False):
    """Score from the AI's answers. None when the answers are missing or not valid."""
    ev, sj = d.get("event"), d.get("subject")
    if ev not in FACT_BASE or sj not in FACT_SUBJ:
        return None
    nv = d.get("novelty") if d.get("novelty") in FACT_NEW else "new"
    sc = FACT_BASE[ev] + FACT_SUBJ[sj] + FACT_SCALE.get(d.get("scale"), 0) + FACT_NEW[nv]
    if nv != "repeat":
        lift = FACT_ORIGIN.get(d.get("origin"), 0)
        sc = sc + lift if sc >= 85 else min(sc + lift, 84)  # the lift ranks a lead higher, it never makes one BREAKING
    if sj == "crypto_other":
        sc = min(sc, 65)  # crypto news with no gambling in it is background: listed, never a lead
    if d.get("fg_covered") and nv != "follow_up":
        on_fg, nv = True, "repeat"
    if on_fg:
        sc = min(sc, 15) if nv == "repeat" else (sc - 5 if nv == "follow_up" else sc - 10)
    return max(0, min(100, sc))


GAMBLE_WORDS = re.compile(r"casino|gambl|betting|bet\b|\bbet|bettor|sportsbook|bookmaker|bookie|wager|lotter|lotto|poker|\bslots?\b|jackpot|"
                          r"roulette|blackjack|baccarat|prediction market|gaming|sweepstake|raffle|bingo|plinko|\bodds\b|punter|tipster|"
                          r"match.fixing|\bdice\b|\bcrash game|house edge|\brtp\b|judol|togel|bahis|apuesta|aposta|\bjogo|pari\b|wett|scommess|"
                          r"licen[cs]e|streamer|\bkick\b", re.I)
CRYPTO_FIRM = re.compile(r"\b(crypto|bitcoin|digital asset)s? (exchange|platform|lender|bridge|wallet|firm|trading)|\bexchange\b|"
                         r"hot wallet|cold wallet|\bdefi\b|\bbridge\b|protocol|stablecoin|\btoken\b|\bnft\b|\bdex\b|\bcex\b|lending|liquidity pool", re.I)


def subject_guard(cfg, it, d):
    """The AI now and then files a crypto exchange hack under "online gambling operator" (24 Dec 2026: one of
    seventeen reports on an exchange hack scored 87, the other sixteen 42). A news item about a crypto firm
    only counts as an online gambling operator when its own words mention gambling or a watched brand."""
    if d.get("subject") not in ("known_online", "online_general") or it["check"] not in ("news", "outlets", "telegram", "x", "forum"):
        return
    text = plain(it["text"])
    if NON_LATIN.search(text) and not d.get("line"):
        return  # nothing in English to read: the AI's answer stands
    words = " ".join(str(x or "") for x in (text, d.get("line"), d.get("summary"), d.get("story")))
    b = outlet_terms(cfg)[0].search(words)
    if GAMBLE_WORDS.search(words) or (b and b.group(0).lower() not in AMBIGUOUS_BRANDS) or not CRYPTO_FIRM.search(words):
        return
    d["subject"] = "crypto_other"


OFF_TOPIC = ("crypto_other", "not_gambling")


def settle_subjects(state, items, t, days=10):
    """One event, one subject. When most reports of an event were judged crypto or off-topic news, a stray
    report of the same event that was judged a gambling operator is scored like the others."""
    known = [(g["story"], g.get("subject")) for s in (state or {}).get("stories", [])[-4000:]
             for g in [s.get("facts") or {}] if g.get("story") and g.get("subject") and t - parse_iso(s["first"]) < dt.timedelta(days=days)]
    known += [(f["story"], f.get("subject")) for it in items for f in [it.get("facts") or {}] if f.get("story") and f.get("subject")]
    for it in items:
        f = it.get("facts") or {}
        if f.get("subject") not in ("known_online", "online_general") or not f.get("story"):
            continue
        votes = [sj for name, sj in known if same_event(f["story"], name)]
        off = [sj for sj in votes if sj in OFF_TOPIC]
        if len(off) >= 2 and len(off) > len(votes) - len(off):
            f["subject"] = max(set(off), key=off.count)
            fs = fact_score(f)
            if fs is not None and it.get("ai_score") is not None:
                it["ai_score"] = min(it["ai_score"], fs)


STORY_STOP = {"the", "and", "over", "for", "with", "court", "police", "new", "case"}


def story_words(k):
    out = set()
    for w in re.findall(r"[a-z0-9]+", (k or "").lower()):
        if len(w) > 2 and w not in STORY_STOP:
            out.add(re.sub(r"(ies|es|s)$", "", w) if len(w) > 4 else w)
    return out


def same_event(a, b):
    wa, wb = story_words(a), story_words(b)
    return len(wa & wb) >= 2 and len(wa & wb) / min(len(wa), len(wb)) >= 0.6


AI_TOOL = {
    "name": "judge",
    "description": "Your verdict on every numbered item.",
    "input_schema": {"type": "object", "required": ["items"], "properties": {"items": {"type": "array", "items": {
        "type": "object", "required": ["id", "ref", "keep", "topic", "line", "event", "subject", "scale", "novelty", "story"],
        "properties": {
            "id": {"type": "integer"},
            "ref": {"type": "string", "description": "the code in <> at the start of the item this verdict is for, copied exactly"},
            "keep": {"type": "string", "enum": ["urgent", "update", "report", "drop"]},
            "topic": {"type": "string", "enum": ["hack", "down", "onchain", "police", "court", "regulation",
                                                  "business", "players", "forum", "other"]},
            "line": {"type": "string"}, "why": {"type": "string"},
            **FACT_PROPS,
            "summary": {"type": "string"},
            "details": {"type": "array", "items": {"type": "string"}},
            "same_as": {"type": ["integer", "null"]}}}}}}}


AI_USAGE = {"in": 0, "out": 0, "cache_read": 0, "cache_write": 0}
AI_USAGE_BIG = {"in": 0, "out": 0, "cache_read": 0, "cache_write": 0}  # the few calls to the bigger model, priced apart
AI_OFF = set()  # optional request features the API refused in this run ("ttl", "strict"): not asked for again
AI_LAST = [""]  # the API's own words for the last refused request
NO_CREDIT = "no credit left on the Anthropic account"


def _track(acfg, js, big=False):
    u = (js or {}).get("usage") or {}
    use = AI_USAGE_BIG if big else AI_USAGE
    use["in"] += u.get("input_tokens", 0) or 0
    use["out"] += u.get("output_tokens", 0) or 0
    use["cache_read"] += u.get("cache_read_input_tokens", 0) or 0
    use["cache_write"] += u.get("cache_creation_input_tokens", 0) or 0


def ai_run_cost(acfg):
    p = lambda k, d: float(acfg.get(k, d)) / 1e6
    write = p("price_cache_write_1h", 0.20) if "ttl" not in AI_OFF and acfg.get("cache_1h", True) else p("price_cache_write", 0.125)
    b = lambda k, d: float((acfg.get("big") or {}).get(k, d)) / 1e6
    return (AI_USAGE["in"] * p("price_in", 0.10) + AI_USAGE["out"] * p("price_out", 0.50)
            + AI_USAGE["cache_read"] * p("price_cache_read", 0.01) + AI_USAGE["cache_write"] * write
            + AI_USAGE_BIG["in"] * b("price_in", 2.0) + AI_USAGE_BIG["out"] * b("price_out", 10.0)
            + AI_USAGE_BIG["cache_read"] * b("price_cache_read", 0.10) + AI_USAGE_BIG["cache_write"] * b("price_cache_write", 2.5))


def ai_month_spend(state):
    month = now().strftime("%Y-%m")
    return float(((state or {}).get("ai_spend") or {}).get(month, 0.0))


def ai_book_spend(cfg, state):
    """Add this run's AI cost to the month's total and reset the counters."""
    cost = ai_run_cost(cfg.get("ai", {}) or {})
    if cost:
        month = now().strftime("%Y-%m")
        sp = state.setdefault("ai_spend", {})
        sp[month] = round(sp.get(month, 0.0) + cost, 6)
        for k in list(sp)[:-3]:
            sp.pop(k, None)
        day = state.setdefault("ai_days", {})  # the last days one by one: the month's figure alone hides the run-rate
        d = now().strftime("%Y-%m-%d")
        day[d] = round(day.get(d, 0.0) + cost, 6)
        for k in sorted(day)[:-10]:
            day.pop(k, None)
    for use in (AI_USAGE, AI_USAGE_BIG):
        for k in use:
            use[k] = 0
    return cost


def _system(text, hour=False):
    cc = {"type": "ephemeral"}
    if hour and "ttl" not in AI_OFF:
        cc["ttl"] = "1h"
    return [{"type": "text", "text": text, "cache_control": cc}]


def ai_post(http, key, body, timeout):
    """One request to the model. A request feature the API does not take (the one-hour cache, a strict
    tool, a forced tool on the bigger model) is dropped and the request sent again, once per feature."""
    for _ in range(4):
        r = http.post("https://api.anthropic.com/v1/messages", json=body, timeout=timeout,
                      headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        if r.status_code != 400:
            break
        try:
            msg = (r.json().get("error") or {}).get("message", "").lower()
        except Exception:
            msg = ""
        sysb = body.get("system") or [{}]
        if "ttl" in msg and "ttl" in (sysb[0].get("cache_control") or {}):
            AI_OFF.add("ttl")
            sysb[0]["cache_control"].pop("ttl")
        elif ("strict" in msg or "schema" in msg or "additionalproperties" in msg) and body["tools"][0].get("strict"):
            AI_OFF.add("strict")
            body["tools"] = [{k: v for k, v in body["tools"][0].items() if k != "strict"}]
        elif ("tool_choice" in msg or "thinking" in msg or "forced" in msg) and body.get("tool_choice", {}).get("type") == "tool":
            AI_OFF.add("forced:" + body["model"])
            body["tool_choice"] = {"type": "auto"}
        else:
            AI_LAST[0] = msg[:160]
            break
    r.raise_for_status()
    return r.json()


def ai_call_tool(http, key, acfg, system, user, tool, max_tokens=None, lists=("items",), model=None):
    big = model is not None
    model = model or acfg.get("model", "claude-haiku-5-5")
    if "strict" in AI_OFF and tool.get("strict"):
        tool = {k: v for k, v in tool.items() if k != "strict"}
    body = {"model": model, "max_tokens": max_tokens or acfg.get("max_tokens", 8000),
            # the gate and the editor run a few times a day, hours apart: a one-hour cache entry is written at twice
            # the input price and never read
            "system": [{"type": "text", "text": system}] if big else _system(system, acfg.get("cache_1h", True)),
            "messages": [{"role": "user", "content": user}],
            "tools": [tool], "tool_choice": {"type": "auto"} if big or "forced:" + model in AI_OFF else {"type": "tool", "name": tool["name"]}}
    if body["tool_choice"]["type"] == "auto":
        body["messages"][0]["content"] = user + f"\n\nAnswer by calling the {tool['name']} tool."
    js = ai_post(http, key, body, time_left(120 if big else 90))
    if body["tool_choice"]["type"] == "auto" and not user.endswith(" tool."):
        body["messages"][0]["content"] = user + f"\n\nAnswer by calling the {tool['name']} tool."  # forced use was just refused
        if not any(c.get("type") == "tool_use" for c in js.get("content", [])):
            _track(acfg, js, big)
            js = ai_post(http, key, body, time_left(120 if big else 90))
    _track(acfg, js, big)
    if js.get("stop_reason") == "max_tokens":
        raise ValueError("answer cut off (max_tokens)")
    for c in js.get("content", []):
        if c.get("type") == "tool_use":
            return tool_items(c.get("input"), lists)
    raise ValueError("no tool answer (" + str(js.get("stop_reason")) + ")")


def tool_items(inp, lists=("items",)):
    """The tool answer in the one shape the callers expect: {"items": [dict, ...]}. Models now and then
    send the list as a JSON string, or put a stray string in it; neither may crash a cycle."""
    if not isinstance(inp, dict):
        return {k: [] for k in lists}
    for name in lists:
        items = inp.get(name)
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except ValueError:
                items = []
        if isinstance(items, dict):
            items = [items]
        inp[name] = [x for x in (items if isinstance(items, list) else []) if isinstance(x, dict)]
    return inp


def ai_call_text(http, key, acfg, system, user, max_tokens=600):
    body = {"model": acfg.get("model", "claude-haiku-5-5"), "max_tokens": max_tokens,
            "system": _system(system), "messages": [{"role": "user", "content": user}]}
    js = ai_post(http, key, body, time_left(60))
    _track(acfg, js)
    return "".join(c.get("text", "") for c in js.get("content", []) if c.get("type") == "text").strip()


RUBRIC = "7"  # bump when the scoring rules change: stories from the last week are re-scored before the next digest
COMPLAINT_RE = re.compile(r"won'?t (pay|release)|refus\w* (to )?(pay|release)|not paying|withdraw\w* (delay|stuck|pending|blocked|refused)|"
                          r"(closed|locked|frozen|blocked) (my |their )?account|kyc|confiscat|complain|scam thread|bitcointalk", re.I)
BIG_COMPLAINT_RE = re.compile(r"\$\s?\d+(\.\d+)?\s?(m|million|b|billion)\b|all (users|players|withdrawals)|"
                              r"withdrawals? (paused|suspended|halted) (for|across)|regulator|court|police|lawsuit|class action", re.I)


FIT_STOP = {"that", "with", "from", "this", "have", "over", "after", "into", "says", "said", "will", "been", "their", "about",
            "more", "than", "were", "what", "when", "which", "online", "casino", "gambling", "betting", "crypto", "news"}


def fit_words(text):
    return {w[:6] for w in re.findall(r"[a-z0-9]{4,}", URL_RE.sub(" ", text or "").lower())} - {w[:6] for w in FIT_STOP}


ENGLISH_RE = re.compile(r"\b(the|of|and|to|in|for|on|is|are|was|with|after|over|from|as|at|by|its|his|her|has|have|says?|"
                        r"will|new|not|how|why|what|who|that|this|into|amid|against|about|more|than|up|out|be)\b", re.I)


def looks_english(text):
    """Headlines in English nearly always carry a few of the commonest English words; a Turkish or Polish
    headline in Latin letters carries none, and an English summary of it cannot share words with it."""
    body = re.sub(r"^\[[^\]]*\]\s*", "", URL_RE.sub(" ", text or ""))
    return len(ENGLISH_RE.findall(body)) >= 2


def verdict_fits(text, verdict):
    """True when the AI's one-line summary shares at least one real word with the item it is attached to.
    Items in another script (not yet translated) cannot be compared and pass."""
    if NON_LATIN.search(text or ""):
        return True
    a, b = fit_words(text), fit_words(verdict)
    return not a or not b or bool(a & b)


def ai_review(cfg, http, items, state=None):
    """Claude reads the new items, sorts them and writes one clear English line each.
    Safety rails in code: measured facts are never hidden, rule-urgent items never go below the
    update, items with hack/police/freeze words are never dropped. Items the AI could not judge
    (call failed, or over max_items) get ai_pending and are judged on the next run instead of
    being shown unfiltered. Returns True when at least one batch was judged."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    acfg = cfg.get("ai", {}) or {}
    if not key or not items or acfg.get("enabled", True) is False:
        return None
    spend, cap = ai_month_spend(state), float(acfg.get("monthly_budget_usd", 15))
    if spend >= cap * 1.3:
        for it in items:
            it["ai_failed"] = True  # budget used up: rule-based filter until next month
        if state is not None:
            state["ai_error"] = f"monthly AI budget reached (${spend:.2f})"
        return None
    jm = acfg.get("judge_minor", False)
    if jm == "auto":
        # items the keyword filter doubts are also shown to the AI while spending runs below half of the
        # month's budget so far (a missed story costs more than a few cents)
        d = now()
        days = (dt.date(d.year + (d.month == 12), d.month % 12 + 1, 1) - dt.date(d.year, d.month, 1)).days
        jm = spend < 0.8 * cap * (d.day / days)
    minors = [it for it in items if it.get("minor") and it["check"] not in HARD_CHECKS and it["check"] != "wallets"
              and not (SPORT_EXTRA.search(it["text"]) or TIPS_RE.search(it["text"]) or PROMO_RE.search(it["text"]))]
    minors.sort(key=lambda it: not CORE_RE.search(it["text"]))  # the ones that name gambling first: the limit used to be spent in feed order
    minors = set(map(id, minors[:acfg.get("minor_per_run", 60)])) if jm else set()
    cands = [it for it in items if (not it.get("minor") or it["check"] in HARD_CHECKS or id(it) in minors) and not it.get("folded")]
    if spend >= cap:
        n_all = len(cands)
        cands = [it for it in cands if it.get("big") or it["check"] in HARD_CHECKS]  # over budget: big names only
        if state is not None:
            b = state.setdefault("ai_budget", {"since": iso(now()), "skipped": 0})
            b["skipped"] = b.get("skipped", 0) + n_all - len(cands)
    elif state is not None:
        state.pop("ai_budget", None)
    cands.sort(key=lambda it: (not it.get("big"), not it.get("urgent"), it["check"] not in HARD_CHECKS))
    batch = cands[:acfg.get("max_items", 80)]
    for it in cands[len(batch):]:
        it["ai_pending"] = it.get("ai_pending", 0)  # judged next run
    if acfg.get("judge", 2) == 2 and state is not None:
        return judge2(cfg, http, batch, state, key, acfg)
    brands = ", ".join(dict.fromkeys(cfg.get("wallet_brands", []) + (cfg.get("forum", {}) or {}).get("brands", [])))[:3000]
    ongoing = []
    if state:
        t_now = max((parse_iso(s["last"]) for s in state.get("stories", [])), default=None)
        for s in reversed(state.get("stories", [])):
            if s.get("urgent") and t_now and t_now - parse_iso(s["first"]) < dt.timedelta(days=3):
                ongoing.append("- " + cut(disp(s)[0], 120))
            if len(ongoing) >= 12:
                break
    rows, by_ref = [], {}
    for i, it in enumerate(batch, 1):
        rule = "urgent" if it["urgent"] else ("report" if it.get("minor") else "update")
        kind = CATS.get(it["check"], ("", it["check"]))[1]
        ref = "r" + hashlib.sha1(f"{i}|{it.get('key')}".encode()).hexdigest()[:5]
        by_ref[ref] = (i, it)
        rows.append(f"{i}. <{ref}> [{kind}] (filter: {rule}) {cut(plain(it['text']), 420)}")
    known_ev = []
    if state:
        seen_ev = set()
        for s in reversed(state.get("stories", [])[-1500:]):
            nm = (s.get("facts") or {}).get("story") or s.get("dstory")
            if not nm or nm in seen_ev or (s.get("ai_score") or 0) < 40 or s["check"] in HARD_CHECKS:
                continue
            if t_now and t_now - parse_iso(s["first"]) > dt.timedelta(days=14):
                break
            seen_ev.add(nm)
            known_ev.append(f"- {nm}: {cut(disp(s)[0], 90)}")
            if len(known_ev) >= 90:
                break
    head = ("Ongoing stories (last 3 days):\n" + ("\n".join(ongoing) or "- none")
            + "\n\nEvents already reported in the last 14 days (story words: headline). An item about one of these is novelty repeat "
              "with the same story words, unless it adds a real new step (then follow_up):\n" + ("\n".join(known_ev) or "- none")
            + "\n\nNew items:\n")
    fg_new = ((state or {}).get("fg_index", {}).get("recent") or [])[:40]
    fg_old = fg_related(state, [plain(it["text"]) for it in batch]) if fg_new else []
    fg_recent = "\n".join("- " + x for x in fg_new) or "- (not loaded yet)"
    if fg_old:
        fg_recent += "\nOlder FairGambling headlines on the same subjects as the new items:\n" + "\n".join("- " + x for x in fg_old)
    system = AI_SYSTEM.replace("{facts}", FACTS_GUIDE).format(brands=brands, fg_recent=fg_recent)
    # Small batches through a tool with a schema: the answer is always valid JSON and never cut off
    # mid-way (the old single 80-item call ran out of tokens and failed with JSONDecodeError).
    size = acfg.get("batch_size", 20)
    verdicts, failed, deferred = [], [], []
    errs = []

    def judge(start):
        if time.time() > DEADLINE[0]:
            return start, None, "late"
        chunk = rows[start:start + size]
        err = None
        for attempt in range(2):
            try:
                return start, ai_call_tool(http, key, acfg, system, head + "\n".join(chunk), AI_TOOL), None
            except Exception as e:
                err = e
                time.sleep(2)
        return start, None, err

    with ThreadPoolExecutor(acfg.get("parallel", 4)) as ex:
        for start, got, err in ex.map(judge, range(0, len(rows), size)):
            if got is not None:
                items_got = got.get("items", []) if isinstance(got, dict) else []
                verdicts.extend(x for x in (items_got if isinstance(items_got, list) else []) if isinstance(x, dict))
            elif err == "late":
                deferred.extend(batch[start:start + size])  # out of time this cycle: judged next cycle
            else:
                failed.extend(batch[start:start + size])
                errs.append(err)
    if errs:
        err = errs[-1]
        code = getattr(getattr(err, "response", None), "status_code", "")
        if state is not None:
            state["ai_error"] = {401: "API key not accepted", 403: "API key not allowed",
                                 429: "rate limit or no credit left", 400: "request refused (check credit)"}.get(
                                     code, f"{type(err).__name__} {code}".strip())
        try:
            msg = err.response.json().get("error", {}).get("message", "")[:160]
        except Exception:
            msg = ""
        log(f"ai: batch failed ({type(err).__name__} {code} {msg})")
    for it in deferred:
        it["ai_pending"] = it.get("ai_pending", 0)
    for it in failed:
        it["ai_pending"] = it.get("ai_pending", 0) + 1  # deliver() holds these for the next run
    if not verdicts:
        return None
    if state is not None:
        if not failed:
            state.pop("ai_error", None)
        state["ai_ok"] = state.get("ai_ok", 0) + 1
    data = {"items": verdicts}
    dups = []
    misfit = 0
    for d in data.get("items", []):
        if not isinstance(d, dict):
            misfit += 1  # the model sometimes returns a bare string in the list
            continue
        # the verdict is matched by the code it echoes, never by its position: a model that loses count
        # once would otherwise hang every later verdict on the wrong story
        hit = by_ref.get(str(d.get("ref") or "").strip().strip("<>"))
        by_code = hit is not None
        if not hit:
            try:
                hit = (int(d["id"]), batch[int(d["id"]) - 1])  # no usable code: fall back to the number, checked below
            except (KeyError, ValueError, IndexError, TypeError):
                misfit += 1
                continue
        d["id"], it = hit
        keep = d.get("keep") if d.get("keep") in ("urgent", "update", "report", "drop") else None
        if not keep:
            continue
        if (keep != "drop" or not by_code) and not (by_code and not looks_english(it["text"])) \
                and not verdict_fits(it["text"], f"{d.get('line') or ''} {d.get('story') or ''}"):
            misfit += 1
            continue  # the summary is about some other item: no verdict, judged again next cycle
        line = cut(str(d.get("line") or ""), 160)
        if line and not NON_LATIN.search(line):
            it["line"] = line
        why = cut(str(d.get("why") or ""), 100)
        if re.search(r"\btier\b|anchor|\bscor", why, re.I):
            why = ""  # internal ranking talk is never shown
        if why:
            it["why"] = why
        if d.get("topic") in TOPIC_ICON:
            it["topic"] = d["topic"]
        if d.get("summary") and not NON_LATIN.search(str(d["summary"])):
            it["summary"] = cut(str(d["summary"]), 300)
        if isinstance(d.get("details"), list):
            it["details"] = [cut(str(v), 160) for v in d["details"][:4] if v and not NON_LATIN.search(str(v))]
        subject_guard(cfg, it, d)
        fs = fact_score(d)
        if fs is not None:
            it["ai_score"] = fs
            it["facts"] = {k: d.get(k) for k in ("event", "subject", "scale", "novelty", "story", "origin")}
            if d.get("fg_covered"):
                it["facts"]["fg_covered"] = True
        else:
            try:
                it["ai_score"] = max(0, min(100, int(d.get("score") or 0)))
            except (TypeError, ValueError):
                pass
        head = news_parts(it["text"])[0] + " " + (it.get("line") or "")
        if keep in ("report", "drop") and NEVER_DROP_RE.search(head) and not SPORT_EXTRA.search(head):
            # rail: hack/police/freeze words on an online, crypto or watched-brand story stay in the update;
            # a local bust with those words is never thrown away, it goes to the daily digest
            b = outlet_terms(cfg)[0].search(head)
            online = (b and b.group(0).lower() not in AMBIGUOUS_BRANDS) or CRYPTO_RE.search(head) or \
                re.search(r"online|casino|sportsbook|betting site|website|crypto|prediction market", head, re.I)
            keep = "update" if online else "report"
        if keep != "urgent" and COMPLAINT_RE.search(head) and not BIG_COMPLAINT_RE.search(head):
            # everyday "casino won't pay me" threads: counted, never ranked as news
            it["ai_score"] = min(it.get("ai_score", 30), 35)
            if keep == "update":
                keep = "report"
        it["ai_keep"] = keep
        it["rubric"] = RUBRIC
        if it["check"] in HARD_CHECKS:
            # measured facts are never hidden. Plain hot-wallet outflows (out:) may be calmed to the update;
            # drains, fan-ins, parked or attacker money, mixers and licences always ring.
            key = it.get("key", "")
            hard_urgent = key.startswith(("drain:", "fan:", "w:", "flow:", "lic:", "adm:", "cluster:", "fzl:", "tok:", "site:")) \
                or "PARKED" in it["text"] or "SUSPECT" in it["text"]
            if it["urgent"] and keep != "urgent" and key.startswith("out:") and not hard_urgent:
                it["urgent"] = False
            elif keep == "urgent" and not it.get("minor") and not key.startswith("out:"):
                it["urgent"] = True
            it["minor"] = False
            continue
        try:
            same = int(d.get("same_as")) if d.get("same_as") not in (None, "", "null") else None
        except (TypeError, ValueError):
            same = None
        if same and same != int(d["id"]) and 0 < same <= len(batch) and not it["urgent"] \
                and len(fit_words(it["text"]) & fit_words(batch[same - 1]["text"])) >= 2:
            dups.append((it, batch[same - 1]))
            continue
        if keep == "urgent":
            it["urgent"], it["minor"] = True, False
        elif keep in ("update", "report") or it["urgent"]:
            it["urgent"], it["minor"] = False, False  # "report" stays visible, ranked low; rule-urgent never below the update
            it["foreign"] = False  # the AI wrote an English line
        else:
            it["urgent"], it["minor"] = False, True  # drop: fluff
    for it, target in dups:
        it["urgent"], it["minor"], it["ai_keep"] = False, True, "dup"
        src = src_of(it["text"])
        if src and src not in target.setdefault("also", []):
            target["also"].append(src)
    if misfit:
        log(f"ai: misfit verdicts {misfit}")
    for it in batch:
        if it.get("ai_keep"):
            it.pop("ai_pending", None)
        elif it not in failed and it not in deferred:
            it["ai_pending"] = it.get("ai_pending", 0) + 1  # no usable verdict came back: asked again next cycle
    return True


# ---------------------------------------------------------------- story ledger: what the radar knows and what it told
# One record per story, kept 45 days. The reader is told a story once; later reports of it become sources and
# only a new step is sent again. "told" is append-only: no repair, re-judge or rubric change clears it.
ID_STOP = set("""the a an and or but of to in on at for by with from as is are was were be been has have had its his her their this that
these those it he she they we you not no new over after into amid says said say will would could may can per via about more than up out off
how why what who when which also now one two reportedly report reports outlet according""".split())
ID_CAP_STOP = set("""The A An In On At For Of And Or But With After Over From As By Its His Her Has Have Says Say Will New Not How Why What Who
That This Into Amid Against About More Than Up Out Be Is Are Was Us Per Police Court Report Reports""".split())
ID_MULT = {"k": 1e3, "thousand": 1e3, "m": 1e6, "mn": 1e6, "million": 1e6, "b": 1e9, "bn": 1e9, "billion": 1e9}


def id_clean(text):
    t = URL_RE.sub(" ", text or "")
    t = re.sub(r"^\[[^\]]*\]\s*", "", t)
    t = re.sub(r"\{[A-Za-z ]+\}", " ", t)
    t = re.sub(r"\s[-|–]\s[^-|–]{2,40}(\(\d+ \w+ \d+\))?\s*$", " ", t)
    return t.strip()


def id_stem(w):
    for suf in ("ies", "es", "s", "ing", "ed"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def id_features(text):
    """Word stems, word pairs and letter groups of a text (the letter groups survive spelling variants of a name)."""
    words = [w for w in re.findall(r"[^\W_]+(?:[.'’-][^\W_]+)*", id_clean(text).lower()) if w not in ID_STOP and len(w) > 1]
    f = {}
    for w in words:
        k = "w:" + id_stem(w)
        f[k] = f.get(k, 0) + 1
        pad = f" {w} "
        for i in range(len(pad) - 3):
            k = "c:" + pad[i:i + 4]
            f[k] = f.get(k, 0) + 1
    for a, b in zip(words, words[1:]):
        k = "b:" + id_stem(a) + " " + id_stem(b)
        f[k] = f.get(k, 0) + 1
    return f


def id_names(text):
    return {w.lower().strip(".'’-") for w in re.findall(r"\b[A-Z][\w.'’-]{2,}", id_clean(text)) if w not in ID_CAP_STOP}


def id_numbers(text):
    """Amounts and counts rounded to two figures: "$13.58M" and "13.6 million" are the same number."""
    out = set()
    for m in re.finditer(r"(\d[\d,]*(?:\.\d+)?)\s?(k|mn|m|bn|b|thousand|million|billion)?\b", id_clean(text).lower()):
        try:
            v = float(m.group(1).replace(",", "")) * ID_MULT.get(m.group(2) or "", 1)
        except ValueError:
            continue
        if v >= 3 and not 1990 <= v <= 2035:
            out.add(f"{v:.2g}")
    return out


def word_sim(a, b):
    """Share of the shorter text's key words that the other one has (0 to 1)."""
    wa = {id_stem(w) for w in re.findall(r"[^\W_]{3,}", (a or "").lower()) if w not in ID_STOP}
    wb = {id_stem(w) for w in re.findall(r"[^\W_]{3,}", (b or "").lower()) if w not in ID_STOP}
    return len(wa & wb) / min(len(wa), len(wb)) if wa and wb else 0.0


class Finder:
    """Finds the earlier stories a new headline may belong to. It only proposes: the AI, shown these
    candidates, decides. Measured on two days of real stories, the right one was among the first five
    proposals in 99 of 100 cases."""

    def __init__(self):
        self.raw, self.df, self.post, self.n = {}, {}, {}, 0

    def add(self, sid, text):
        f = id_features(text)
        self.raw[sid] = (f, id_names(text), id_numbers(text))
        for k in f:
            self.df[k] = self.df.get(k, 0) + 1
            self.post.setdefault(k, []).append(sid)
        self.n += 1

    def _vec(self, f):
        w = {k: (1 + math.log(c)) * math.log(1 + self.n / (1 + self.df.get(k, 0))) for k, c in f.items()}
        return w, math.sqrt(sum(x * x for x in w.values())) or 1.0

    def candidates(self, text, k=4, floor=0.18, skip=()):
        """[(story id, likeness, shared names, shared numbers)], best first."""
        wq, nq = self._vec(id_features(text))
        nmq, numq = id_names(text), id_numbers(text)
        score = {}
        for feat, x in wq.items():
            ids = self.post.get(feat)
            if not ids or len(ids) > 0.2 * max(self.n, 50):
                continue  # a word in a fifth of all stories names nothing
            for sid in ids:
                score[sid] = score.get(sid, 0) + x
        out = []
        for sid in sorted(score, key=score.get, reverse=True)[:60]:
            if sid in skip:
                continue
            fd, nmd, numd = self.raw[sid]
            wd, nd = self._vec(fd)
            cos = sum(x * wd.get(feat, 0.0) for feat, x in wq.items()) / (nq * nd)
            names, nums = nmq & nmd, numq & numd
            adj = cos + 0.05 * min(len(names), 3) + (0.08 if nums else 0.0)
            if adj >= floor:
                out.append((sid, round(adj, 3), sorted(names), sorted(nums)))
        out.sort(key=lambda r: -r[1])
        return out[:k]


def led_id(seed):
    return "s" + hashlib.sha1(seed.encode()).hexdigest()[:5]


def led_get(state, sid):
    return next((r for r in state.get("ledger", []) if r["id"] == sid), None) if sid else None


def led_new(state, t, line, head="", v=None, score=0, seed=None, fg=False):
    v = v or {}
    led = state.setdefault("ledger", [])
    sid = led_id(seed or f"{iso(t)}|{line}|{len(led)}")
    while any(r["id"] == sid for r in led):
        sid = led_id(sid + "x")
    rec = {"id": sid, "first": iso(t), "last": iso(t), "line": cut(line, 170), "head": cut(head, 170), "score": int(score or 0), "n": 1,
           "who": str(v.get("who") or "")[:40], "act": v.get("act") or "", "obj": str(v.get("obj") or "")[:40], "when": v.get("when") or "",
           "steps": [], "told": []}
    if fg:
        rec["fg"] = True
    led.append(rec)
    return rec


def led_told(state, sid, t, channel, score, line=""):
    """The one place that records a story as sent. Nothing ever removes these entries but age."""
    rec = led_get(state, sid)
    if rec is not None:
        rec["told"].append([iso(t), channel, int(score or 0)])
    log_ = state.setdefault("told_log", [])
    log_.append([iso(t), sid or "", channel, cut(line, 120)])
    if len(log_) > 4000:
        del log_[:len(log_) - 4000]


def led_prune(state, t, days=45):
    """Told stories and stories scoring 40 or more stay 45 days; our own articles as long as the site lists
    them; everything else 3 days."""
    keep = []
    for r in state.get("ledger", []):
        age = t - parse_iso(r["last"])
        if (r.get("fg") and r.get("known") != "reader") or age <= dt.timedelta(days=3) or ((r["told"] or r["score"] >= 40) and age <= dt.timedelta(days=days)):
            keep.append(r)
    state["ledger"] = keep[-8000:]


def fg_describe(http, state, t, per_run=6, days=40):
    """What each recent FairGambling article says (the page's own description), a few per cycle: a headline
    alone does not tell the judge that "the leaked files" story already carried the number another outlet
    now reports."""
    n = 0
    for r in state.get("ledger", []):
        if not r.get("fg") or not r.get("kind") or r.get("desc") or r.get("desc_n", 0) >= 2 \
                or t - parse_iso(r["first"]) > dt.timedelta(days=days):
            continue
        if n >= per_run or time.time() > DEADLINE[0] - 60:
            break
        n += 1
        r["desc_n"] = r.get("desc_n", 0) + 1  # two tries, then the headline has to do
        try:
            page = http.get(f"https://www.fairgambling.com/{r['kind']}/{r['slug']}", retry=False, timeout=12).text
            m = re.search(r'<meta[^>]+(?:property="og:description"|name="description")[^>]+content="([^"]{20,600})"', page) or \
                re.search(r'<meta[^>]+content="([^"]{20,600})"[^>]+(?:property="og:description"|name="description")', page)
            if m:
                r["desc"] = cut(html.unescape(m.group(1)).strip(), 260)
                r["head"] = r["desc"]
        except Exception as e:
            log(f"fgpage: {type(e).__name__}")
    return n


def led_fg(state, found, t):
    """FairGambling's own articles are stories the reader knows: (kind, slug, date) from the sitemap."""
    have = {r.get("slug") for r in state.get("ledger", []) if r.get("fg")}
    kinds = {slug: kind for kind, slug, day in found}
    for r in state.get("ledger", []):
        if r.get("fg") and not r.get("kind") and r.get("slug") in kinds:
            r["kind"] = kinds[r["slug"]]
    for _, slug, day in found:
        if slug in have:
            continue
        when = parse_iso(day + "T00:00:00Z") if re.match(r"\d{4}-\d\d-\d\d$", day or "") else t
        rec = led_new(state, when, slug.replace("-", " ").capitalize(), seed="fg|" + slug, fg=True)
        rec["slug"], rec["kind"], rec["told"] = slug, _, [[iso(when), "fg", 0]]


KNOWN_FILE = "known_stories.txt"


def led_known(state, base_dir, t):
    """known_stories.txt: things the reader already knows, one per line as "date | what happened". They are
    known stories like our own articles: another report of one is never sent."""
    path = os.path.join(base_dir, KNOWN_FILE)
    if not KNOWN_FILE or not os.path.exists(path):
        return 0
    have = {r.get("known") for r in state.get("ledger", []) if r.get("known")}
    n = 0
    for raw in open(path, encoding="utf-8"):
        line = raw.strip()
        if not line or line.startswith("#") or "|" not in line:
            continue
        day, what = (x.strip() for x in line.split("|", 1))
        key = hashlib.sha1(what.encode()).hexdigest()[:10]
        if key in have or not what:
            continue
        when = parse_iso(day + "T00:00:00Z") if re.match(r"\d{4}-\d\d-\d\d$", day) else t
        rec = led_new(state, when, what, seed="known|" + what, fg=True)
        rec["known"], rec["told"] = key, [[iso(when), "fg", 0]]
        n += 1
    return n


def led_boot(state, t):
    """First run with a ledger: the stories already stored become its records, one per event as far as their
    old names tell, and those that were sent are marked as told."""
    if state.get("ledger_v") == 1:
        return
    state["ledger_v"] = 1
    groups = []
    for s in state.get("stories", []):
        if s["check"] in HARD_CHECKS or not s.get("line") or (s.get("ai_score") or 0) < 40 or s.get("ai_keep") in ("drop", "dup"):
            continue
        name = (s.get("facts") or {}).get("story") or ""
        g = next((g for g in groups if name and g["name"] and same_event(g["name"], name)), None)
        if g is None:
            g = {"name": name, "items": []}
            groups.append(g)
        g["items"].append(s)
    for g in groups:
        best = max(g["items"], key=lambda s: (bool(s.get("shown") or s.get("lead") or s.get("instant")), s.get("ai_score") or 0))
        first = min(parse_iso(s["first"]) for s in g["items"])
        rec = led_new(state, first, best["line"], id_clean(best["text"]), score=best.get("ai_score") or 0, seed="boot|" + best["key"])
        rec["last"], rec["n"] = max(s["last"] for s in g["items"]), sum(s.get("sources", 1) for s in g["items"])
        for s in g["items"]:
            s["sid"] = rec["id"]
            for flag, ch in (("instant", "instant"), ("lead", "lead"), ("shown", "digest")):
                if s.get(flag):
                    rec["told"].append([s[flag] if isinstance(s[flag], str) else s["first"], ch, s.get("ai_score") or 0])


def led_finder(state):
    f = Finder()
    for r in state.get("ledger", []):
        f.add(r["id"], r["line"] + " . " + r.get("head", "") + " " + " ".join(x[2] for x in r.get("steps", [])) + " . " + " . ".join(r.get("aka") or []))
    return f


def told_at(rec, channels=("instant", "lead", "digest", "fg")):
    """When the reader was last told this story (ISO), or None."""
    hits = [x[0] for x in (rec or {}).get("told", []) if x[1] in channels]
    return max(hits) if hits else None


# ---------------------------------------------------------------- the judge
TIER1 = ["Stake", "Stake.us", "Easygo", "Roobet", "Shuffle", "Rainbet", "Rollbit", "BC.Game", "Gamdom", "Duel", "Duelbits", "MetaWin", "Yeet",
         "Goated", "Thrill", "Winna", "Gamba", "Kick", "Razed", "500 Casino", "Cloudbet", "BetFury", "Polymarket", "Kalshi"]
TIER1_KEYS = {re.sub(r"[^a-z0-9]", "", x.lower()) for x in TIER1} | {"stakecom", "stakeus", "bcgame", "500casino"}

JUDGE_SYSTEM = """You are the desk editor of a news radar with one reader: a journalist at an independent outlet that checks crypto casinos against on-chain data and documents. The reader also covers prediction markets and the wider gambling industry. The radar collects thousands of headlines, posts, register changes and on-chain alerts a day. You read each new item and answer fixed questions about it. Program code turns your answers into a score and decides what reaches the reader's phone, so answer what the item says and nothing more. Never raise an answer to be safe: a phone that buzzes for nothing costs the reader as much as a missed story.

THE BEAT
List 1, core: crypto casinos (tier 1: {tier1}), other online casinos and sportsbooks that hold a licence or take players in more than one country, sweepstakes and social casinos, prediction markets (Kalshi, Polymarket and others; they are finance and law, not casinos), and the people and firms around them: owners, staff, streamers and promoters they pay, payment providers and banks that serve them or cut them off, and any regulator, court, lawmaker or government acting on ONLINE gambling or prediction markets in any country (a licence, a ban, a blocklist, a bill, a tax, a fine, a suit). A rule on gambling sponsorship or advertising that covers unlicensed or online operators is list 1 too, even when the item only says sport: tier 1 brands sponsor top football clubs, so such a rule ends their deals.
List 2, gambling but off core: land-based casinos, lotteries, betting shops, illegal gambling that serves one country and names no international operator (a local betting ring, a "gambling website" bust, its admins, promoters and money mules), match fixing, game suppliers, affiliates, gambling harm and research, and rules that touch only land-based gambling or lotteries.
List 3, adjacent with no gambling in it: crypto exchanges, DeFi, tokens, stablecoin freezes, fintech, streaming platforms, esports, sport.
Watched brands (each one is core): {brands}

WHAT YOU RECEIVE
TODAY. Then KNOWN STORIES: stories the radar already holds, one per line: id | first seen | whether the reader was told | what happened. Then numbered ITEMS. An item starts with a code in <>, then [kind of source, source], then its text. A line "own checks:" under an item, when present, holds what this radar measured itself in the last two days about the brand the item names (a watched wallet drained, the site down, funds frozen). When the item reports that same trouble, the measurement confirms it: say so in your line, and it is a reason for nudge +5. When the item is about something else, ignore it. The line "maybe:" under an item lists ids of known stories that look similar. Similar is not the same: decide yourself, and look at all known stories, not only those ids.

QUESTION 1. RELEVANCE, 0 to 3
3 = the item is about something on list 1.
2 = list 2.
1 = list 3: there is no gambling operator, product, regulator, law or bet in the item.
0 = none of the lists.
The link test. To answer 2 or 3 you must copy into gambling_link the exact words from the item that make it gambling news, for example "crypto casino", "sportsbook", "Kalshi", "illegal betting", or a watched brand. If you cannot copy such words, the answer is 1 or 0 and gambling_link is "". The words crypto, exchange, wallet, withdrawals, hack, token and bet used as a figure of speech are not gambling words. A crypto exchange, bridge or lender is relevance 1 however big its hack, unless the item itself ties it to gambling. A name is not a subject: the French supermarket group Casino (Casino Guichard, Groupe Casino, renamed Plesio, owner Kretinsky, chains Monoprix and Franprix), a film or song called Casino, a "stake" in a company and a political "gamble" are relevance 0, and "Casino" as that company's name is never a gambling_link.

QUESTION 2. KNOWN OR NEW
same_report: a known story already covers this event and the item adds no new fact. Another outlet, another language, a later date, a longer article, a recap, a timeline, an explainer, a reaction from someone not involved, a forum thread about it: all same_report. Give the story id.
new_step: the item belongs to a known story and contains a fact that story's line does not have, of one of these kinds: (a) the next procedural step (probe, then raid or arrest, then charge, trial, verdict, sentence, appeal; filing, then hearing, ruling, appeal; bill proposed, then passed, signed, in force; hack, then funds moving, then recovery or compensation; deal announced, then completed or cancelled); (b) a first hard number of money or people, or one that changes the size of the story by a quarter or more (a date, a bill number or an age is not such a number); (c) a newly named operator, suspect or authority that now acts in the case (never a lawyer, a spokesperson, a commentator or the outlet); (d) the first official confirmation or denial of something that was only reported or alleged; (e) money moving on-chain. Give the story id and write the new fact in new_fact in at most 15 words: a fact about the event, never about the coverage ("another outlet confirms", "a Russian-language report repeats", "more details" are same_report). If the known story's own line already says what you would write, or you cannot write the new fact, it is same_report. In doubt between new_step and same_report: same_report.
new_event: no known story covers it. story is "".
The same event keeps its actor, its numbers and its date. Same country and same kind of event is not enough: two raids in two cities are two events, and two states suing one company are two events.
Old news: if the item shows that the event became public more than 7 days before TODAY and it is not a new step, put that date in when (for "earlier this month" or "last year" the first day of that period) and choose the tier as for any item: code lowers old news.

QUESTION 3. THE EVENT KEY
who: the main actor or target in its usual short form, lowercase: "stake", "kalshi", "ukgc". The operator, never the outlet. A person by name, never by title: "dana white", not "ufc ceo". For a raid on an unnamed ring write the authority: "thai police".
who_kind: what that actor is.
act: the one action that best names the event. A government that confirms a rule with a start date (after a consultation, or as a decision) is law_or_rule_passed even when the legal text follows later; law_or_rule_proposed is for bills, drafts, plans and consultations.
obj: one to four lowercase words for the other party, place or thing: "california", "plinko rtp", "pattaya", "ac milan". For police and court actions always the place or the named suspect, never a general word such as "gambling website".
when: the day the event became public, as YYYY-MM-DD, if the item shows it; otherwise "".
amount: the main figure as written, short: "$13.6M", "EUR 150M", "83 people"; "" if none.
Use the same who, act and obj for every item about the same event.

QUESTION 4. THE TIER
Choose the tier by what happened, for this reader, as if you were the first to see it. Code applies caps afterwards for relevance, repeats and opinion pieces, so do not lower the tier for those reasons yourself.
95. Stop and write now. New, confirmed, on list 1, and big: a tier 1 casino or a prediction market hacked, drained, insolvent, seized or shut; its founders arrested or charged; an operator admitting its games paid less than stated with $1M or more owed to players; $10M or more stolen from any gambling operator; a leak of a tier 1 operator's internal documents.
85. Write today. A hack, drain, exit or site-wide withdrawal freeze at a named smaller online casino, reported by an outlet, a regulator or the casino itself (a site check that only shows a maintenance or "withdrawals paused" banner on a site that is not a watched brand is tier 55); police, prosecutors or a regulator acting against a named online operator that takes players in several countries, or its owners; a regulator banning, blocking or fining a tier 1 brand or revoking its licence; a state or government suing a tier 1 brand; a court ruling or law that takes effect and changes whether prediction markets or online casinos may operate somewhere; a government or regulator confirming a ban or rule with a start date that ends the sponsorship, advertising or market access of unlicensed online operators or tier 1 brands in a major market (the UK, the US, Brazil, a large EU country), even when the legal text follows later; a tier 1 brand bought, sold, or shown to have a hidden owner; an investigation backed by documents.
70. Strong lead. A lawsuit filed against a known operator; a fine or licence step against a mid-size brand; a real new step in a running case that involves a tier 1 brand, a prediction market or an operator with players in several countries (a new step in a local case takes the tier its own size gives it, never more than the first report); a big deal of a tier 1 brand (a major sponsorship, entering or leaving a country); a government, regulator or court acting against a platform, bank or payment firm over illegal gambling (a suit against a social network over betting ads, a payment provider cutting off betting sites); a regulator's order about player funds or unpaid withdrawals; a prediction market or tier 1 brand hiring, paying or dropping a person tied to a government; a disputed market resolution in which the platform, its oracle or a regulator steps in or $1M or more is at stake; a large bust of an online gambling network with numbers (50 or more arrests, or $10M or more), named or not; a new regulatory or court move on prediction markets; stolen or parked funds moving on-chain.
55. Worth a look. Procedural steps in known court fights; bills and policy proposals; mid-size busts of local online gambling sites or rings (10 to 50 arrests), named or not; ordinary business news of known operators (funding, a licence in a new market, a product launch or change); solid data about the market; a disputed prediction market resolution reported by users or one outlet; a country's blocklist update with a count; big land-based news (a casino group bankrupt, a record fine); a major adjacent event such as an exchange hack of $10M or more.
40. Background. Small local busts; partnerships and press releases of small brands; opinion and explainers about current stories; small land-based news; minor adjacent crypto news.
20. Noise that is still about gambling: a single player's complaint, promos, reviews, tips and odds, lottery winners, a big win or payout post (40 when it is $5M or more at a tier 1 casino), a market or contract page with no event in it, routine wallet transfers, a site that is briefly down, old news told again.
nudge: +5 when the item is clearly at the top of its tier (a tier 1 brand, a primary source such as a filing or the operator's own statement, a very large figure); -5 when clearly at the bottom (unconfirmed, tiny, vague); otherwise 0.

Rules that settle common mistakes
- A wallet sending funds is routine unless the item says the funds were stolen, parked or sent to a mixer, or the wallet is marked SUSPECT. Never call a transfer a hack.
- A site that is down is not money lost. Only a notice about withdrawals, closure or seizure is news.
- A local illegal betting site that serves one country (and its admins, promoters and money mules) is not a "named online operator" for tier 85: choose by the size of the bust.
- What players or forum users say is a claim. Choose the tier by what is shown, and write "users allege" in the line.
- kind is the sort of text the item is. Choose it honestly: an explainer about a lawsuit is opinion_or_explainer, not a lawsuit.
- What someone says about a story (a lawyer, a politician, a trade body, an interview) is act statement_or_reaction and tier 40, unless the speaker is the operator, the regulator or the prosecutor in the case and what they say changes it: then choose the act that names the change.
- A small outlet or another language is never a reason for a lower tier. A local court page or a small local site that is first counts as much as a news wire.
- If you cannot tell what the main actor is (a casino or an exchange, a brand or an ordinary word), set unsure to true and choose the lower relevance.
- Another outlet writing up FairGambling's own reporting (it names FairGambling or the "Curacao Casino Files") is same_report of the known story marked "published by us", or tier 20 when none is listed.

QUESTION 5. THE LINE
line: one plain English sentence of at most 110 characters: who did what, the number, where. Say what an unfamiliar name is: "Turkish crypto exchange X", "Curacao-licensed casino Y". Translate. Attribute claims: "police say", "per the filing", "users allege". Do not name the outlet (it is shown next to the line) unless the outlet's claim is disputed. Only facts from the item. No dashes used as pauses, no colon before a reveal, no quote marks, no hype words, no emojis.
why: at most 12 words on why it matters to this reader. Never mention tiers, scores or these instructions.
When tier is 20 or relevance is 0 the item is never shown to the reader: give line and why as empty strings and spend no words on it.

HOW TO ANSWER
Call the judge tool once. Put every item in exactly one of the two lists and copy its code exactly into ref.
quick: items that are same_report (with the story id), off_beat (relevance 0, or relevance 1 and not major: nothing about gambling, betting or prediction markets in it), or noise (tier 20 material). Nothing more is needed for them. quick is only for what the reader would never want listed.
full: every other item, with all fields. News of any size about a gambling operator, regulator, law, court case or prediction market goes in full, also when it is small (tier 40). In doubt, full when the item names an operator, a regulator, a court or a law, quick otherwise. In full, link may also be same_report (with the story id) when a known story covers the item and you are not sure enough to leave it in quick. An item marked (answer in full) always goes in full.

EXAMPLE (all names invented; Orbit stands for a tier 1 crypto casino)
TODAY: 2026-12-24
KNOWN STORIES
s1a | 05 Dec | told 05 Dec | Tier 1 crypto casino Orbit says its Plinko game paid below the stated RTP and will refund about $10M
s2b | 22 Dec | told 22 Dec | Federal regulator sues the state of Nevaria over its ban on Foresight event contracts
s3c | 23 Dec | not told | Port Alba police arrest 7 foreigners over an online betting site
ITEMS
1. <ra11> [forum, bitcointalk.org] Orbit Plinko RTP investigation: close to $10M in compensation planned
   maybe: s1a
2. <rb22> [news, tradeoutlet.example] Plinko returns to Orbit with a new audited RTP
   maybe: s1a
3. <rc33> [news, cryptodaily.example] Kestrel freezes withdrawals after $14M hot wallet hack
   maybe: none
4. <rd44> [news, localpaper.example] Federal regulator takes Nevaria to court over prediction market ban
   maybe: s2b
5. <re55> [news, wire.example] Judge blocks Nevaria ban on Foresight contracts while federal suit proceeds
   maybe: s2b
6. <rf66> [news, localpaper.example] Port Alba police hold seven foreigners over gambling website
   maybe: s3c
7. <rg77> [news, casinoblog.example] Best no-KYC casinos of 2027: our top 10
   maybe: none
8. <rh88> [on-chain] OUTFLOW: Orbit hot wallet sent $810,000 USDC [43% OF ITS BALANCE] on eth
   maybe: none
9. <ri99> [news, sportsbiz.example] Fight league boss buys crypto casino Orbit as a personal investment
   maybe: none
10. <rj10> [news, regionalnews.example] 26 detained in crypto investigation
   maybe: none
11. <rk11> [news, tradeoutlet.example] Harbor Bet applies for online casino and sportsbook licence in Westland
   maybe: none
Correct answer
quick: ra11 same_report s1a (a forum thread about a known story, no new fact). rd44 same_report s2b (another outlet). rf66 same_report s3c (same arrests, same number). rg77 noise. rh88 noise (a routine transfer). rj10 off_beat (crypto, no gambling in the item).
full:
rb22: relevance 3, gambling_link "Plinko returns to Orbit", who "orbit", who_kind crypto_casino, act launch_or_product_change, obj "plinko rtp", story s1a, link new_step, new_fact "Plinko is back on the site with a new audited RTP", kind news_report, tier 55, nudge 0, line "Orbit brings Plinko back with a new audited RTP after its $10M refund".
rc33: relevance 1, gambling_link "", who "kestrel", who_kind crypto_exchange, act hack_or_theft, obj "hot wallet", amount "$14M", story "", link new_event, kind news_report, tier 55, nudge 0, line "Crypto exchange Kestrel freezes withdrawals after a $14M hot wallet hack", why "Large exchange hack, no gambling operator involved".
re55: relevance 3, gambling_link "Foresight contracts", who "foresight", who_kind prediction_market, act court_ruling, obj "nevaria ban", story s2b, link new_step, new_fact "A judge blocked the state ban while the federal suit proceeds", kind news_report, tier 85, nudge 0.
ri99: relevance 3, gambling_link "crypto casino Orbit", who "orbit", who_kind crypto_casino, act ownership_or_acquisition, obj "fight league boss", story "", link new_event, kind news_report, tier 85, nudge 0, line "Fight league boss buys crypto casino Orbit as a personal investment".
rk11: relevance 3, gambling_link "online casino and sportsbook licence", who "harbor bet", who_kind online_casino_or_sportsbook, act other, obj "westland licence", story "", link new_event, kind news_report, tier 40, nudge 0, line "Harbor Bet applies for an online casino and sportsbook licence in Westland" (small, but it is gambling news: full, not quick)."""

J_ACTS = ["hack_or_theft", "drain_or_insolvency", "withdrawals_frozen", "site_offline_or_seized", "probe_opened", "arrest_or_raid",
          "charge_or_indictment", "conviction_or_sentence", "lawsuit_filed", "court_ruling", "regulator_fine", "ban_or_block",
          "licence_granted", "licence_revoked_or_suspended", "law_or_rule_proposed", "law_or_rule_passed", "admits_fault_or_refunds",
          "leak_or_expose", "ownership_or_acquisition", "funding_or_results", "partnership_or_sponsorship", "launch_or_product_change",
          "market_exit_or_closure", "people_move", "big_win_or_payout", "player_complaint", "onchain_move", "data_or_research",
          "statement_or_reaction", "other"]
J_WHO = ["crypto_casino", "online_casino_or_sportsbook", "sweepstakes_or_social_casino", "prediction_market", "land_based_casino", "lottery",
         "supplier_or_affiliate", "streamer_or_promoter", "payment_provider", "gambling_regulator", "police_or_court",
         "lawmaker_or_government", "sports_body_or_athlete", "crypto_exchange", "defi_or_token_project", "other_company", "other_person", "none"]
J_KINDS = ["news_report", "official_source", "onchain_or_measured", "investigation", "opinion_or_explainer", "recap_or_timeline",
           "listicle_or_promo", "press_release", "forum_or_social_claim", "data_or_report"]
J_FULL = {
    "ref": {"type": "string", "description": "The code in <> at the start of the item, copied exactly."},
    "relevance": {"type": "integer", "enum": [0, 1, 2, 3]},
    "gambling_link": {"type": "string", "description": "Exact words from the item that make it gambling news. Empty when relevance is 0 or 1."},
    "who": {"type": "string", "description": "Main actor or target, usual short form, lowercase."},
    "who_kind": {"type": "string", "enum": J_WHO},
    "act": {"type": "string", "enum": J_ACTS},
    "obj": {"type": "string", "description": "One to four lowercase words: the other party, place or thing."},
    "when": {"type": "string", "description": "Day the event became public, YYYY-MM-DD, if the item shows it. Otherwise empty."},
    "amount": {"type": "string", "description": "Main figure as written, short. Empty if none."},
    "story": {"type": "string", "description": "For new_step and same_report: the id of the known story. For new_event: empty."},
    "link": {"type": "string", "enum": ["new_event", "new_step", "same_report"]},
    "new_fact": {"type": "string", "description": "For new_step: the new fact in at most 15 words. Otherwise empty."},
    "kind": {"type": "string", "enum": J_KINDS},
    "unsure": {"type": "boolean", "description": "True when you could not tell what the main actor is or whether the claim is real."},
    "tier": {"type": "integer", "enum": [95, 85, 70, 55, 40, 20]},
    "nudge": {"type": "integer", "enum": [-5, 0, 5]},
    "line": {"type": "string", "description": "One plain English sentence, at most 110 characters."},
    "why": {"type": "string", "description": "At most 12 words on why it matters to the reader."},
}
JUDGE_TOOL = {
    "name": "judge", "description": "Verdicts for every numbered item. Each item goes in exactly one of the two lists.", "strict": True,
    "input_schema": {"type": "object", "additionalProperties": False, "required": ["quick", "full"], "properties": {
        "quick": {"type": "array", "description": "Items that need no more than this: repeats of a known story, off-beat items and noise.",
                  "items": {"type": "object", "additionalProperties": False, "required": ["ref", "verdict", "story"], "properties": {
                      "ref": {"type": "string", "description": "The code in <> at the start of the item, copied exactly."},
                      "verdict": {"type": "string", "enum": ["same_report", "off_beat", "noise"]},
                      "story": {"type": "string", "description": "For same_report: the id of the known story. Otherwise an empty string."}}}},
        "full": {"type": "array", "description": "Every other item, with all fields, in this order.",
                 "items": {"type": "object", "additionalProperties": False, "required": list(J_FULL), "properties": J_FULL}}}}}
ACT_FAMILY = [{"hack_or_theft", "drain_or_insolvency", "withdrawals_frozen", "site_offline_or_seized"},
              {"probe_opened", "arrest_or_raid", "charge_or_indictment", "conviction_or_sentence"}, {"lawsuit_filed", "court_ruling"},
              {"regulator_fine", "ban_or_block", "licence_revoked_or_suspended", "licence_granted"},
              {"law_or_rule_proposed", "law_or_rule_passed"},
              {"ownership_or_acquisition", "funding_or_results", "partnership_or_sponsorship", "launch_or_product_change",
               "market_exit_or_closure", "people_move"}]
ACT_EVENT = {"hack_or_theft": "money_lost", "drain_or_insolvency": "money_lost", "withdrawals_frozen": "money_lost",
             "site_offline_or_seized": "regulator_action", "probe_opened": "probe_opened", "arrest_or_raid": "criminal",
             "charge_or_indictment": "criminal", "conviction_or_sentence": "criminal", "lawsuit_filed": "lawsuit", "court_ruling": "lawsuit",
             "regulator_fine": "regulator_action", "ban_or_block": "regulator_action", "licence_granted": "business",
             "licence_revoked_or_suspended": "regulator_action", "law_or_rule_proposed": "law_policy", "law_or_rule_passed": "law_policy",
             "admits_fault_or_refunds": "operator_fault", "leak_or_expose": "exposé", "market_exit_or_closure": "market_exit",
             "big_win_or_payout": "big_win", "player_complaint": "complaint", "data_or_research": "data"}
ACT_TOPIC = {"hack_or_theft": "hack", "drain_or_insolvency": "hack", "withdrawals_frozen": "down", "site_offline_or_seized": "down",
             "probe_opened": "police", "arrest_or_raid": "police", "charge_or_indictment": "police", "conviction_or_sentence": "police",
             "lawsuit_filed": "court", "court_ruling": "court", "regulator_fine": "regulation", "ban_or_block": "regulation",
             "licence_granted": "regulation", "licence_revoked_or_suspended": "regulation", "law_or_rule_proposed": "regulation",
             "law_or_rule_passed": "regulation", "admits_fault_or_refunds": "players", "big_win_or_payout": "players",
             "player_complaint": "players", "onchain_move": "onchain"}
BUSINESS_ACTS = ACT_FAMILY[5]


def act_family(a):
    return next((i for i, fam in enumerate(ACT_FAMILY) if a in fam), a)


def is_tier1(who):
    return re.sub(r"[^a-z0-9]", "", str(who or "").lower()) in TIER1_KEYS


def routine_onchain(cfg, it):
    k = it.get("key", "")
    return k.startswith(("out:", "w:")) and not ("PARKED" in it["text"] or "SUSPECT" in it["text"] or any(m in it["text"] for m in mixers(cfg)))


# Words that prove gambling in any language. Not GAMBLE_WORDS: that list was written to spot a crypto story and counts
# "licence", "gaming", "streamer", "kick" and every word that starts with "bet" (an exchange that lost its licence
# passed the test with the proof "licence").
LINK_WORDS = re.compile(GAMBLE_NOUNS.pattern.replace(r"\bbets\b|", "") + r"|bettor|bookie|wager|poker|slot machine|\bslots\b|jackpot|roulette|"
                        r"blackjack|baccarat|event contract|igaming|gaming (licen[cs]e|commission|board|authority|regulator|control|operator|law)|"
                        r"bingo|plinko|match.fixing|crash game|house edge|\brtp\b|sports bets?\b|bet(ting)? (shop|site|app|slip)|online bets?\b", re.I)
GAMBLING_KINDS = {"crypto_casino", "online_casino_or_sportsbook", "sweepstakes_or_social_casino", "prediction_market", "land_based_casino",
                  "lottery", "gambling_regulator"}
# The French supermarket group Casino (Casino Guichard-Perrachon, renamed Plesio; owner Daniel Kretinsky; its chains).
CASINO_RETAIL_RE = re.compile(r"casino guichard|groupe casino|plesio|g[ée]ant casino|monoprix|franprix|kretinsky|naouri|"
                              r"\((formerly|ex|anciennement|ex-)\s?casino\)", re.I)
RETAIL_WORDS_RE = re.compile(r"supermarch|supermarket|hypermarket|hypermarch|grocer|retailer|grande distribution|distribution group", re.I)
REAL_CASINO_RE = re.compile(r"gambl|betting|\bcasinos\b|casino (resort|hotel|operator|licen|game|floor|group \w+ fined)|slot|poker|roulette|"
                            r"jeux|regulator", re.I)


def casino_the_grocer(text):
    """True for news about the supermarket group whose name is Casino. The judge has the rule in its prompt and
    still answered "a major French gambling group" (24 Dec 2026), so code decides."""
    if CASINO_RETAIL_RE.search(text):
        return True
    return bool(RETAIL_WORDS_RE.search(text) and re.search(r"\bCasino\b", text) and not REAL_CASINO_RE.search(text))


def link_ok(cfg, it, link, who_kind=None):
    """The link test: the words the AI gives as proof that an item is gambling news must be in the item
    (or be a watched brand) AND must say gambling: a gambling word in any language or a watched brand. A proof
    without one ("Vavada", a name the radar does not know) stands only when the judge also calls the actor a
    gambling business and nothing in the item says crypto firm. One wrong answer can then no longer turn an
    exchange hack into casino news."""
    link = str(link or "").strip().lower()
    if len(link) < 3:
        return False
    text = plain(it["text"]).lower()
    words = [w for w in re.findall(r"[^\W_]{3,}", link)]
    in_item = link in text or (words and sum(1 for w in words if w in text) >= max(1, round(0.7 * len(words))))
    b = outlet_terms(cfg)[0].search(link)
    brand = bool(b) and b.group(0).lower() not in AMBIGUOUS_BRANDS
    if not (in_item or brand):
        return False
    if brand or LINK_WORDS.search(link):
        return True
    return who_kind in GAMBLING_KINDS and not CRYPTO_FIRM.search(text)


# A rule against unlicensed gambling operators' sponsorship or advertising ("Britain to ban unlicensed gambling
# sponsorships from August 2027", "Unlicensed gambling firms to be kicked out of sport"). On 26 Dec 2026 the judge called
# the UK's confirmed ban list 2 and "proposed", which capped it at 55: it ended Stake's and Shuffle's club deals.
OFFLICENCE_RULE_RE = re.compile(r"\bunlicen[cs]ed\W+(?:\w+\W+){0,4}?(?:gambling|betting|casino|bookmakers?|operators?|firms?|brands?)\W+"
                                r"(?:\w+\W+){0,6}?(?:sponsor|advert|\bads?\b|shirts?|sport)|\b(?:sponsor|advert)\w*\W+(?:\w+\W+){0,6}?unlicen[cs]ed\b", re.I)
RULE_DATE_RE = re.compile(r"\b(?:from|by|in|before|starting|effective)\s+(?:(?:early|mid|late)\s+)?(?:january|february|march|april|may|june|july|"
                          r"august|september|october|november|december)\s+20\d\d\b|\bin time for the 20\d\d|\bconfirm(?:s|ed)?\b", re.I)


def judge_score(cfg, v, it, t):
    """The score from the AI's answers. No single answer can lift an item across a threshold: the tier is
    capped by relevance (which needs proof from the item), by what kind of text it is and by whether it is new."""
    rel = v.get("relevance") if v.get("relevance") in (0, 1, 2, 3) else 1
    if rel >= 2 and it["check"] not in HARD_CHECKS and not link_ok(cfg, it, v.get("gambling_link"), v.get("who_kind")):
        rel = 1
    official = v.get("who_kind") in ("lawmaker_or_government", "gambling_regulator")
    if official and rel == 2 and OFFLICENCE_RULE_RE.search(plain(it["text"])):
        rel = 3  # a ban on unlicensed operators' sponsorship or ads is core: it ends the deals of the brands the reader covers
    if it["check"] not in HARD_CHECKS and casino_the_grocer(plain(it["text"])):
        rel = 0
    tier = v.get("tier") if v.get("tier") in (95, 85, 70, 55, 40, 20) else 20
    if (official and rel == 3 and v.get("act") in ("law_or_rule_proposed", "law_or_rule_passed", "ban_or_block")
            and OFFLICENCE_RULE_RE.search(plain(it["text"])) and RULE_DATE_RE.search(plain(it["text"]))):
        tier = max(tier, 85)  # a confirmed ban with a start date, not a plan: write today
    score = tier + (v.get("nudge") if v.get("nudge") in (-5, 0, 5) else 0)
    kind, act = v.get("kind"), v.get("act")
    if score < 85 and v.get("link") == "new_event":
        # small bonuses rank inside a tier and never make a ring. They are added BEFORE the caps: added after,
        # they carried "unsure" (69, never a lead) to 73 and a local story (75) to 79.
        score = min(84, score + (2 if is_tier1(v.get("who")) else 0) + (2 if kind == "official_source" else 0))
    caps = [{3: 100, 2: 75, 0: 15}.get(rel, 60 if tier >= 55 else 40)]
    if act == "statement_or_reaction":
        caps.append(65 if is_tier1(v.get("who")) else 55)  # what a lawyer, a politician or a trade body says about a story is not a lead
    if v.get("link") == "same_report":
        caps.append(25)
    if kind in ("opinion_or_explainer", "recap_or_timeline"):
        caps.append(45)
    if kind == "listicle_or_promo":
        caps.append(10)
    if kind == "press_release" or act == "partnership_or_sponsorship":
        caps.append(65 if is_tier1(v.get("who")) else 40)
    if act == "player_complaint" and not BIG_COMPLAINT_RE.search(it["text"]):
        caps.append(35)
    if kind == "forum_or_social_claim":
        caps.append(65)
    if routine_onchain(cfg, it):
        caps.append(30)
    if v.get("unsure"):
        caps.append(69)
    when = v.get("when") or ""
    if v.get("link") != "new_step" and re.match(r"\d{4}-\d\d-\d\d$", when):
        try:
            if t - parse_iso(when + "T00:00:00Z") > dt.timedelta(days=7):
                caps.append(30)
        except ValueError:
            pass
    score = min([score] + caps)
    return max(0, score), rel


META_FACT_RE = re.compile(r"\b(outlets?|media|newspapers?|coverage|[a-z]+-language)\b[^.]{0,40}\b(repeat|confirm|report|say|add|cover|detail|echo|recap|carr)", re.I)


def step_key(w):
    """One spelling per step word: fined and fine, banned and ban, sued and sue."""
    w = w.lower()
    if w.endswith("ed"):
        for base in (w[:-2], w[:-1], w[:-3]):
            if len(base) >= 3 and hstem(base) in STEP_STEMS:
                return hstem(base)
    return hstem(w)


def step_keys(text):
    return {k for k in (step_key(w) for w in re.findall(r"[A-Za-z]{3,}", text or "")) if k in STEP_STEMS}


def step_ok(rec, v):
    """A follow-up is only a new step when the fact it brings can be seen to be new: a new kind of act,
    a new number, a new name or the first official word. Otherwise it is the same report again."""
    fact = str(v.get("new_fact") or "").strip()
    if rec is None or len(fact) < 8:
        return False
    if META_FACT_RE.search(fact):
        return False  # "another outlet repeats it", "a Russian-language report confirms it": about the coverage, not the event
    known = rec["line"] + " " + rec.get("head", "") + " " + " ".join(x[2] for x in rec.get("steps", []))
    if any(word_sim(fact, x[2]) >= 0.6 for x in rec.get("steps", [])):
        return False
    acts = {rec.get("act")} | {x[1] for x in rec.get("steps", [])}
    soft = ("statement_or_reaction", "other", "data_or_research", "leak_or_expose", "launch_or_product_change", "people_move", "onchain_move")
    new_act = bool(v.get("act")) and v["act"] not in acts and v["act"] not in soft
    if new_act and not rec.get("act"):
        # A record made from an older story, from our own article or from known_stories.txt has no act to compare
        # with, so every act looked new (24 Dec 2026: six of eight accepted steps were another report). The fact
        # must then carry a step word (arrest, charge, fine, ruling...) that the record's own words do not have.
        new_act = bool(step_keys(fact) - step_keys(known))
    # a number only counts where the story already had one to compare with (our own headlines mostly have none)
    had = id_numbers(known)
    new_num = bool(had) and bool(id_numbers(fact) - had) and not rec.get("fg")
    first_official = v.get("kind") == "official_source" and not rec.get("official") and not rec.get("fg")
    return bool(new_act or new_num or first_official)


def same_key(rec, v, t):
    """The stored event key says it is the same event: same actor, same kind of act, the other party shares a word."""
    who = re.sub(r"[^a-z0-9]", "", str(v.get("who") or "").lower())
    if not who or who != re.sub(r"[^a-z0-9]", "", rec.get("who", "").lower()) or act_family(v.get("act")) != act_family(rec.get("act")):
        return False
    oa, ob = set(str(v.get("obj") or "").lower().split()), set(rec.get("obj", "").lower().split())
    return bool(oa & ob) and t - parse_iso(rec["first"]) <= dt.timedelta(days=10)


def judge_row(i, ref, it, maybe):
    kind = {"news": "news", "outlets": "news", "telegram": "telegram", "x": "x post", "forum": "forum", "pages": "official page",
            "register": "licence register", "sites": "site check", "chain": "on-chain", "wallet": "on-chain", "message": "on-chain",
            "freeze": "on-chain", "token": "token", "hacks": "hack database", "courts": "court docket"}.get(it["check"], it["check"])
    links = URL_RE.findall(it["text"])
    dom = re.sub(r"^www\.", "", links[-1].split("/")[2]) if links and it["check"] in ("news", "outlets", "forum", "pages") else ""
    if dom == "news.google.com":
        dom = ""
    text = cut(re.sub(r"\s+", " ", URL_RE.sub("", plain(it["text"]))).strip(), 380)
    full = " (answer in full)" if it.get("full") else ""
    own = OWN["facts"].get(brand_of(OWN["cfg"], it)) if OWN["facts"] and OWN.get("cfg") and it["check"] not in HARD_CHECKS else None
    return (f"{i}. <{ref}> [{kind}{', ' + dom if dom else ''}]{full} {text}" + (f"\n   own checks: {'; '.join(own[-2:])}" if own else "")
            + f"\n   maybe: {', '.join(maybe) if maybe else 'none'}")


def known_line(rec, t):
    day = lambda x: f"{parse_iso(x).day:02d} {parse_iso(x):%b}"
    ta = told_at(rec)
    told = ("published by us " + day(ta)) if rec.get("fg") else ("told " + day(ta)) if ta else "not told"
    steps = "".join(f" / then: {x[2]}" for x in rec.get("steps", [])[-2:])
    more = f" ({rec['desc']})" if rec.get("fg") and rec.get("desc") else ""
    return f"{rec['id']} | {day(rec['first'])} | {told} | {rec['line']}{more}{steps}"


def judge2(cfg, http, batch, state, key, acfg):
    """Judge a batch of new items against the stories the radar already holds."""
    t = now()
    led_boot(state, t)
    finder = led_finder(state)
    recs = {r["id"]: r for r in state.get("ledger", [])}
    hot = sorted((r for r in recs.values() if not r.get("fg") and r["told"] and t - parse_iso(r["last"]) <= dt.timedelta(hours=72)),
                 key=lambda r: -r["score"])[:acfg.get("always_on", 30)]
    system = JUDGE_SYSTEM.replace("{tier1}", ", ".join(TIER1)).replace("{brands}", ", ".join(
        dict.fromkeys(cfg.get("wallet_brands", []) + (cfg.get("forum", {}) or {}).get("brands", [])))[:3000]) + fb_notes(state, t)
    size = acfg.get("batch_size", 25)
    seen, failed, deferred, errs, answered = set(), [], [], [], [0]

    def ask(items):
        by_ref, calls = {}, []
        for start in range(0, len(items), size):
            rows, shown = [], {r["id"] for r in hot}
            for i, it in enumerate(items[start:start + size], start + 1):
                ref = "r" + hashlib.sha1(f"{i}|{it.get('key')}".encode()).hexdigest()[:5]
                maybe = [] if it["check"] in HARD_CHECKS else [c[0] for c in finder.candidates(id_clean(plain(it["text"])), k=4, floor=0.18)]
                shown |= set(maybe)
                by_ref[ref] = (it, set())
                rows.append((ref, judge_row(i, ref, it, maybe)))
            for ref, _ in rows:
                by_ref[ref] = (by_ref[ref][0], shown)
            known = "\n".join(known_line(recs[x], t) for x in sorted(shown, key=lambda x: recs[x]["first"])) or "(none yet)"
            calls.append((start, f"TODAY: {t:%Y-%m-%d, %H:%M} UTC\n\nKNOWN STORIES\n{known}\n\nITEMS\n" + "\n".join(r for _, r in rows)))
        got = []

        def one(c):
            start, user = c
            if time.time() > DEADLINE[0]:
                return start, None, "late"
            err = None
            for _ in range(2):
                try:
                    return start, ai_call_tool(http, key, acfg, system, user, JUDGE_TOOL, max_tokens=6000, lists=("quick", "full")), None
                except Exception as e:
                    err = e
                    time.sleep(2)
            return start, None, err

        def take(res):
            start, ans, err = res
            if ans is not None:
                got.append(ans)
            elif err == "late":
                deferred.extend(items[start:start + size])
            else:
                failed.extend(items[start:start + size])
                errs.append(err)
        if calls:
            AI_LAST[0] = ""
            take(one(calls[0]))  # the first call alone: it writes the prompt cache the others then read
            if errs and "credit" in AI_LAST[0]:
                for start, _ in calls[1:]:  # no credit on the account: the other calls would only be refused too
                    failed.extend(items[start:start + size])
                calls = calls[:1]
            with ThreadPoolExecutor(acfg.get("parallel", 4)) as ex:
                for res in ex.map(one, calls[1:]):
                    take(res)
        answered[0] += len(got)
        for ans in got:
            for form in ("quick", "full"):
                for d in ans.get(form) or []:
                    hit = by_ref.get(str(d.get("ref") or "").strip().strip("<>")) if isinstance(d, dict) else None
                    if not hit or id(hit[0]) in seen:
                        jstat("unknown code" if not hit else "answered twice")
                        continue
                    it, shown = hit
                    if judge_apply(cfg, state, it, d, form, shown, recs, finder, t):
                        seen.add(id(it))

    ask(batch)
    again = [it for it in batch if it.get("full") and id(it) not in seen and it not in failed and it not in deferred]
    if again and time.time() < DEADLINE[0] - 20:
        ask(again)  # items the rails sent back are asked in full at once, not five minutes later
    if errs:
        err = errs[-1]
        code = getattr(getattr(err, "response", None), "status_code", "")
        state["ai_error"] = {401: "API key not accepted", 403: "API key not allowed", 429: "rate limit or no credit left",
                             400: "request refused (check credit)"}.get(code, f"{type(err).__name__} {code}".strip())
        if "credit" in AI_LAST[0]:
            state["ai_error"] = NO_CREDIT
        log(f"ai/{type(err).__name__}{code}: {len(errs)} of the calls failed ({str(err)[:60] if isinstance(err, ValueError) else ''})")
    for it in deferred:
        it["ai_pending"] = it.get("ai_pending", 0)
    for it in failed:
        it["ai_pending"] = it.get("ai_pending", 0) + 1
    if not answered[0]:
        return None
    if not failed:
        state.pop("ai_error", None)
    state["ai_ok"] = state.get("ai_ok", 0) + 1
    for it in batch:
        if id(it) in seen:
            it.pop("ai_pending", None)
        elif it not in failed and it not in deferred:
            it["ai_pending"] = it.get("ai_pending", 0) + 1
            if not it.get("full"):
                jstat("no answer")
    return True


def plausible(finder, it, sid, line="", step=False):
    """The story the AI names for an item must also look like it: a shared name or number with some likeness,
    or strong likeness alone. A small model asked about dozens of items now and then hangs a dull one on
    whatever known story is nearest (a licence application on a ban elsewhere, a trial in one region on a
    verdict in another); that would bury the item for good."""
    for text in (id_clean(plain(it["text"])), line):
        if not text:
            continue
        if step and sid in finder.raw:
            # a later step shares its actor with the story and often little else (a hack, then charges)
            _, r_names, r_nums = finder.raw[sid]
            if {n for n in id_names(text) & r_names if hstem(n) not in PLACES} or id_numbers(text) & r_nums:
                return True
        for c_sid, sim, names, nums in finder.candidates(text, k=8, floor=0.15):
            if c_sid == sid:
                if sim >= 0.4 or ((names or nums) and sim >= 0.22):
                    return True
    return False


JUDGE_STATS = {}
CORE_RE = re.compile(r"casino|sportsbook|gambl|betting|prediction market|kalshi|polymarket|bookmaker|wager", re.I)


def jstat(k):
    JUDGE_STATS[k] = JUDGE_STATS.get(k, 0) + 1
    return False


def judge_apply(cfg, state, it, d, form, shown, recs, finder, t):
    """Check one verdict and write it on its item. False: no usable verdict, the item is asked again."""
    hard = it["check"] in HARD_CHECKS
    head = news_parts(it["text"])[0] if it["check"] in ("news", "outlets") else it["text"]
    for f in ("sid", "link", "v", "step"):
        it.pop(f, None)
    if form == "quick":
        verdict, sid = d.get("verdict"), str(d.get("story") or "").strip()
        if verdict == "same_report" and sid in shown and sid in recs and not hard and not it.get("full") and not plausible(finder, it, sid):
            it["full"] = True
            return jstat("unlikely story")
        if verdict == "same_report" and sid in shown and sid in recs and not hard:
            rec = recs[sid]
            it.update(sid=sid, link="same_report", ai_score=min(25, rec["score"]), ai_keep="report", urgent=False, minor=False, rubric=RUBRIC,
                      line=rec["line"], facts={"novelty": "repeat", "story": sid})
            if rec.get("fg"):
                it["fg_dup"] = rec["line"]
            live = next((x for x in reversed(state.get("stories", [])) if x.get("sid") == sid and not x.get("step")), None)
            if live is not None and not date_settled(live):
                it["of_score"] = live.get("ai_score") or 0
            return True
        if verdict == "same_report" and not hard:
            it["full"] = True  # a story it was not shown: asked again, in full
            return jstat("unknown story")
        if verdict not in ("off_beat", "noise", "same_report"):
            return jstat("bad verdict")
        b = outlet_terms(cfg)[0].search(head)
        brand = b and b.group(0).lower() not in AMBIGUOUS_BRANDS
        if not hard and not it.get("full") and not SPORT_EXTRA.search(head) and (
                (NEVER_DROP_RE.search(head) and (brand or CORE_RE.search(head))) or (verdict == "off_beat" and (brand or CORE_RE.search(head)))):
            # hack, police or freeze words next to a casino, or "nothing about gambling" said of an item that
            # names a casino, a sportsbook or a watched brand: never waved through, asked again in full
            it["full"] = True
            return jstat("asked in full")
        it.update(ai_score=20 if verdict != "off_beat" else 10, ai_keep="report" if verdict != "off_beat" else "drop", rubric=RUBRIC,
                  facts={"novelty": "new", "story": ""})
        if hard:
            it["minor"] = False
            if it["urgent"] and it.get("key", "").startswith("out:") and "PARKED" not in it["text"] and "SUSPECT" not in it["text"]:
                it["urgent"] = False
        else:
            it["urgent"], it["minor"] = False, verdict == "off_beat"
        return True
    if d.get("tier") not in (95, 85, 70, 55, 40, 20) or d.get("act") not in J_ACTS:
        return jstat("bad answer")
    line = cut(re.sub(r"<[^>]*>", "", str(d.get("line") or "")).strip(), 160)
    if not hard and looks_english(it["text"]) and line and not verdict_fits(it["text"], f"{line} {d.get('who') or ''} {d.get('obj') or ''}"):
        return jstat("line of another item")
    v = {k: d.get(k) for k in ("relevance", "gambling_link", "who", "who_kind", "act", "obj", "when", "amount", "kind", "unsure", "tier", "nudge")}
    sid = str(d.get("story") or "").strip()
    link = d.get("link") if d.get("link") in ("new_event", "new_step", "same_report") else "new_event"
    rec = recs.get(sid) if sid in shown else None
    if link == "same_report" and rec is None:
        link = "new_event"  # a story it was not shown: the second chance below may still find it
    if rec is not None and not hard and not plausible(finder, it, sid, line, step=link != "same_report"):
        rec, link = None, "new_event"
        jstat("unlikely step")
    if hard:
        link, rec = "new_event", None
    elif link == "new_step":
        if rec is None:
            link = "new_event"
        elif not step_ok(rec, d):
            link = "same_report"
    if link == "new_event" and not hard:
        # second chance with what the AI wrote: the same event under another headline
        for c_sid, sim, names, nums in finder.candidates(f"{line} {d.get('who') or ''} {d.get('obj') or ''}", k=3, floor=0.3):
            r2 = recs.get(c_sid)
            if r2 is None or r2.get("fg"):
                continue
            if same_key(r2, d, t) or (sim >= 0.55 and names and act_family(d.get("act")) == act_family(r2.get("act"))
                                       and t - parse_iso(r2["first"]) <= dt.timedelta(days=10)):
                link, rec = "same_report", r2
                break
    v["link"] = link
    if link == "new_step":
        v["new_fact"] = cut(str(d.get("new_fact") or ""), 140)
    score, rel = judge_score(cfg, v, it, t)
    if rel < 2 and link == "new_step":
        # news with no gambling in it has no "developing" line: more of it is the same report
        link = v["link"] = "same_report"
        score, rel = judge_score(cfg, v, it, t)
    v["rel"] = rel
    if line and not NON_LATIN.search(line):
        it["line"] = line
    why = cut(re.sub(r"<[^>]*>|&lt;[^&]*&gt;", "", str(d.get("why") or "")).strip(), 100)
    if why and not re.search(r"\btier\b|anchor|\bscor", why, re.I):
        it["why"] = why
    topic_ = ACT_TOPIC.get(v["act"], "business" if v["act"] in BUSINESS_ACTS else "other")
    if it["check"] in ("chain", "wallet", "message", "freeze", "token") and topic_ == "other":
        topic_ = "onchain"
    it["topic"] = topic_
    kind_of = v.get("who_kind")
    subject = ("prediction_market" if kind_of == "prediction_market" else "big_brand" if is_tier1(v.get("who")) else
               "known_online" if kind_of in ("crypto_casino", "online_casino_or_sportsbook", "sweepstakes_or_social_casino") else
               "crypto_other" if kind_of in ("crypto_exchange", "defi_or_token_project") else
               "not_gambling" if rel == 0 else "crypto_other" if rel == 1 else "sports_or_landbased" if rel == 2 else "online_general")
    it["facts"] = {"event": ACT_EVENT.get(v["act"], "business" if v["act"] in BUSINESS_ACTS else "other"), "subject": subject,
                   "scale": "major" if v["tier"] >= 85 else "normal", "story": (rec or {}).get("id") or "",
                   "novelty": {"new_event": "new", "new_step": "follow_up", "same_report": "repeat"}[link]}
    if v.get("kind") == "official_source":
        it["facts"]["origin"] = "official_document"
    it["v"], it["link"], it["ai_score"], it["rubric"] = v, link, score, RUBRIC
    if rec is not None:
        it["sid"] = rec["id"]
        if rec.get("fg") and link == "same_report":
            it["fg_dup"] = rec["line"]
    if link == "new_step":
        it["step"] = v["new_fact"]
    keep = "urgent" if score >= 85 and rel == 3 else "update" if score >= 40 else "report" if score >= 20 else "drop"
    if link == "same_report":
        keep = "report"
    if keep != "urgent" and COMPLAINT_RE.search(head) and not BIG_COMPLAINT_RE.search(head):
        it["ai_score"], keep = min(it["ai_score"], 35), "report" if keep == "update" else keep
    it["ai_keep"] = keep
    if hard:
        k = it.get("key", "")
        hard_urgent = k.startswith(("drain:", "fan:", "w:", "flow:", "lic:", "adm:", "cluster:", "fzl:", "tok:", "site:")) \
            or "PARKED" in it["text"] or "SUSPECT" in it["text"]
        if it["urgent"] and keep != "urgent" and k.startswith("out:") and not hard_urgent:
            it["urgent"] = False
        elif keep == "urgent" and not it.get("minor") and not k.startswith("out:"):
            it["urgent"] = True
        it["minor"] = False
    elif keep == "urgent":
        it["urgent"], it["minor"] = True, False
    elif keep in ("update", "report"):
        it["urgent"], it["minor"], it["foreign"] = False, False, False
    else:
        it["urgent"], it["minor"] = False, True
    return True


def split_message(text, size=3900):
    """Telegram takes 4096 characters per message. Split between stories (never inside one, so
    HTML tags never break) and never drop anything: long lists simply become several messages."""
    paras = []
    for para in text.split("\n\n"):
        if len(para) <= size:
            paras.append(para)
            continue
        cur = ""
        for line in para.split("\n"):
            if len(cur) + len(line) + 1 > size and cur:
                paras.append(cur)
                cur = ""
            cur = (cur + "\n" + line) if cur else line[:size]
        if cur:
            paras.append(cur)
    chunks, cur = [], ""
    for para in paras:
        if len(cur) + len(para) + 2 > size and cur:
            chunks.append(cur)
            cur = ""
        cur = (cur + "\n\n" + para) if cur else para
    if cur:
        chunks.append(cur)
    return chunks


def send_telegram(http, text, cfg=None, topic=None, silent=False, markup=None, sink=None):
    tok, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        print("TELEGRAM not configured" + ("" if QUIET else "; message below\n" + text + "\n"))
        return
    thread = ((cfg or {}).get("telegram", {}).get("topics") or {}).get(topic) if topic else None
    all_ok = True
    chunks = split_message(text)
    for i, c in enumerate(chunks):
        data = {"chat_id": chat, "text": c, "parse_mode": "HTML",
                "disable_web_page_preview": "true", "disable_notification": "true" if silent else "false"}
        if markup and i == len(chunks) - 1:
            data["reply_markup"] = json.dumps(markup)  # the buttons sit under the last part
        if thread:
            data["message_thread_id"] = str(thread)
        url = f"https://api.telegram.org/bot{tok}/sendMessage"
        ok = False
        for attempt in range(3):
            try:
                r = http.post(url, data=data)
                code = getattr(r, "status_code", 200)
                if code == 200:
                    ok = True
                    if sink is not None:
                        try:
                            sink.append(r.json()["result"]["message_id"])
                        except Exception:
                            pass
                    break
                ERRORS[f"telegram/{code}"] = ERRORS.get(f"telegram/{code}", 0) + 1
                if code == 429:
                    try:
                        wait = float(r.json().get("parameters", {}).get("retry_after", 3))
                    except Exception:
                        wait = 3
                    time.sleep(min(wait, 8))
                elif code == 400 and "parse_mode" in data:
                    # Telegram could not read the formatting: the same text goes out plain, so nothing is lost
                    data = dict(data, text=html.unescape(re.sub(r"<[^>]+>", "", c)))
                    data.pop("parse_mode")
                elif code >= 500:
                    time.sleep(2)
                else:
                    break
            except Exception as e:
                ERRORS[f"telegram/{type(e).__name__}"] = ERRORS.get(f"telegram/{type(e).__name__}", 0) + 1
                time.sleep(2)
        all_ok = all_ok and ok
        time.sleep(0.4)
    return all_ok


# ---------------------------------------------------------------- one brand, several signals
# What the radar measured itself (a watched wallet drained, a priority site down, a freeze) and what the news says
# are put side by side per brand: the judge sees the measurement next to a report on the same brand, and each alert
# names the other. They are never sent as two unrelated pings.
OWN = {"facts": {}, "news": {}}  # filled once per cycle


def brand_norm(x):
    x = re.sub(r"\.(com|us|io|gg|bet|casino|net|co)$", "", str(x or "").strip().lower())
    return re.sub(r"[^a-z0-9]", "", x)


def brand_of(cfg, s):
    """The watched brand a story is about, in one spelling, or None."""
    k = s.get("key", "")
    if k.startswith(("site:", "back:")):
        return brand_norm(k.split(":")[1]) or None
    hard = s["check"] in HARD_CHECKS
    who = brand_norm((s.get("v") or {}).get("who"))
    if who and len(who) >= 4 and who in OWN.get("watched", ()):
        return who
    text = plain(s["text"])[:300] if hard else disp(s, 300)[0] + " " + news_parts(s["text"])[0]
    m = outlet_terms(cfg)[0].search(text)
    if not m:
        return None
    if m.group(0).lower() in AMBIGUOUS_BRANDS and not hard and not CORE_RE.search(text):
        return None  # "stake", "shuffle", "duel" are also plain words
    b = brand_norm(m.group(0))
    return b if b and b not in ("cryptocasino", "onlinecasino", "casino", "sportsbook", "bitcoincasino") else None


def own_board(cfg, state, t, hours=48):
    """Fills OWN: per brand, the radar's own measurements and its strongest news of the last two days."""
    OWN["watched"] = {brand_norm(b) for b in cfg.get("wallet_brands", []) + (cfg.get("forum", {}) or {}).get("brands", []) + TIER1}
    prio = {norm_domain(d if isinstance(d, str) else d.get("domain", "")) for d in cfg.get("sites", []) or []}
    facts, news = {}, {}
    for s in state.get("stories", []):
        if t - parse_iso(s["last"]) > dt.timedelta(hours=hours):
            continue
        k, txt = s.get("key", ""), s.get("text", "")
        if s["check"] in HARD_CHECKS:
            odd = "PARKED" in txt or "SUSPECT WALLET MOVED" in txt or any(m in txt for m in mixers(cfg))
            if not (k.startswith(("w:", "drain:", "fz:")) or (k.startswith("out:") and odd) or (k.startswith("site:") and k.split(":")[1] in prio)):
                continue
            b = brand_of(cfg, s)
            if b:
                facts.setdefault(b, []).append((s["last"], cut(re.sub(r"\s+", " ", URL_RE.sub("", plain(txt))).strip(), 150)))
        elif s["check"] in NEWS_CHECKS and (s.get("ai_score") or 0) >= 55 and s.get("line") and visible(s):
            b = brand_of(cfg, s)
            if b:
                news.setdefault(b, []).append((s.get("ai_score") or 0, s["line"], s["key"]))
    OWN["facts"] = {b: [x[1] for x in sorted(set(v))[-3:]] for b, v in facts.items()}
    OWN["news"] = {b: sorted(v, reverse=True)[:2] for b, v in news.items()}
    return len(OWN["facts"])


def own_note(cfg, s):
    """The line that ties a story to the other kind of signal on the same brand, or ''."""
    b = brand_of(cfg, s) if (OWN["facts"] or OWN["news"]) else None
    if not b:
        return ""
    if s["check"] in HARD_CHECKS:
        rel = [x for x in OWN["news"].get(b, []) if x[2] != s.get("key")]
        return "In the news on the same brand: " + cut(rel[0][1], 140) if rel else ""
    facts = OWN["facts"].get(b)
    return "The radar's own check on this brand: " + "; ".join(facts[-2:]) if facts else ""


# ---------------------------------------------------------------- the reader's verdicts
# Under every alert sit a few buttons. A tap is read on the next cycle and does three things: it corrects that
# story at once, it becomes an example the judge reads before every later verdict, and it is counted in the
# weekly scorecard. A reply in words to an alert is kept the same way. Nothing of this is ever logged.
FB = {"ok": ("👍 Good", "a good call"),
      "rep": ("🔁 Repeat", "a repeat of a story he already had"),
      "off": ("🚫 Not gambling", "not on his beat"),
      "old": ("⏳ Old news", "old news presented as new"),
      "high": ("📉 Too high", "real, but scored too high"),
      "cov": ("✅ We covered it", "already covered by his own outlet"),
      "bad": ("👎", "not worth sending"),
      "note": ("✍️", "")}
FB_WORDS = [("cov", r"\bwe (have |had |already )*(covered|published|wrote|written|reported)|\bfg (has |had |already )*covered|\bour (own )?(story|article|piece)"),
            ("rep", r"\brepeat|\bagain\b|already (told|sent|had|seen|got)|duplicate|same story|same thing"),
            ("off", r"not (about |really )?(gambling|igaming|i-gaming|casino|our beat|relevant|news)|off.?beat|irrelevant|nothing to do with"),
            ("old", r"\bold\b|(days|weeks?|months?|years?) ago|last (week|month|year)|outdated|stale|leaked in"),
            ("high", r"too high|over.?scored|should be (a |an |around |about |like )?\d\d|not (a )?(lead|breaking)"),
            ("ok", r"^\W*(good|great|nice|perfect|yes|exactly)\b")]


def fb_open(state, s, t, channel, pos=0):
    """A sent story gets a short code: the buttons under it carry the code back."""
    tok = hashlib.sha1(f"{s.get('key')}|{iso(t)}|{channel}".encode()).hexdigest()[:10]
    op = state.setdefault("fb_open", {})
    op[tok] = {"sid": s.get("sid") or (s.get("_orig") or {}).get("sid") or "", "key": s.get("key", ""), "line": disp(s, 140)[0],
               "score": int(s.get("ai_score") or 0), "check": s["check"], "t": iso(t), "ch": channel, "pos": pos}
    for k in sorted(op, key=lambda k: op[k]["t"])[:max(0, len(op) - 700)]:
        del op[k]
    return tok


def fb_keys(tok):
    row = lambda codes: [{"text": FB[c][0], "callback_data": f"fb|{tok}|{c}"} for c in codes]
    return {"inline_keyboard": [row(("ok", "rep", "off")), row(("old", "high", "cov"))]}


def fb_digest_keys(toks):
    btn = [{"text": f"👎 {i}", "callback_data": f"fq|{tok}"} for i, tok in enumerate(toks, 1)]
    return {"inline_keyboard": [btn[i:i + 4] for i in range(0, len(btn), 4)]} if btn else None


def tg(http, method, **data):
    tok = os.environ.get("TELEGRAM_TOKEN")
    if not tok:
        return None
    try:
        r = http.post(f"https://api.telegram.org/bot{tok}/{method}", data=data, timeout=15)
        code = getattr(r, "status_code", 200)
        if code != 200 and method in ("getUpdates", "editMessageReplyMarkup"):
            ERRORS[f"telegram_{method}/{code}"] = ERRORS.get(f"telegram_{method}/{code}", 0) + 1  # a tap that could not be read must show in the log
        return r.json() if code == 200 else None
    except Exception as e:
        ERRORS[f"telegram/{type(e).__name__}"] = ERRORS.get(f"telegram/{type(e).__name__}", 0) + 1
        return None


def led_merge(state, keep, drop):
    """Two records of one event become one. Nothing either of them knows is lost, and a story told under
    one of them counts as told for both."""
    if keep is None or drop is None or keep is drop:
        return keep
    if drop.get("fg") and not keep.get("fg"):
        keep, drop = drop, keep  # the record of our own article is the one that stays
    if keep.get("fg"):
        if not drop.get("fg"):
            keep["seen"] = min(x for x in (keep.get("seen"), drop.get("seen"), drop["first"]) if x)  # when the radar first had it
    else:
        keep["first"] = min(keep["first"], drop["first"])
    keep["last"] = max(keep["last"], drop["last"])
    keep["n"] = keep.get("n", 1) + drop.get("n", 1)
    keep["score"] = max(keep.get("score", 0), drop.get("score", 0))
    keep["told"] = sorted(keep.get("told", []) + drop.get("told", []), key=lambda x: x[0])
    steps = sorted((keep.get("steps") or []) + (drop.get("steps") or []), key=lambda x: x[0])
    keep["steps"] = [x for i, x in enumerate(steps) if not any(word_sim(x[2], y[2]) >= 0.8 for y in steps[:i])][-8:]
    for k in ("who", "act", "obj", "when", "fb"):
        if not keep.get(k) and drop.get(k):
            keep[k] = drop[k]
    if drop.get("official"):
        keep["official"] = True
    caps = [x for x in (keep.get("cap"), drop.get("cap")) if x is not None]
    if caps:
        keep["cap"] = min(caps)
    if keep.get("quiet") or drop.get("quiet"):
        keep["quiet"] = max(keep.get("quiet") or "", drop.get("quiet") or "")
    if drop.get("line") and word_sim(drop["line"], keep["line"]) < 0.8:
        keep["aka"] = (keep.get("aka") or [])[-2:] + [cut(drop["line"], 120)]  # the other wording still finds it
    state["ledger"] = [r for r in state.get("ledger", []) if r is not drop]
    for s in state.get("stories", []):
        if s.get("sid") == drop["id"]:
            s["sid"] = keep["id"]
            if (s.get("facts") or {}).get("story") == drop["id"]:
                s["facts"]["story"] = keep["id"]
    for e in list((state.get("fb_open") or {}).values()) + list(state.get("feedback") or []):
        if e.get("sid") == drop["id"]:
            e["sid"] = keep["id"]
    return keep


def fb_twin(state, rec):
    """The story the reader already had, when he calls this one a repeat: the likeliest told record."""
    f = led_finder(state)
    for sid, sim, names, nums in f.candidates(rec["line"] + " . " + rec.get("head", ""), k=6, floor=0.3, skip=(rec["id"],)):
        r = led_get(state, sid)
        if r is not None and r.get("told") and r["first"] <= rec["last"]:
            return r
    return None


def fb_apply(state, tok, code, t, note=""):
    """One verdict of the reader: kept for the judge and the scorecard, and applied to the story now."""
    e = (state.get("fb_open") or {}).get(tok) if tok else None
    e = e or {}
    fb = state.setdefault("feedback", [])
    row = {"t": iso(t), "tok": tok or "", "code": code, "note": cut(note, 220) if note else "", "sid": e.get("sid", ""), "line": e.get("line", ""),
           "score": e.get("score", 0), "check": e.get("check", ""), "ch": e.get("ch", "")}
    if tok and code != "note":
        fb[:] = [x for x in fb if not (x.get("tok") == tok and x.get("code") != "note")]  # a second tap replaces the first
    fb.append(row)
    del fb[:-500]
    rec = led_get(state, row["sid"])
    if rec is None or code == "note":
        return row
    if rec.get("known") == "reader" and code != "cov":  # an earlier "we covered it" is taken back
        rec.pop("fg", None)
        rec.pop("known", None)
        rec["told"] = [x for x in rec["told"] if x[1] != "fg"]
    rec.pop("cap", None)
    rec.pop("quiet", None)
    rec["fb"] = code
    if code in ("off", "old", "bad"):
        rec["cap"] = 20
    elif code == "high":
        rec["cap"] = 55
    elif code == "rep":
        rec["quiet"] = iso(t + dt.timedelta(hours=48))  # nothing more on it is pushed for two days
        rec = led_merge(state, fb_twin(state, rec), rec) or rec
        row["sid"] = rec["id"]
    elif code == "cov" and not rec.get("fg"):
        rec["fg"], rec["known"] = True, "reader"
        rec["told"].append([iso(t), "fg", 0])
    if rec.get("cap") is not None:
        for s in state.get("stories", []):
            if s.get("sid") == rec["id"] and (s.get("ai_score") or 0) > rec["cap"]:
                s["ai_score"] = rec["cap"]
    return row


def fb_read(cfg, state, http, t):
    """Reads what the reader tapped or wrote since the last cycle. Returns the messages to send back."""
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not chat or not os.environ.get("TELEGRAM_TOKEN"):
        return []
    js = tg(http, "getUpdates", offset=str(state.get("tg_offset", 0)), timeout="0", limit="100",
            allowed_updates=json.dumps(["callback_query", "message"]))
    op, back, n = state.get("fb_open") or {}, [], 0
    for u in (js or {}).get("result") or []:
        state["tg_offset"] = max(state.get("tg_offset", 0), int(u.get("update_id", 0)) + 1)
        cq, msg = u.get("callback_query"), u.get("message")
        if cq:
            m = cq.get("message") or {}
            if str((m.get("chat") or {}).get("id")) != str(chat):
                continue
            parts = str(cq.get("data") or "").split("|")
            tok = parts[1] if len(parts) >= 2 else ""
            e = op.get(tok)
            if e is None:
                tg(http, "answerCallbackQuery", callback_query_id=cq.get("id"), text="Too old to rate")
                continue
            if parts[0] == "fq":
                fb_apply(state, tok, "bad", t)
                back.append(("What was wrong with it?\n<b>" + esc(e["line"]) + "</b>", "notice", True, {"markup": fb_keys(tok), "toks": [tok]}))
                tg(http, "answerCallbackQuery", callback_query_id=cq.get("id"), text="Noted")
            elif parts[0] == "fr":
                tg(http, "editMessageReplyMarkup", chat_id=chat, message_id=str(m.get("message_id")), reply_markup=json.dumps(fb_keys(tok)))
                tg(http, "answerCallbackQuery", callback_query_id=cq.get("id"))
            elif parts[0] == "fb" and len(parts) == 3 and parts[2] in FB:
                fb_apply(state, tok, parts[2], t)
                tg(http, "answerCallbackQuery", callback_query_id=cq.get("id"), text="Noted: " + FB[parts[2]][0])
                tg(http, "editMessageReplyMarkup", chat_id=chat, message_id=str(m.get("message_id")), reply_markup=json.dumps(
                    {"inline_keyboard": [[{"text": "✓ " + FB[parts[2]][0] + " · change", "callback_data": f"fr|{tok}"}]]}))
            n += 1
        elif msg and str((msg.get("chat") or {}).get("id")) == str(chat):
            text = (msg.get("text") or "").strip()
            if re.match(r"/score\b", text, re.I):
                state["score_ask"] = True
                continue
            rep = (msg.get("reply_to_message") or {}).get("message_id")
            if not text or text.startswith("/"):
                continue
            toks = sorted((k for k, e in op.items() if rep and rep in (e.get("mids") or [])), key=lambda k: op[k].get("pos", 0))
            tok = toks[0] if len(toks) == 1 else None
            m = re.match(r"\s*#?(\d{1,2})\b[\s:.,)-]*(.*)", text, re.S)
            if len(toks) > 1 and m and 1 <= int(m.group(1)) <= len(toks):
                tok, text = toks[int(m.group(1)) - 1], m.group(2).strip() or text
            if not rep and not re.match(r"radar\b", text, re.I):
                continue  # only a reply to an alert, or a line that starts with "radar", is meant for the radar
            code = next((c for c, rx in FB_WORDS if re.search(rx, text, re.I)), "note") if tok else "note"
            if code != "note":
                fb_apply(state, tok, code, t)
            fb_apply(state, tok, "note", t, note=re.sub(r"^radar\b[\s:,]*", "", text, flags=re.I))
            n += 1
    if n:
        print(f"feedback: {n} read")
    return back


def fb_notes(state, t, n=30, days=30):
    """The reader's verdicts as the judge reads them."""
    out, seen = [], set()
    for x in reversed(state.get("feedback") or []):
        if t - parse_iso(x["t"]) > dt.timedelta(days=days) or x["code"] == "bad":
            continue
        what = FB[x["code"]][1] if x["code"] != "note" else 'in his words: "' + x.get("note", "") + '"'
        k = (x.get("sid") or x.get("line") or x.get("note"), x["code"])
        if k in seen or (x["code"] == "note" and not x.get("note")):
            continue
        seen.add(k)
        day = f"{parse_iso(x['t']).day:02d} {parse_iso(x['t']):%b}"
        out.append(f"- {day} | sent at {x.get('score', 0)} | {x['line']} | reader: {what}" if x.get("line") else f"- {day} | general note from the reader: {x.get('note', '')}")
        if len(out) >= n:
            break
    if not out:
        return ""
    return ("\n\nTHE READER'S OWN VERDICTS on alerts this radar sent him, newest first. They outrank your own judgment. An item like one he "
            "called not on his beat is relevance 0 or 1. An item like one he called too high gets a lower tier than you would give. Another "
            "report of a story he called a repeat, old news or already covered is same_report, unless it brings a fact that is plainly new. "
            "A story he called a good call shows what he wants more of.\n" + "\n".join(out))


def fb_scorecard(cfg, state, t, days=7):
    """How good the radar was this week, by the reader's own taps and against what his outlet published."""
    since = t - dt.timedelta(days=days)
    by = {}
    for x in state.get("told_log") or []:
        if parse_iso(x[0]) >= since:
            by[x[2]] = by.get(x[2], 0) + 1
    last = {}
    for x in state.get("feedback") or []:
        if x["code"] != "note" and x.get("tok") and parse_iso(x["t"]) >= since:
            last[x["tok"]] = x
    rated = list(last.values())
    lines = [f"📊 <b>Radar scorecard, last {days} days</b>",
             f"Sent: {by.get('instant', 0)} breaking, {by.get('lead', 0)} leads, {by.get('digest', 0)} digest lines"]
    if rated:
        good = sum(1 for x in rated if x["code"] == "ok")
        rest = {}
        for x in rated:
            if x["code"] != "ok":
                rest[x["code"]] = rest.get(x["code"], 0) + 1
        lines.append(f"You rated {len(rated)}: <b>{good} good ({round(100 * good / len(rated))}%)</b>"
                     + "".join(f", {v} {FB[k][0].split(' ', 1)[-1].lower() if ' ' in FB[k][0] else 'bad'}" for k, v in sorted(rest.items(), key=lambda kv: -kv[1])))
        push = [x for x in rated if x.get("ch") in ("instant", "lead")]
        if push:
            lines.append(f"Pushes rated: {len(push)}, good {sum(1 for x in push if x['code'] == 'ok')}")
    else:
        lines.append("No ratings yet. Tap a button under an alert and this fills in.")
    ours = [r for r in state.get("ledger") or [] if r.get("fg") and r.get("kind") == "news" and parse_iso(r["first"]) >= since]
    if ours:
        had = [r for r in ours if r.get("seen") or r.get("n", 1) > 1]
        lines.append(f"FairGambling published {len(ours)} news stories. The radar had an item on {len(had)} of them.")
        miss = [r for r in ours if r not in had]
        if miss:
            lines.append("No radar item matched: " + "; ".join(esc(cut(r["line"], 70)) for r in miss[:6]) + (f" and {len(miss) - 6} more" if len(miss) > 6 else ""))
    cost = sum(v for k, v in (state.get("ai_days") or {}).items() if k >= f"{since:%Y-%m-%d}")
    if cost:
        lines.append(f"AI cost in these days: ${cost:.2f}")
    return "\n".join(lines)


MERGE_SYSTEM = """Each line is a pair of stored news stories, A and B, with the day each was first seen. Say whether A and B are the same story: the same thing that happened, to the same parties. A later step in one case (the raid, then the charge; the hack, then the refund) belongs to the same story: answer true. Two like events in different places or on different days, two different cases about one company, or a story and a wider round-up that only mentions it, are not: answer false. When unsure answer false."""
MERGE_TOOL = {"name": "same", "description": "For every pair, whether A and B are the same story.", "strict": True, "input_schema": {
    "type": "object", "additionalProperties": False, "required": ["items"], "properties": {"items": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["pair", "same_story"],
        "properties": {"pair": {"type": "string"}, "same_story": {"type": "boolean"}}}}}}}


def led_consolidate(cfg, http, state, t, per_run=30):
    """One event must not live under two ids: each would be told once. Records that look alike are shown to
    the AI in pairs, each pair once; the pairs it calls the same story are merged."""
    acfg = cfg.get("ai", {}) or {}
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key or state.get("ai_error") == NO_CREDIT or state.get("ai_budget") or time.time() > DEADLINE[0] - 40:
        return 0
    asked = state.setdefault("merge_asked", {})
    for k in [k for k, v in asked.items() if v < iso(t - dt.timedelta(days=10))]:
        del asked[k]
    led = state.get("ledger", [])
    recs = {r["id"]: r for r in led}
    finder = led_finder(state)
    fresh = sorted((r for r in led if not r.get("fg") and r.get("score", 0) >= 40 and t - parse_iso(r["last"]) <= dt.timedelta(hours=72)),
                   key=lambda r: (not r.get("told"), -r.get("score", 0)))
    pairs = []
    for r in fresh:
        if len(pairs) >= per_run:
            break
        for sid, sim, names, nums in finder.candidates(r["line"] + " . " + r.get("head", ""), k=5, floor=0.28, skip=(r["id"],)):
            o = recs.get(sid)
            pk = "|".join(sorted((r["id"], sid)))
            if o is None or pk in asked or any(p[0] == pk for p in pairs):
                continue
            nm = [x for x in names if hstem(x) not in PLACES]
            if not (sim >= 0.45 or (len(nm) >= 2 and sim >= 0.28) or (nums and nm and sim >= 0.28)):
                continue
            if abs(parse_iso(r["first"]) - parse_iso(o.get("seen") or o["first"])) > dt.timedelta(days=21):
                continue
            pairs.append((pk, r, o))
    if not pairs:
        return 0
    day = lambda x: f"{parse_iso(x).day:02d} {parse_iso(x):%b}"
    side = lambda r: f"{day(r['first'])} · {r['line']}" + "".join(f" / then: {x[2]}" for x in (r.get("steps") or [])[-2:])
    user = "\n".join(f"p{i} | A: {side(a)} | B: {side(b)}" for i, (pk, a, b) in enumerate(pairs, 1))
    try:
        ans = ai_call_tool(http, key, acfg, MERGE_SYSTEM, user, MERGE_TOOL, max_tokens=2000)
    except Exception as e:
        log(f"merge/{type(e).__name__}")
        return 0
    n = 0
    for d in ans.get("items") or []:
        m = re.match(r"p(\d+)$", str(d.get("pair") or "").strip()) if isinstance(d, dict) else None
        if not m or not 1 <= int(m.group(1)) <= len(pairs):
            continue
        pk, a, b = pairs[int(m.group(1)) - 1]
        asked[pk] = iso(t)
        a, b = led_get(state, a["id"]), led_get(state, b["id"])
        if d.get("same_story") is True and a is not None and b is not None and a is not b:
            old, new = (a, b) if (a.get("seen") or a["first"]) <= (b.get("seen") or b["first"]) else (b, a)
            led_merge(state, old, new)
            n += 1
    if n:
        print(f"ledger: {n} pairs of one story merged")
    return n


# ---------------------------------------------------------------- digest (every 4 hours)
ROUTINE_KEYS = ("out:", "fz:", "prop:", "back:", "feed:", "cluster:")  # counted in the footer, never listed
FG_STOP = STOP | set("crypto casino casinos online gambling betting after over into says report reports amid".split())


def mixers(cfg):
    return [m for m in (cfg.get("chains", {}).get("mixers") or {}).values() if m]


def known_site(cfg, text):
    """A priority casino domain or a watched brand is named: small unknown sites never rank."""
    tl = text.lower()
    for d in cfg.get("sites", []) or []:
        d = norm_domain(d if isinstance(d, str) else d.get("domain", ""))
        if d and d in tl:
            return True
    for b in cfg.get("wallet_brands", []) or []:
        if len(b) >= 5 and b.lower() not in AMBIGUOUS_BRANDS and re.search(r"(?<![a-z0-9])" + re.escape(b.lower()) + r"(?![a-z0-9])", tl):
            return True
    return False


# ---------------------------------------------------------------- article dates
# An old article can come back looking new: Google News and GDELT date a page by when they found it,
# and some outlets re-publish or machine-translate their archive (the page then says "updated today").
# Before a news story can rank high, the radar opens the article, reads the date it was first
# published, and lets the AI read the opening lines to see when the event really happened.
PUB_META_RE = [
    re.compile(r'<meta[^>]+(?:property|name|itemprop)=["\'](?:article:published_time|og:published_time|'
               r'datePublished|pubdate|publishdate|publish-date|parsely-pub-date|sailthru\.date|dc\.date|'
               r'dc\.date\.issued|dcterms\.created|article\.published|cXenseParse:recs:publishtime)["\'][^>]*'
               r'content=["\']([^"\']+)', re.I),
    re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name|itemprop)=["\']'
               r'(?:article:published_time|og:published_time|datePublished|pubdate|dc\.date\.issued)["\']', re.I),
]
PUB_LD_RE = re.compile(r'"datePublished"\s*:\s*"([^"]+)"')
PUB_TIME_RE = re.compile(r'<time[^>]+datetime=["\']([^"\']+)', re.I)
URL_DATE_RE = re.compile(r"/(20\d\d)[/-](0?[1-9]|1[0-2])(?:[/-](0?[1-9]|[12]\d|3[01]))?(?=[/-])")


def parse_any_date(v):
    v = (v or "").strip()
    if not v:
        return None
    try:
        d = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        try:
            d = parsedate_to_datetime(v)
        except Exception:
            m = re.match(r"(\d{4})-(\d{2})-(\d{2})", v)
            if not m:
                return None
            try:
                d = dt.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d


def url_date(url):
    """A date written into the address (/2022/12/20/ or /2024/146949/): the end of that day or month."""
    m = URL_DATE_RE.search(urllib.parse.urlparse(url or "").path + "/")
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), m.group(3)
    try:
        if d:
            return dt.datetime(y, mo, int(d), 23, 59, tzinfo=dt.timezone.utc)
        nxt = dt.datetime(y + (mo == 12), mo % 12 + 1, 1, tzinfo=dt.timezone.utc)
        return nxt - dt.timedelta(minutes=1)
    except ValueError:
        return None


def page_date(page, url=""):
    """The date an article was first published, or None. Reads the page's own "published" fields (never
    "modified" or "updated"); a date in the address wins when it is clearly older (a re-dated page)."""
    pub = None
    for rx in PUB_META_RE + [PUB_LD_RE, PUB_TIME_RE]:
        for v in rx.findall(page[:400000]):
            d = parse_any_date(v)
            if d and d.year >= 2000:
                pub = d
                break
        if pub:
            break
    u = url_date(url)
    if u and (pub is None or pub - u > dt.timedelta(days=30)):
        pub = u
    return pub


def page_text(page, limit=1400):
    """The opening of an article as plain text (for the AI date check)."""
    body = re.sub(r"(?is)<(script|style|noscript|svg|nav|header|footer|form|aside|figure)\b.*?</\1>", " ", page[:600000])
    m = re.search(r"(?is)<article\b.*?</article>", body)
    if m and len(m.group(0)) > 400:
        body = m.group(0)
    else:
        h = re.search(r"(?is)<h1\b", body)
        body = body[h.start():] if h else body
    txt = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", body))).strip()
    return txt[:limit]


def gnews_decode(url):
    """Older Google News links carry the publisher's address inside them; newer ones do not."""
    m = re.search(r"news\.google\.com/(?:rss/)?articles/([^?/#]+)", url or "")
    if not m:
        return None
    try:
        import base64
        raw = base64.urlsafe_b64decode(m.group(1) + "=" * (-len(m.group(1)) % 4))
    except Exception:
        return None
    mm = re.search(rb"https?://[\x21-\x7e]+", raw)
    return mm.group(0).decode("ascii", "ignore") if mm else None


def _title_words(tl):
    return {w for w in re.findall(r"[^\W\d_]{3,}|\d{2,}", (tl or "").lower())}


def find_article(http, title):
    """A headline that only came with a Google News link: the same headline on Bing News gives the
    publisher's own address. (Asking Google to resolve its link is blocked from cloud servers.)"""
    want = _title_words(title)
    if len(want) < 3:
        return None
    try:
        items = bing_news(http, title[:140])
    except Exception:
        return None
    best, score = None, 0.0
    for it in items:
        got = _title_words(re.sub(r"\s[-|–]\s[^-|–]{2,60}$", "", it["title"]))
        if not got:
            continue
        j = len(want & got) / len(want | got)
        if j > score:
            best, score = it["link"], j
    return best if score >= 0.6 else None


VERIFY_TOOL = {"name": "dates", "description": "When each item's event happened.",
               "input_schema": {"type": "object", "required": ["items"], "properties": {"items": {"type": "array", "items": {
                   "type": "object", "required": ["id", "ref", "recency"], "properties": {
                       "id": {"type": "integer"},
                       "ref": {"type": "string", "description": "the code in <> at the start of the item, copied exactly"},
                       "recency": {"type": "string", "enum": ["fresh", "old", "unclear"]},
                       "event_date": {"type": "string"}}}}}}}
VERIFY_SYSTEM = """You check whether news items are really new. Today is {today}.
Some sites re-publish, re-date or machine-translate old articles, so a page can say it was published or updated today while the event is years old. For each item you get the headline, the publication date found on the page (it may be missing or wrong) and the opening of the article.
Decide when the EVENT happened or was first reported:
- fresh: within the last {days} days. Also fresh when the text gives no sign of being older and the page date is recent.
- old: the text shows the event is older than {days} days (an earlier year, a past tournament or season, a dated dateline, "last year"), or the page date is older than {days} days and the text does not describe a new step.
- unclear: there is no article text, or nothing to judge from.
event_date: the date of the event as YYYY-MM-DD, YYYY-MM or YYYY when the text gives it, otherwise an empty string.
Call the dates tool once with one entry for every numbered item."""


def ai_verify_dates(cfg, http, rows, t, state=None):
    """rows: [(headline, page date or None, article opening)] -> {index: (recency, event_date)}"""
    key = os.environ.get("ANTHROPIC_API_KEY")
    acfg = cfg.get("ai", {}) or {}
    if not key or not rows or acfg.get("enabled", True) is False or time.time() > DEADLINE[0]:
        return {}
    if ai_month_spend(state) >= float(acfg.get("monthly_budget_usd", 15)) * 1.3:
        return {}
    days = (cfg.get("news", {}) or {}).get("date_max_age_days", 4)
    refs = ["d" + hashlib.sha1(f"{i}|{h}".encode()).hexdigest()[:5] for i, (h, d, x) in enumerate(rows, 1)]
    user = "\n\n".join(f"{i}. <{refs[i - 1]}> HEADLINE: {cut(h, 200)}\nPAGE DATE: {d.date().isoformat() if d else 'not found'}\nTEXT: {cut(x, 1200) or '(none)'}"
                       for i, (h, d, x) in enumerate(rows, 1))
    try:
        got = ai_call_tool(http, key, acfg, VERIFY_SYSTEM.format(today=t.date().isoformat(), days=days), user, VERIFY_TOOL, max_tokens=1500)
    except Exception as e:
        log(f"aidates: {type(e).__name__}")
        return {}
    out = {}
    for d in got.get("items", []):
        try:
            if d.get("recency") not in ("fresh", "old", "unclear"):
                continue
            # by the code it echoes; an answer with a code that is not ours is counted by its number only
            # when that number is in range and the model sent no code at all
            ref = str(d.get("ref") or "").strip().strip("<>")
            if ref in refs:
                i = refs.index(ref)
            elif not ref and 0 < int(d["id"]) <= len(rows):
                i = int(d["id"]) - 1
            else:
                continue
            out[i] = (d["recency"], str(d.get("event_date") or "")[:10])
        except (KeyError, TypeError, ValueError):
            pass
    return out


def source_keys(it):
    """Names an outlet is remembered by: its domain when known, and the name printed after the headline."""
    keys = []
    dom = norm_domain(it.get("pub_url") or "")
    if dom:
        keys.append(dom)
    head, meta, link = news_parts(it["text"])
    if link and "news.google.com" not in link:
        keys.append(norm_domain(link))
    src = meta.split(" · ")[0].strip().lower() if meta else ""
    if src:
        keys.append("src:" + src)
    return list(dict.fromkeys(k for k in keys if k))


def date_confirm(s, how, low_cap=65):
    """The story's date is settled: the warning goes and the score it had before the warning comes back."""
    s.pop("date_unsure", None)
    if s.get("pub_checked") in (None, "skipped", "unknown"):
        s["pub_checked"] = how
    raw = s.pop("ai_raw", None)
    if raw is None and s.get("facts") and (s.get("ai_score") or 0) >= 60:
        raw = fact_score(s["facts"])  # stories capped before the uncapped score was kept
    if raw is not None and raw > (s.get("ai_score") or 0):
        s["ai_score"] = min(raw, story_cap(s, low_cap))


def date_settled(s):
    return s.get("old_article") or s.get("pub_checked") not in (None, "skipped", "unknown")


def check_dates(cfg, http, items, t, state=None, recheck=False, limit=None):
    """News items that score high get their article opened: the date it was first published is read from
    the page, and the AI reads the opening lines to see when the event happened. Old articles drop to the
    bottom and their outlet is remembered. An item whose date cannot be confirmed can still be listed
    (marked as such, below news.date_unsure_max_score) but never rings as BREAKING. Works on new items
    and on stored stories alike."""
    ncfg = cfg.get("news", {}) or {}
    dcfg = cfg.get("digest", {}) or {}
    floor = ncfg.get("date_check_min_score", 60)
    max_age = dt.timedelta(days=ncfg.get("date_max_age_days", 4))
    unsure_cap = min(ncfg.get("date_unsure_max_score", 69), dcfg.get("instant_min_score", 85) - 1)
    rel = state.setdefault("relisters", {}) if state is not None else {}
    for k in list(rel):
        rel[k] = [x for x in rel[k] if t - parse_iso(x) < dt.timedelta(days=45)]
        if not rel[k]:
            rel.pop(k)
    always = {x.lower() for x in ncfg.get("relisters", [])}  # outlets known to re-date old articles
    relister = lambda it: any(len(rel.get(k, [])) >= 2 or k.replace("src:", "") in always for k in source_keys(it))

    def old(it, when):
        it["ai_score"] = min(it.get("ai_score") or 0, 15)
        it["ai_keep"], it["urgent"], it["old_article"] = "report", False, when or "old"
        it.pop("date_unsure", None)
        for f in ("dfix", "dfixwhy", "dfix_fg", "dfix_r", "dfixstory"):
            it.pop(f, None)
        for k in source_keys(it):
            rel.setdefault(k, []).append(iso(t))
            rel[k] = rel[k][-6:]
        log(f"datecheck: old article ({when}) {cut(plain(it['text']), 90)}")

    again = lambda it: recheck and it.get("pub_checked") == "unknown" and not it.get("pub_rechecked")
    # a copy of a story whose date is still open is checked with the story's score: it may be the source that settles it
    sc_of = lambda it: max(it.get("ai_score") or 0, it.get("of_score") or 0)
    todo = [it for it in items if it["check"] in ("news", "outlets") and (it.get("pub_checked") in (None, "skipped") or again(it))
            and not it.get("old_article")
            and (sc_of(it) >= floor or (sc_of(it) >= 40 and relister(it)))]
    todo.sort(key=lambda it: -sc_of(it))
    n_max = limit or ncfg.get("date_checks_per_run", 16)
    batch, late = todo[:n_max], todo[n_max:]
    if time.time() > DEADLINE[0] - 30:
        batch, late = [], todo
    for it in late:
        it["pub_checked"] = it.get("pub_checked") or "skipped"

    def open_one(it):
        head, _, link = news_parts(it["text"])
        pub, text, final = None, "", None
        try:
            url = link
            if url and "news.google.com" in url:
                url = gnews_decode(url) or find_article(http, head)
            if url and time.time() < DEADLINE[0] - 20:
                try:
                    r = http.get(url, retry=False, timeout=8)
                    if r.ok:
                        pub, text, final = page_date(r.text, r.url), page_text(r.text), r.url
                except Exception as ex:
                    log(f"datecheck: {type(ex).__name__}")
                if pub is None and "news.google.com" not in url:
                    pub = url_date(url)  # the page would not open (many sites refuse servers): a date in its address still counts
                    final = final or (url if pub else None)
        except Exception as ex:
            log(f"datecheck: {type(ex).__name__}")
        return it, pub, text, final

    opened = []
    with ThreadPoolExecutor(6) as ex:
        res = list(ex.map(open_one, batch))
    for it, pub, text, final in res:
        if final:
            it["pub_url"] = final
        if recheck:
            it["pub_rechecked"] = True
        it["pub_checked"] = iso(pub) if pub else "unknown"
        if pub and t - pub > max_age:
            old(it, pub.date().isoformat())
        else:
            opened.append((it, pub, text))
    # the AI reads the opening of every article that was fetched: catches re-dated and translated archives
    rows = [(it.get("line") or news_parts(it["text"])[0], pub, text) for it, pub, text in opened if text]
    verdict = ai_verify_dates(cfg, http, rows, t, state)
    idx = 0
    for it, pub, text in opened:
        rec, when = (verdict.get(idx, ("unclear", "")) if text else ("unclear", ""))
        idx += 1 if text else 0
        if rec == "old":
            old(it, when)
            continue
        if pub or rec == "fresh":
            it.pop("date_unsure", None)
            if not pub:
                it["pub_checked"] = "ai"
            continue
        if relister(it):
            old(it, "unconfirmed, outlet re-lists old articles")
    for it in todo:
        if it.get("old_article") or it.get("pub_checked") not in ("unknown", "skipped"):
            continue
        if outlets(it) >= 3 and not relister(it):
            date_confirm(it, "sources", ncfg.get("low_trust_max_score", 65))  # three outlets on one event in two days: it is current
            continue
        mark_unsure(it, unsure_cap)


def mark_unsure(it, unsure_cap):
    """Listed with a warning, never a phone buzz; the score it had is kept for when the date is settled."""
    it["date_unsure"] = True
    if (it.get("ai_score") or 0) > unsure_cap:
        it.setdefault("ai_raw", it["ai_score"])
        it["ai_score"] = unsure_cap
    it["urgent"] = False


def sent_usd(txt):
    """Dollar amount an on-chain alert says was sent (the first "sent $X"). None when it names none."""
    m = re.search(r"\bsent \$([\d,]+(?:\.\d+)?)\s?([KMB]?)", txt)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", "")) * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[m.group(2)]
    except ValueError:
        return None


ANALYSIS_RE = re.compile(r"what (it|this|that) means|what to know|what we know|explained\b|explainer|raises? questions|here.s (what|why|how)|"
                         r"everything you need to know|why it matters|(^|[\s\[\]])(opinion|analysis|comment|column|editorial|review|guide)\s?[:|]|"
                         r"\bhow to\b|\btop \d+\b|\bbest \w+ (casinos?|sites|apps|bonus)|\balternatives\b|\btry these\b|"
                         r"\b(promo|bonus|referral) codes?\b", re.I)


STEP_STEMS = {hstem(w) for w in """charge charged charges charging indict indicted indictment arrest arrested arrests convict convicted conviction
sentence sentenced fine fined fines ban banned bans block blocked blocks seize seized seizure raid raided raids sue sued sues lawsuit shut shuts closes
closed closure revoke revoked suspend suspended suspension freeze frozen freezes plead pleads pleaded guilty verdict ruling ruled appeal appeals settle
settled settlement extradite extradited jail jailed prison bankrupt bankruptcy insolvent insolvency liquidation hack hacked drained stolen exits
resigns resigned fired dismissed acquitted cleared dropped refund refunds repay repaid withdraws withdrawn
effect force enacted vetoed repealed overturned upheld reversed vacated enjoined injunction denied denies granted grants rejected rejects
dismiss dismisses approved approves struck liquidated extradition recovered compensated""".split()}


OWN_RE = re.compile(r"fair\s?gambling|cura[çc]ao (casino )?(files|filings|leak|papers)|leaked cura[çc]ao|cura[çc]ao[- ]leak", re.I)


def fg_mark(state, it):
    """An item that repeats a FairGambling headline is marked, and the most it may score is returned
    (None when it repeats nothing). Another outlet catching up on our story is not news (30: counted,
    not listed). It comes through untouched only when the AI sees a new step AND the headline names one
    our own headline does not have (charged, fined, banned...). When only the AI sees a new step it is
    listed low and never rings: the AI calls late re-reports a new step too often to be trusted alone."""
    if it["check"] not in ("news", "outlets", "telegram", "x", "forum"):
        return None
    if OWN_RE.search(news_parts(it["text"])[0] if it["check"] in ("news", "outlets") else it["text"]):
        it["fg_dup"] = "our own reporting"  # another outlet writing up what we published: never news to us
        return 30
    m = fg_match(state, it["text"]) or (it.get("line") and fg_match(state, it["line"]))
    if not m:
        it.pop("fg_dup", None)
        return None
    ours, shared, fresh = m
    f = it.get("facts") or {}
    follow = f.get("novelty") == "follow_up"
    mine = head_stems(it["text"]) | (head_stems(it["line"]) if it.get("line") else set())
    if follow and (mine & STEP_STEMS) - head_stems(ours):
        it.pop("fg_dup", None)
        return None
    if not fresh:
        # An older headline of ours has had weeks for unrelated news to share its words (California sued
        # Kalshi, later the CFTC sued California). It only counts when the AI, which is shown that headline,
        # saw the same event too, or the two share a figure on top of four naming words ("10m", "400k").
        if not f.get("fg_covered") and not (len(shared) >= 4 and any(ch.isdigit() for w in shared for ch in w)):
            it.pop("fg_dup", None)
            return None
    it["fg_dup"] = ours
    return 55 if follow else 30


def story_cap(s, low_cap=65, unsure_cap=None):
    """The most a story may score, whatever the AI says: our own news repeated, commentary, a site that
    rewrites others, an unconfirmed date."""
    cap = 100
    if s.get("fg_dup"):
        cap = min(cap, 55 if (s.get("facts") or {}).get("novelty") == "follow_up" else 30)
    if s.get("analysis"):
        cap = min(cap, 55)
    if s.get("low_trust"):
        cap = min(cap, low_cap)
    if unsure_cap is not None and s.get("date_unsure"):
        cap = min(cap, unsure_cap)
    return cap


def apply_caps(cfg, items, state=None):
    """Rules the AI's own score cannot override: news FairGambling already published, commentary on known news,
    content farms, small on-chain moves."""
    ncfg = cfg.get("news", {}) or {}
    low = {x.lower() for x in ncfg.get("low_trust", [])}
    capped = {r["id"]: r["cap"] for r in (state or {}).get("ledger", []) if r.get("cap") is not None}
    for it in items:
        sc = it.get("ai_score")
        if sc is None:
            continue
        if it.get("sid") in capped and sc > capped[it["sid"]]:  # the reader's own verdict on this story
            it["ai_score"] = sc = capped[it["sid"]]
            it["urgent"] = False
            if it.get("ai_keep") == "urgent":
                it["ai_keep"] = "update"
        cap = fg_mark(state, it)
        if cap is not None:  # another outlet reporting, later, what we already published
            it["ai_score"] = sc = min(sc, cap)
            it["urgent"] = False
            if it.get("ai_keep") in ("urgent", "update"):
                it["ai_keep"] = "report" if cap <= 30 else "update"
        if it["check"] in ("news", "outlets", "telegram", "x"):
            head = news_parts(it["text"])[0] if it["check"] in ("news", "outlets") else it["text"]
            if ANALYSIS_RE.search(head):
                it["analysis"] = True  # "what it means", explainers, opinion: no new fact in it
                it["ai_score"] = sc = min(sc, 55)
                it["urgent"] = False
                if it.get("ai_keep") == "urgent":
                    it["ai_keep"] = "update"
            if low and it["check"] in ("news", "outlets") and it.get("sources", 1) <= 1 \
                    and any(k.replace("src:", "") in low for k in source_keys(it)):
                it["low_trust"] = True  # a site that rewrites other outlets: listed, never a lead on its own
                it["ai_score"] = sc = min(sc, ncfg.get("low_trust_max_score", 65))
                it["urgent"] = False
        if it.get("key", "").startswith(("out:", "w:")):
            # A casino wallet paying out is its daily business. Only money that was parked, sent to a mixer
            # or moved by a suspect wallet says something on its own; the rest is background whatever its size
            # (the AI scored a routine $600K transfer 100: "money lost at a big brand").
            usd = sent_usd(it["text"])
            odd = "PARKED" in it["text"] or "SUSPECT WALLET MOVED" in it["text"] or any(m in it["text"] for m in mixers(cfg))
            if it["key"].startswith("w:") or (usd is not None and usd < (cfg.get("digest", {}) or {}).get("onchain_instant_min_usd", 500000)):
                it["ai_score"] = min(sc, 55)
            elif not odd:
                it["ai_score"] = min(sc, 65)
                it["urgent"] = False
                if it.get("ai_keep") == "urgent":
                    it["ai_keep"] = "update"


def instant_worthy(cfg, s):
    """Breaking news only: worth a phone buzz right now. Everything else waits for the digest."""
    k, txt = s["key"], s["text"]
    dcfg = cfg.get("digest", {}) or {}
    if k.startswith("w:"):
        return False  # one wallet's balance falling is routine (hot wallets are swept daily): digest at most
    if k.startswith(("drain:", "adm:", "fan:")):
        return True  # contract drained, admin change, money fanning out
    if k.startswith("site:") and " is seized:" in txt:
        return True  # a seizure banner is a measured fact: no verdict of the AI, least of all a quick "noise", takes its ring away
    if s.get("ai_score") is not None and s["ai_score"] < 50 and s["check"] in HARD_CHECKS:
        return False  # a measured fact the AI itself rates as minor (a small site down, a tiny transfer)
    if k.startswith("lic:"):
        return known_site(cfg, txt)  # a licence cluster only matters when a known casino is in it
    if k.startswith("out:"):
        # a casino moving money is routine; only stolen, parked or laundered money is news
        usd = sent_usd(txt)
        big = usd is None or usd >= dcfg.get("onchain_instant_min_usd", 500000)
        return big and ("PARKED" in txt or "SUSPECT WALLET MOVED" in txt or any(m in txt for m in mixers(cfg)))
    if k.startswith("msg:"):
        return s.get("level") == HIGH
    if k.startswith("site:"):
        return " is seized:" in txt or (s.get("level") == HIGH and re.search(r" is (down|notice):", txt) is not None)
    if k.startswith("hk:"):
        return s.get("level") == HIGH and GAMBLING_HACK_RE.search(txt) is not None
    if s["check"] in ("news", "outlets", "telegram", "forum", "x", "pages", "register"):
        if s.get("ai_score") is not None:
            if s["check"] in ("news", "outlets") and (s.get("pub_checked") in (None, "skipped") or s.get("analysis")):
                return False  # never ring before the article's date is confirmed, and never for commentary
            return s.get("ai_keep") == "urgent" and s["ai_score"] >= dcfg.get("instant_min_score", 85)
        if s.get("ai_failed"):
            return False  # the AI could not judge it (three failures, or the month's budget is spent): listed, never a ring
        return bool(s.get("urgent")) and topic(s) in ("hack", "police")
    return False


def digest_ok(cfg, s):
    """Listed in the digest (not just counted)."""
    k, c = s["key"], s["check"]
    if k.startswith(ROUTINE_KEYS) or not visible(s):
        return False
    if c in ("chain", "wallet", "message", "freeze", "token"):
        return instant_worthy(cfg, s) or k.startswith(("flow:", "fzl:", "tok:"))
    if c == "sites":
        # only known casinos: unknown sites going down are counted in the footer
        return (k.startswith("lic:") or s.get("level") == HIGH) and known_site(cfg, s["text"])
    if c == "hacks":
        return GAMBLING_HACK_RE.search(s["text"]) is not None
    floor = (cfg.get("digest", {}) or {}).get("min_score", 40)
    if s.get("ai_score") is not None and s["ai_score"] < floor and not s.get("urgent"):
        return False
    return True


def digest_due(cfg, state, t):
    """The latest digest hour that has passed (today or yesterday), if it was not sent yet and is
    less than 3 hours old. GitHub's schedule often skips 30+ minutes, so this never misses a slot."""
    dcfg = cfg.get("digest", {}) or {}
    lt = t.astimezone(local_tz(cfg))
    hours = sorted(dcfg.get("hours", [8, 12, 16, 20]))
    cands = [lt.replace(hour=h, minute=0, second=0, microsecond=0) - dt.timedelta(days=d) for d in (0, 1) for h in hours]
    past = [c for c in cands if c <= lt]
    if not past:
        return None
    last = max(past)
    slot = f"{last:%Y-%m-%d} {last.hour:02d}"
    if state.get("digest_slot") != slot and lt - last < dt.timedelta(hours=dcfg.get("late_hours", 3)):
        return slot
    return None


FG_KINDS = ("news", "spotlight", "investigations")
FG_PAGE_SLUGS = {"editorial-policy", "about-us", "authors", "contact", "privacy-policy", "terms"}


def fg_titles(xml, t):
    """Every article in FairGambling's own sitemap as (kind, slug, last change), newest first. News stands in
    the sitemap in the order it was published; the few spotlights and investigations are placed by their date."""
    news, other = [], []
    for block in re.findall(r"<url>(.*?)</url>", xml, re.S):
        m = re.search(r"<loc>\s*https?://(?:www\.)?fairgambling\.com/([a-z]+)/([a-z0-9-]{8,})\s*</loc>", block)
        if not m or m.group(1) not in FG_KINDS or m.group(2) in FG_PAGE_SLUGS or m.group(2).count("-") < 2:
            continue
        lm = re.search(r"<lastmod>([^<]+)</lastmod>", block)
        (news if m.group(1) == "news" else other).append((m.group(1), m.group(2), lm.group(1)[:10] if lm else ""))
    fresh = (t - dt.timedelta(days=45)).date().isoformat()
    other.sort(key=lambda x: x[2], reverse=True)
    return [x for x in other if x[2] >= fresh] + news + [x for x in other if x[2] < fresh]


def fg_index(cfg, http, state, t):
    """FairGambling's own articles, refreshed every 3 hours: all of them from the site's sitemap (the news
    page alone only lists the latest dozen, so a story of three weeks ago looked new: 23 Dec 2026, a forum
    thread on the Rollbit Plinko payout). "recent" is the newest 60 headlines, "all" every headline, "fresh"
    the ones of the last ten days: the stories other outlets are still catching up on."""
    st = state.setdefault("fg_index", {})
    if st.get("at") and st.get("v") == 3 and t - parse_iso(st["at"]) < dt.timedelta(hours=3) \
            and any(r.get("fg") for r in state.get("ledger", [])):
        return st.get("slugs", [])
    dcfg = cfg.get("digest", {}) or {}
    slugs = set(st.get("slugs", []))
    titles = []
    try:
        found = fg_titles(http.get(dcfg.get("fg_sitemap", "https://www.fairgambling.com/sitemap-editorial.xml")).text, t)
        slugs |= {x[1] for x in found}
        titles = [x[1].replace("-", " ").capitalize() for x in found]
        led_fg(state, found, t)
        since = (t - dt.timedelta(days=10)).date().isoformat()
        fresh = [x[1].replace("-", " ").capitalize() for x in found[:30] if x[2] >= since]
    except Exception:
        pass
    if len(titles) < 20:  # no sitemap: the listing pages, as before
        titles = []
        for url in dcfg.get("fg_pages", ["https://www.fairgambling.com/news", "https://www.fairgambling.com/spotlight"]):
            try:
                txt = http.get(url).text
                found = re.findall(r'href="(?:https://www\.fairgambling\.com)?/(?:news|spotlight)/([a-z0-9-]{8,})"', txt)
                slugs |= set(found)
                titles += [f.replace("-", " ").capitalize() for f in dict.fromkeys(found) if not f.startswith("authors")]
            except Exception:
                pass
    st["slugs"], st["at"] = sorted(slugs)[-2000:], iso(t)
    if titles:
        titles = list(dict.fromkeys(titles))
        st["recent"] = titles[:60]
        if len(titles) >= 20:
            st["all"], st["fresh"], st["v"] = titles[:500], fresh, 3
        else:
            st.pop("all", None), st.pop("fresh", None)
    return st["slugs"]


def _words(text):
    return {w for w in re.findall(r"[a-z0-9]{3,}", text.lower().replace("'", "")) if w not in FG_STOP}


def on_fg(s, slugs):
    """Rough match of a story against our own article slugs: 3+ shared keywords."""
    w = _words(disp(s, 300)[0])
    if len(w) < 3:
        return False
    for sl in slugs:
        common = w & (set(sl.split("-")) - FG_STOP)
        if len(common) >= 3 and len(common) / max(1, min(len(w), len(set(sl.split("-"))))) >= 0.45:
            return True
    return False


def when_str(cfg, iso_t):
    lt = parse_iso(iso_t).astimezone(local_tz(cfg))
    return f"{lt.day} {lt:%b %H:%M}"


def digest_item(cfg, s, slugs, since=None, week=False, rank=None):
    head, meta, link = disp(s, 150)
    icon = TOPIC_ICON[topic(s)]
    num = f"<b>{rank}.</b> " if rank else ""
    sc = s.get("ai_score")
    if sc is not None:
        sc = min(sc, story_cap(s))
        dot = "🔴" if sc >= 80 else "🟠" if sc >= 60 else "🟡" if sc >= 40 else "⚪"
        badge = f"{dot} <b>{sc}/100</b> · "
    else:
        badge = ""
    tags = []
    if since and parse_iso(s["first"]) > since:
        tags.append("🆕")
    if s.get("instant"):
        tags.append("🚨")
    elif s.get("lead") and rank:
        tags.append("📡 sent as a lead")
    if s.get("follows") or s.get("step"):
        tags.append("🔄 new step")
    origin = (s.get("dfacts") or {}).get("origin") or (s.get("facts") or {}).get("origin")
    if origin == "official_document":
        tags.append("📄 primary source")
    elif origin == "local_outlet" and s.get("sources", 1) <= 2:
        tags.append("🌍 local outlet only")
    if s.get("date_unsure"):
        tags.append("⚠️ date not confirmed")
    if (slugs and on_fg(s, slugs)) or s.get("fg_dup"):
        tags.append("✅ on FG")
    # one date per line: the article's own date when the outlet gives one, otherwise when we found it
    pub = re.search(r"(?:^|·\s)(\d{1,2} [A-Z][a-z]{2})(?=\s*(·|$))", meta)
    if pub:
        meta = re.sub(r"\s{2,}", " ", (meta[:pub.start()] + meta[pub.end():]).strip(" ·").replace(" ·  · ", " · "))
        date = pub.group(1)
    else:
        date = when_str(cfg, s["first"])
    if week and s.get("bumped"):
        date += f" · new coverage {when_str(cfg, s['bumped']).rsplit(' ', 1)[0]}"
    srcs = f"+{s['sources'] - 1} more source{'s' if s['sources'] > 2 else ''}" if s.get("sources", 1) > 1 and not s.get("also") else ""
    sub = " · ".join(x for x in [date, meta, srcs, more_note(s)] if x)
    arrow = f' <a href="{esc(link)}">↗</a>' if link else ""
    w = re.sub(r"</?[a-z][a-z0-9]*\s*/?>", "", s.get("why") or "", flags=re.I).strip()  # a stray tag in the AI's words is not shown
    why = f"\n      {esc(cut(w, 110))}" if w and sc is not None and sc >= 50 else ""
    note = own_note(cfg, s) if sc is not None and sc >= 50 else ""
    return (f"{num}{badge}{icon} <b>{esc(head)}</b>" + (" " + " ".join(tags) if tags else "")
            + f"\n      <i>{esc(sub)}</i>{arrow}" + why + (f"\n      🧭 {esc(cut(note, 230))}" if note else ""))


def ai_digest_summary(cfg, http, top48, week):
    key = os.environ.get("ANTHROPIC_API_KEY")
    acfg = cfg.get("ai", {}) or {}
    if not key or acfg.get("enabled", True) is False:
        return ""
    if not (top48 or week):
        return "Quiet window: nothing new cleared the bar."
    system = ("You write the summary at the top of a news digest for a journalist at FairGambling, an independent watchdog "
              "for crypto casino players that checks operators against on-chain data and also covers online gambling "
              "regulation and prediction markets (as finance, not casinos). Write at most 3 sentences (70 words) in plain, "
              "professional English: the most important development for FairGambling first, then what else is worth a "
              "look. Follow the ranking you are given: the first item is the most important. Never invent an angle or say what "
              "FairGambling could do with a story, and never lead with everyday player complaints. Use only facts from the "
              "list and attribute allegations. No hype, no em dashes, no colon reveals, no lists, no headline fragments. "
              "If nothing stands out, say so in one sentence.")
    user = ("Last 48 hours, most important first:\n" + "\n".join("- " + disp(s, 200)[0] for s in top48[:10])
            + "\n\nStill developing this week:\n" + ("\n".join("- " + disp(s, 200)[0] for s in week[:5]) or "- none"))
    tool = {"name": "write_summary", "description": "The digest summary.",
            "input_schema": {"type": "object", "required": ["summary"],
                             "properties": {"summary": {"type": "string"}}}}
    try:
        got = ai_call_tool(http, key, acfg, system, user, tool, max_tokens=600)
        txt = re.sub(r"\s+", " ", re.sub(r"\s*[—–]\s*", ", ", str(got.get("summary") or ""))).strip()
        if not txt:
            print("digest: summary empty")
            return ""  # no summary block this time; the list below is complete without it
        if len(txt) > 520:  # never cut inside a sentence: keep the sentences that fit
            kept = ""
            for sent in re.split(r"(?<=[.!?])\s+", txt):
                if len(kept) + len(sent) + 1 > 520:
                    break
                kept += (" " if kept else "") + sent
            txt = kept or cut(txt, 520)
        return txt
    except Exception as e:
        log(f"aisummary: {type(e).__name__}")
        code = getattr(getattr(e, "response", None), "status_code", "")
        return f"⚠️ AI summary unavailable ({type(e).__name__} {code})".strip()


def ai_backfill(cfg, http, state, t, limit=160):
    """Stories from this week that the AI never judged (stored while it was failing): judge them now,
    before a digest, so they are not hidden. Each story is tried once."""
    if not ai_on():
        return
    todo = backfill_todo(cfg, state, t)
    cands = todo[:limit]
    if not cands:
        return 0
    items = [{"key": s["key"], "check": s["check"], "level": s["level"], "text": s["text"],
              "urgent": bool(s.get("urgent")), "minor": False} for s in cands]
    ai_review(cfg, http, items, state)
    apply_caps(cfg, items, state)
    left = len(todo) - len(cands)
    for s, it in zip(cands, items):
        if "ai_pending" in it:
            # no usable verdict: one more try on a later pass, then the story keeps its rule-based result
            s["bf_tries"] = s.get("bf_tries", 0) + 1
            if s["bf_tries"] < 2:
                left += 1
                continue
            s["backfilled"] = RUBRIC
            continue
        s.pop("bf_tries", None)
        s["backfilled"] = RUBRIC
        for f in ("line", "ai_keep", "ai_score", "why", "topic", "summary", "details", "rubric", "facts", "analysis", "low_trust", "fg_dup",
                  "sid", "link", "v", "step"):
            if it.get(f) is not None:
                s[f] = it[f]
        s["urgent"], s["minor"] = it["urgent"], it.get("minor", False)
        led_attach(state, it, s, t)
    return left


def backfill_todo(cfg, state, t):
    """Stored stories of the week that still have no verdict from the current rubric, newest first."""
    week = dt.timedelta(days=(cfg.get("digest", {}) or {}).get("keep_days", 7))
    todo = [s for s in state.get("stories", []) if s.get("rubric") != RUBRIC and s.get("backfilled") != RUBRIC
            and s["check"] not in HARD_CHECKS and t - parse_iso(s["first"]) <= week
            and (not s.get("minor") or s.get("ai_keep") in ("urgent", "update", "report"))]
    if (cfg.get("ai", {}) or {}).get("judge", 2) == 2:
        # a story that has a verdict keeps it: judged again it would find itself among the known stories
        todo = [s for s in todo if not s.get("ai_keep") and not s.get("sid") and t - parse_iso(s["first"]) <= dt.timedelta(hours=48)]
    return sorted(todo, key=lambda s: s["first"], reverse=True)


RERANK_SYSTEM = """You are the editor scoring stories for a FairGambling news digest. FairGambling is a watchdog for crypto casino players that checks operators against on-chain data and documents; it also covers online gambling enforcement and prediction markets (as finance, not casinos).

Judge each story on its own, by what happened, not by how dramatic the headline is.

{facts}

Answer guides from stories we know: "$5.3M drained from nine crypto casinos" money_lost/known_online/normal; "Czech police charge 15 over Betfin" criminal/known_online; "Turkey detains Polymarket promoters" criminal/prediction_market/normal; "soldier convicted over Polymarket Maduro bets" criminal/prediction_market; "Stake says Limbo paid below advertised RTP" operator_fault/big_brand; "Swedish prosecutor opens Rainbet case" probe_opened/big_brand; "Rainbet faces scrutiny over billions in deposits and a hidden owner" exposé/big_brand/major; "Utah sues Stake.us" lawsuit/big_brand; "Australia moves to block Duel" regulator_action/big_brand; "Stake scales back US operations" market_exit/big_brand; "Gamdom AC Milan deal" business/big_brand; "Kalshi funding round" business/prediction_market; "Turkish police detain football official over illegal betting" criminal/sports_or_landbased; "forum users say BC.Game won't release funds" complaint/big_brand; "crypto hack statistics" data/not_gambling.
- A story marked [ALREADY ON FAIRGAMBLING] is a repeat unless the item shows a real new step.
- If the item has no clear link to gambling, casinos, betting or prediction markets (a general bitcoin theft case, a crypto market story), subject is crypto_other when it is about crypto and not_gambling otherwise.
- If two candidates are the same story (same event, different outlets or days), give the less informative one "same_as" with the id of the better one.
- Items marked [SCORED n: keep] were scored in an earlier digest. Do not change them; they are listed so new items stay consistent with them and so you can mark a new item as same_as one of them. A new item about the same event as a scored one gets novelty repeat (or follow_up if it adds a real new step) and the same story words.
- "why": at most 12 words, plain English, no em dashes. Say why the story matters to a reader. Never mention anchors, scores or this scoring.

Recent FairGambling headlines:
{fg_recent}"""

RERANK_TOOL = {"name": "rank", "description": "A score for every candidate, each judged on its own.",
               "input_schema": {"type": "object", "required": ["items"], "properties": {"items": {"type": "array", "items": {
                   "type": "object", "required": ["id", "event", "subject", "scale", "novelty", "story"], "properties": {
                       "id": {"type": "integer"}, **FACT_PROPS, "why": {"type": "string"},
                       "same_as": {"type": ["integer", "null"]}}}}}}}


RERANK_STATS = {}


def ai_rerank(cfg, http, state, cands, slugs):
    """One calibrated scoring pass over the digest candidates, each judged on its own against fixed anchors.
    Sets s['dscore'] (digest score) and s['dwhy']; falls back to the per-item score."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    acfg = cfg.get("ai", {}) or {}
    if not key or not cands or acfg.get("enabled", True) is False:
        return
    fg_recent = "\n".join("- " + x for x in (state.get("fg_index", {}).get("recent") or [])[:40]) or "- (none loaded)"
    if all(s.get("dscore") is not None for s in cands):
        return  # nothing new to score
    rows = []
    for i, s in enumerate(cands, 1):
        head, meta, _ = disp(s, 200)
        flag = " [ALREADY ON FAIRGAMBLING]" if slugs and on_fg(s, slugs) else ""
        fixed = f" [SCORED {s['dscore']}: keep]" if s.get("dscore") is not None else ""
        rows.append(f"{i}. ({when_str(cfg, s['first'])}; {meta or s['check']}){flag}{fixed} {head}")
    # new items in groups of 15 (answers never get cut off); every group also sees the already-scored ones

    def fits(d):
        # a vote whose story name has nothing in common with the candidate it is numbered for is a miscount
        i = int(d["id"])
        return 0 < i <= len(cands) and verdict_fits(cands[i - 1].get("line") or cands[i - 1]["text"], f"{d.get('story') or ''} {d.get('why') or ''}")

    old_rows = [r for r, s in zip(rows, cands) if s.get("dscore") is not None]
    new_rows = [r for r, s in zip(rows, cands) if s.get("dscore") is None]
    groups = [old_rows + new_rows[k:k + 15] for k in range(0, len(new_rows), 15)]
    system = RERANK_SYSTEM.replace("{facts}", FACTS_GUIDE).format(fg_recent=fg_recent)

    def one(g):
        try:
            return ai_call_tool(http, key, acfg, system, "Candidates:\n" + "\n".join(g), RERANK_TOOL, max_tokens=4000), None
        except Exception as e:
            return None, e
    # every group is judged twice; where the two answers differ by more than 5 points a third
    # answer decides (median), so one odd answer can never move a story far
    got, errs = {"items": []}, []
    votes = {}
    with ThreadPoolExecutor(6) as ex:
        for res, e in ex.map(one, groups + groups):
            if res is None:
                errs.append(e)
                continue
            for d in res.get("items", []):
                try:
                    if fits(d):
                        votes.setdefault(int(d["id"]), []).append(d)
                except (KeyError, TypeError, ValueError):
                    pass
    fg_of = lambda i: bool(slugs and 0 < i <= len(cands) and on_fg(cands[i - 1], slugs))
    third = [i for i, v in votes.items() if len(v) >= 2 and not (0 < i <= len(cands) and cands[i - 1].get("facts")) and None not in (fact_score(v[0], fg_of(i)), fact_score(v[1], fg_of(i)))
             and abs(fact_score(v[0], fg_of(i)) - fact_score(v[1], fg_of(i))) > 5]
    if third:
        g = old_rows + [rows[i - 1] for i in third]
        res, e = one(g)
        for d in (res or {}).get("items", []):
            try:
                if int(d["id"]) in third and fits(d):
                    votes[int(d["id"])].append(d)
            except (KeyError, TypeError, ValueError):
                pass
    for i, v in votes.items():
        f0 = cands[i - 1].get("facts") if 0 < i <= len(cands) else None
        if f0 and len(v) < 3:
            v = v + [dict(f0, id=i, story=v[0].get("story"))]  # the check-time answer is the third vote
        scored = sorted((fact_score(d, fg_of(i)), n) for n, d in enumerate(v) if fact_score(d, fg_of(i)) is not None)
        if not scored:
            continue
        pick = v[scored[(len(scored) - 1) // 2][1]]  # the median answer (lower middle for two)
        got["items"].append(pick)
    RERANK_STATS["votes_split"] = len(third)
    for e in errs[:1]:
        code = getattr(getattr(e, "response", None), "status_code", "")
        try:
            msg = e.response.json().get("error", {}).get("message", "")[:120]
        except Exception:
            msg = ""
        log(f"airerank: {type(e).__name__} {code} {msg}".strip())
    if not got["items"]:
        return
    split = RERANK_STATS.get("votes_split", 0)
    RERANK_STATS.clear()
    RERANK_STATS.update(votes_split=split, returned=len(got.get("items", [])), keys=sorted(got.keys()),
                        events=sorted({str(d.get("event")) for d in got.get("items", [])})[:12],
                        subjects=sorted({str(d.get("subject")) for d in got.get("items", [])})[:8])
    for d in got.get("items", []):
        try:
            s = cands[int(d["id"]) - 1]
            fixed = s.get("dscore") is not None
            fs = fact_score(d, bool(slugs and on_fg(s, slugs)))
            if not fixed and fs is None:
                continue
            sc = s["dscore"] if fixed else fs
            s["dfacts"] = {k: d.get(k) for k in ("event", "subject", "scale", "novelty", "origin")}
            if d.get("story"):
                s["dstory"] = str(d["story"])[:60]
            head = disp(s, 300)[0]
            if COMPLAINT_RE.search(head) and not BIG_COMPLAINT_RE.search(head):
                sc = min(sc, 30)  # player accusations are not news on their own
            s["dscore"] = sc
            try:
                same = int(d.get("same_as")) if d.get("same_as") not in (None, "", "null") else None
            except (TypeError, ValueError):
                same = None
            if same and same != int(d["id"]) and 0 < same <= len(cands):
                s["ddup"] = id(cands[same - 1])
            if d.get("why") and not fixed:
                why = str(d["why"])
                if not re.search(r"anchor|\bscor|\btier\b|\b\d{2}\b", why, re.I):
                    s["dwhy"] = cut(re.sub(r"\s*[—–]\s*", ", ", why), 110)
            if not fixed:
                s["dfix"], s["dfixwhy"], s["dfix_fg"] = sc, s.get("dwhy"), bool(slugs and on_fg(s, slugs))
                s["dfix_r"], s["dfixstory"] = RUBRIC, s.get("dstory")
        except (KeyError, ValueError, IndexError, TypeError):
            continue


def pick_score(cfg, s):
    """How strong a digest candidate is: the score it was already shown with, else the AI's score.
    "Urgent" only breaks a tie (it used to add 100 points, so a routine licence notice marked urgent
    stood in line before every real story and the best ones were never ranked at all)."""
    if s.get("dfix") is not None and s.get("dfix_r") == RUBRIC:
        base = s["dfix"]
    elif s.get("ai_score") is not None:
        base = s["ai_score"]
    else:
        base = min(100, importance(cfg, s) - (100 if s.get("urgent") else 0))
    return base + (0.5 if s.get("urgent") else 0)


NEWS_CHECKS = ("news", "outlets", "telegram", "forum", "x", "pages", "register")
GATE_NOTE = """

THE GATE
You are now the last check before ONE item rings the reader's phone as BREAKING. A first editor has already answered; that answer is shown under the item. Answer the same questions again for this one item, strictly, with the gate tool: here link may also be same_report (with the story id) when a known story already covers it. Also write summary (two short sentences: what happened and what is known so far) and details (up to 4 short facts from the item: amounts, wallets, chain, time, who said it). Only facts that are in the item."""
GATE_TOOL = {"name": "gate", "description": "The second verdict on the one item.", "input_schema": {
    "type": "object", "required": ["relevance", "gambling_link", "link", "story", "tier", "nudge", "line", "why", "summary", "details"],
    "properties": {"relevance": {"type": "integer", "enum": [0, 1, 2, 3]}, "gambling_link": {"type": "string"},
                   "link": {"type": "string", "enum": ["new_event", "new_step", "same_report"]}, "story": {"type": "string"},
                   "tier": {"type": "integer", "enum": [95, 85, 70, 55, 40, 20]}, "nudge": {"type": "integer", "enum": [-5, 0, 5]},
                   "line": {"type": "string"}, "why": {"type": "string"}, "summary": {"type": "string"},
                   "details": {"type": "array", "items": {"type": "string"}}}}}


def big_model(cfg):
    return ((cfg.get("ai", {}) or {}).get("big") or {}).get("model", "claude-sonnet-5-6")


def ai_gate(cfg, http, state, s, t):
    """Before a news story rings as BREAKING a second, stronger model answers the same questions. It rings
    only when that answer also scores it as breaking; when the check cannot be made it goes out as a quiet lead."""
    acfg = cfg.get("ai", {}) or {}
    key = os.environ.get("ANTHROPIC_API_KEY")
    s["gated"] = True
    v = dict(s.get("v") or {})
    try:
        finder = led_finder(state)
        recs = {r["id"]: r for r in state.get("ledger", [])}
        cands = [c[0] for c in finder.candidates(id_clean(plain(s["text"])) + " " + (s.get("line") or ""), k=6, floor=0.18) if c[0] != s.get("sid")]
        if s.get("step") and s.get("sid") in recs:
            cands.insert(0, s["sid"])
        known = "\n".join(known_line(recs[c], t) for c in cands) or "(none)"
        system = JUDGE_SYSTEM.replace("{tier1}", ", ".join(TIER1)).replace("{brands}", ", ".join(
            dict.fromkeys(cfg.get("wallet_brands", []) + (cfg.get("forum", {}) or {}).get("brands", [])))[:3000]) + fb_notes(state, t) + GATE_NOTE
        user = (f"TODAY: {t:%Y-%m-%d, %H:%M} UTC\n\nKNOWN STORIES\n{known}\n\nITEM\n" + judge_row(1, "r00001", s, cands).split(". ", 1)[1]
                + f"\n   first answer: relevance {v.get('rel', v.get('relevance'))}, tier {v.get('tier')}, {s.get('link') or 'new_event'}, line: {s.get('line') or ''}")
        d = ai_call_tool(http, key, acfg, system, user, GATE_TOOL, max_tokens=6000, lists=(), model=big_model(cfg))
    except Exception as e:
        log(f"aigate/{type(e).__name__}{getattr(getattr(e, 'response', None), 'status_code', '')}: {str(e)[:60] if isinstance(e, ValueError) else ''}")
        s["ai_score"], s["ai_keep"], s["urgent"] = min(s.get("ai_score") or 0, 84), "update", False
        return False
    v.update({k: d.get(k) for k in ("relevance", "gambling_link", "tier", "nudge")})
    link = d.get("link") if d.get("link") in ("new_event", "new_step", "same_report") else "new_event"
    if link == "same_report" and str(d.get("story") or "") not in cands:
        link = s.get("link") or "new_event"  # a story it was not shown: the first answer stands
    v["link"] = link
    score, rel = judge_score(cfg, v, s, t)
    score = min(score, s.get("ai_score") or score) if score >= 85 else score
    if score >= 85 and rel == 3 and link != "same_report":
        for f in ("line", "why"):
            if d.get(f) and not NON_LATIN.search(str(d[f])):
                s[f] = cut(str(d[f]), 160 if f == "line" else 100)
        if d.get("summary") and not NON_LATIN.search(str(d["summary"])):
            s["summary"] = cut(str(d["summary"]), 300)
        if isinstance(d.get("details"), list):
            s["details"] = [cut(str(x), 160) for x in d["details"][:4] if x and not NON_LATIN.search(str(x))]
        s["ai_score"] = score
        return True
    s["ai_score"], s["ai_keep"], s["urgent"] = min(score, 84), ("report" if link == "same_report" else "update" if score >= 40 else "report"), False
    if link == "same_report":
        s["link"], s["sid"] = "same_report", str(d.get("story"))
    return False


EDITOR_SYSTEM = """You edit a news digest for one reader: a journalist at an independent outlet that checks crypto casinos against on-chain data and documents and also covers online gambling enforcement and prediction markets (as finance and law, not as casinos).
You get NEW stories since the last digest, each with an id, its score (0 to 100, higher matters more), what happened, the event key and its sources, and DEVELOPING: new steps in stories the reader already knows.
Do two things with the edit tool.
fold: pairs of NEW stories that are one event told twice (the same actor, the same act, the same numbers and day; one case seen from two outlets or in two headlines). Give the id to keep (the clearer, fuller line) and the id to fold into it. Two raids in two cities, two states suing one company, or a case and a later step in it are different: do not fold them. When in doubt, do not fold.
summary: at most 3 sentences and 70 words, in plain professional English. The most important development first, then what else is worth a look. Follow the scores; among stories with the same score, lead with the one that matters most to this reader. Use only the facts given, attribute allegations, never say what the reader could do with a story. No hype, no dashes used as pauses, no colon before a reveal, no lists, no headline fragments. If nothing stands out, say so in one sentence.
named: the id of every story the summary mentions (n3, d1), the most important first. The reader is shown each of them in the list under the summary, so name every one and no other."""
EDITOR_TOOL = {"name": "edit", "description": "The edit of this digest.", "input_schema": {
    "type": "object", "required": ["summary", "fold"],
    "properties": {"summary": {"type": "string"},
                   "named": {"type": "array", "items": {"type": "string"}},
                   "fold": {"type": "array", "items": {"type": "object", "required": ["keep", "fold"],
                                                       "properties": {"keep": {"type": "string"}, "fold": {"type": "string"}}}}}}}


def ai_editor(cfg, http, new, steps):
    """One call per digest to the stronger model: which of the new stories are one event, and the summary.
    It sees the whole record of each story, not a one-line label, and it cannot change a score."""
    acfg = cfg.get("ai", {}) or {}
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key or acfg.get("enabled", True) is False or not (new or steps):
        return {}

    def row(i, s, tag):
        head, meta, _ = disp(s, 200)
        v = s.get("v") or {}
        keyp = " | ".join(str(x) for x in (v.get("who"), v.get("act"), v.get("obj"), v.get("amount")) if x)
        raw = cut(id_clean(s["text"]), 160) if s.get("line") else ""
        return (f"{tag}{i} | score {pick_score(cfg, s):.0f} | {when_str(cfg, s['first'])} | {head}" + (f" | key: {keyp}" if keyp else "")
                + (f" | {s.get('sources', 1)} sources: {meta}" if meta else "") + (f" | headline: {raw}" if raw else "")
                + (f" | why: {s['why']}" if s.get("why") else ""))
    user = ("NEW\n" + ("\n".join(row(i, s, "n") for i, s in enumerate(new, 1)) or "(none)")
            + "\n\nDEVELOPING\n" + ("\n".join(row(i, s, "d") for i, s in enumerate(steps, 1)) or "(none)"))
    try:
        d = ai_call_tool(http, key, acfg, EDITOR_SYSTEM, user, EDITOR_TOOL, max_tokens=6000, lists=("fold", "named"), model=big_model(cfg))
    except Exception as e:
        log(f"aieditor/{type(e).__name__}{getattr(getattr(e, 'response', None), 'status_code', '')}: {str(e)[:60] if isinstance(e, ValueError) else ''}")
        return {}
    txt = re.sub(r"\s+", " ", re.sub(r"\s*[—–]\s*", ", ", str(d.get("summary") or ""))).strip()
    if len(txt) > 520:
        kept = ""
        for sent in re.split(r"(?<=[.!?])\s+", txt):
            if len(kept) + len(sent) + 1 > 520:
                break
            kept += (" " if kept else "") + sent
        txt = kept or cut(txt, 520)
    folds = []
    for p in d.get("fold") or []:
        try:
            k, f = int(str(p.get("keep", "")).lstrip("n")), int(str(p.get("fold", "")).lstrip("n"))
        except ValueError:
            continue
        if k != f and 0 < k <= len(new) and 0 < f <= len(new):
            folds.append((k - 1, f - 1))
    named = []
    for x in d.get("named") or []:
        m = re.fullmatch(r"\s*([nd])\s*(\d+)\s*", str(x).lower())
        if m and 0 < int(m.group(2)) <= len(new if m.group(1) == "n" else steps) and (m.group(1), int(m.group(2)) - 1) not in named:
            named.append((m.group(1), int(m.group(2)) - 1))
    return {"summary": txt, "fold": folds, "named": named}


def may_push(state, s, t):
    """A story is pushed to the phone once. A new step in it may be pushed again, at most once in six hours."""
    rec = led_get(state, s.get("sid"))
    if rec is None:
        return True
    if (rec.get("quiet") and iso(t) < rec["quiet"]) or (rec.get("cap") is not None and rec["cap"] < 45):
        return False  # the reader called it a repeat, old or off his beat
    pushes = [x[0] for x in rec["told"] if x[1] in ("instant", "lead")]
    if s.get("step"):
        return not pushes or t - parse_iso(max(pushes)) >= dt.timedelta(hours=6)
    return not rec["told"]


def mark_told(state, s, t, channel):
    led_told(state, s.get("sid") or (s.get("_orig") or {}).get("sid"), t, channel, s.get("ai_score") or 0, disp(s, 120)[0])


def format_digest(cfg, state, http, t):
    dcfg = cfg.get("digest", {}) or {}
    tz = local_tz(cfg)
    lt = t.astimezone(tz)
    since = parse_iso(state["digest_at"]) if state.get("digest_at") else t - dt.timedelta(hours=4)
    d7 = dt.timedelta(days=dcfg.get("keep_days", 7))
    stories = [s for s in state.get("stories", []) if t - parse_iso(s["first"]) <= d7]
    # several casinos "losing all deposits" on the same day is our data feed, not news
    flow_days = {}
    for s in stories:
        if s["key"].startswith("flow:"):
            flow_days.setdefault(s["key"].rsplit(":", 1)[-1], []).append(s)
    outage = {d for d, v in flow_days.items() if len(v) >= cfg.get("chains", {}).get("deposit_outage_min", 3)}
    listed = [s for s in stories if digest_ok(cfg, s)
              and not (s["key"].startswith("flow:") and s["key"].rsplit(":", 1)[-1] in outage)]
    seen, uniq, heads = set(), [], []
    for s in sorted(listed, key=lambda s: (not s.get("shown"), -score(cfg, s))):  # a story already shown stays the entry
        k = re.sub(r"\W+", " ", disp(s, 200)[0].lower()).strip()
        if k in seen:
            continue
        seen.add(k)
        if s["check"] in ("news", "outlets", "telegram", "forum", "x") and (s.get("facts") or {}).get("novelty") != "follow_up":
            # twenty outlets on one event are one line: the best one, with the others as its sources
            h = head_stems(s.get("line") or s["text"])
            twin = next((u for u, hu in heads if same_headline(h, hu)), None)
            if twin is not None:
                src = src_of(s["text"])
                if src and src not in twin.setdefault("also", []) and src != src_of(twin["text"]):
                    twin["also"].append(src)
                continue
            heads.append((s, h))
        uniq.append(s)
    per_brand = dcfg.get("max_per_brand", 3)
    low_cap = (cfg.get("news", {}) or {}).get("low_trust_max_score", 65)
    unsure_cap = (cfg.get("news", {}) or {}).get("date_unsure_max_score", 69)
    floor = dcfg.get("min_score", 40)
    for u in uniq:
        if u.get("date_unsure") and outlets(u) >= 3:
            date_confirm(u, "sources", low_cap)  # the outlets merged into it just now settle its date
        cap = fg_mark(state, u)  # our own headlines change every day: checked again at every digest
        if cap is not None and (u.get("ai_score") or 0) > cap:
            u["ai_score"] = cap
    slugs = fg_index(cfg, http, state, t)
    rank = lambda s: min(pick_score(cfg, s), story_cap(s, low_cap, unsure_cap))
    # Every story is listed in one digest, the first after it was found. What was listed before is not
    # listed again (a strong story used to stand in up to 28 digests); a new step in it is, once, as a step.
    new_h = dt.timedelta(hours=dcfg.get("new_hours", 24))
    if state.get("once_v") != 1:
        # The change-over: stories scored by the old rules were listed in earlier digests (up to 28 times) and
        # are not listed again as new.
        state["once_v"] = 1
        for s in state.get("stories", []):
            if s.get("rubric") != RUBRIC:
                s.setdefault("shown", s["first"])
            for f in ("dscore", "dwhy", "ddup", "dfix", "dfixwhy", "dfix_fg", "dfix_r", "dfixstory", "dfacts"):
                s.pop(f, None)
    in_digest = lambda s: any(x[1] == "digest" for x in (led_get(state, s.get("sid")) or {}).get("told", []))
    fresh = [s for s in uniq if t - parse_iso(s["first"]) <= new_h and not s.get("shown") and rank(s) >= floor
             and not (s.get("fg_dup") and (s.get("ai_score") or 0) < floor)]
    marks = []  # (story, told): written at the very end, when the text exists. Written earlier, a digest that failed
    #             half-way left its stories marked as shown and the next try had nothing to say.
    steps, by_step = [], {}
    for s in sorted([s for s in fresh if s.get("step") and rank(s) >= dcfg.get("step_min_score", 55)], key=lambda s: -rank(s)):
        sid = s.get("sid")
        if sid and sid in by_step:  # several new steps in one story: one line (the strongest), the others its sources
            src = src_of(s["text"])
            if src and src not in by_step[sid].setdefault("also", []) and src != src_of(by_step[sid]["text"]):
                by_step[sid]["also"].append(src)
            marks.append((s, False))
            continue
        if sid:
            by_step[sid] = s
        steps.append(s)
    new, by_sid = [], {}
    for s in sorted([x for x in fresh if not x.get("step")], key=lambda s: (-rank(s), s["first"])):
        sid = s.get("sid")
        if sid and (sid in by_sid or in_digest(s)):
            if sid in by_sid:  # two stored reports of one story: one line, the other is its source
                src = src_of(s["text"])
                if src and src not in by_sid[sid].setdefault("also", []) and src != src_of(by_sid[sid]["text"]):
                    by_sid[sid]["also"].append(src)
            marks.append((s, False))
            continue
        if sid:
            by_sid[sid] = s
        new.append(s)
    new = fold_brands(cfg, sorted(merge_same_wallet(new), key=lambda s: -rank(s)), per_brand)
    pool = new[:dcfg.get("rank_pool", 30)]
    step_pool = steps[:8]
    edit = stage("editor", ai_editor, cfg, http, pool, step_pool) or {}
    gone, into = set(), {}
    for k, f in edit.get("fold", []):
        keep_s, fold_s = pool[k], pool[f]
        if id(fold_s) in gone or id(keep_s) in gone or keep_s["check"] in HARD_CHECKS or fold_s["check"] in HARD_CHECKS:
            continue
        if rank(fold_s) > rank(keep_s):
            keep_s, fold_s = fold_s, keep_s  # the entry is the higher-scored of the two, whichever line the editor liked
        gone.add(id(fold_s))
        into[id(fold_s)] = keep_s
        src = src_of(fold_s["text"])
        if src and src not in keep_s.setdefault("also", []) and src != src_of(keep_s["text"]):
            keep_s["also"].append(src)
        marks.append((fold_s, True))
    recent = [s for s in new if id(s) not in gone]
    n48, n7 = dcfg.get("max_recent", 8), dcfg.get("max_steps", 5)
    # What the summary names is in the list under it. Many stories share a score, the list holds eight of
    # them, and the summary used to lead with one of the others: the reader could not find it.
    pin = {}
    for kind, i in edit.get("named") or []:
        s = pool[i] if kind == "n" else step_pool[i]
        s = into.get(id(s), s)
        pin.setdefault(id(s), len(pin))
    recent.sort(key=lambda s: (-rank(s), pin.get(id(s), len(pin))))
    steps.sort(key=lambda s: (-rank(s), pin.get(id(s), len(pin))))
    # a register that changes many small licences on one day is one or two lines, not a page of them
    reg_n, reg_more, slim = 0, 0, []
    for s in recent:
        if s["check"] == "register" and not known_site(cfg, s["text"]) and id(s) not in pin:
            reg_n += 1
            if reg_n > dcfg.get("max_register_lines", 2):
                reg_more += 1
                continue
        slim.append(s)
    recent = slim
    low = [s for s in recent[n48:] if id(s) in pin]  # named in the summary and scored under the eighth line: listed after it
    recent = recent[:n48] + low + [s for s in recent[n48:] if id(s) not in pin]
    n48 += len(low)
    low = [s for s in steps[n7:] if id(s) in pin]
    steps[:] = steps[:n7] + low + [s for s in steps[n7:] if id(s) not in pin]
    n7 += len(low)
    week = steps  # the name the footer below still uses: the steps listed under "Developing"
    for s in recent[:n48] + week[:n7]:
        marks.append((s, True))
    if week[:n7]:
        for s in week[:n7]:
            s["follows"] = True
    if edit.get("summary") and not pin and (len(recent) > n48 or len(week) > n7):
        # the editor named nothing and more stories exist than the list holds: its summary may lead with one
        # that is not listed, so the summary is written again from the listed stories alone
        edit = {k: v for k, v in edit.items() if k != "summary"}
    summary = edit.get("summary") or (ai_digest_summary(cfg, http, recent[:n48], week[:n7]) if (recent or week) and "summary" not in edit else "")
    if not (recent or week):
        summary = "Quiet window: nothing new cleared the bar."

    blocks = [f"🛰 <b>FairGambling radar</b> · {lt:%a} {lt.day} {lt:%b, %H:%M}" + (f"\n\n📝 <b>Summary</b>\n{esc(summary)}" if summary else "")]
    if recent:
        blocks.append(f"━━━━━━━━━━━━━━━━━━\n🆕 <b>NEW SINCE THE LAST DIGEST</b>\n<i>Each story is listed once. Ranked by relevance to FairGambling: 🔴 80+ write it · 🟠 60+ strong · 🟡 40+ worth a look</i>\n\n"
                      + "\n\n".join(digest_item(cfg, s, slugs, rank=i) for i, s in enumerate(recent[:n48], 1)))
    else:
        blocks.append("━━━━━━━━━━━━━━━━━━\n🆕 <b>NEW SINCE THE LAST DIGEST</b>\nNothing new that clears the bar.")
    if week:
        blocks.append("━━━━━━━━━━━━━━━━━━\n🔄 <b>DEVELOPING</b>\n<i>New steps in stories you already have.</i>\n\n"
                      + "\n\n".join(digest_item(cfg, s, slugs, rank=i) for i, s in enumerate(week[:n7], 1)))
    if 6 <= lt.hour < 11:
        # once a day, in the morning: the strongest stories of the last day by title, for a reader who missed a digest
        listed = {id(x.get("_orig", x)) for x in recent[:n48] + week[:n7]}
        board = sorted([s for s in uniq if s.get("shown") and id(s) not in listed and not s.get("step") and rank(s) >= 70
                        and t - parse_iso(s["first"]) <= dt.timedelta(hours=30) and s["shown"] < iso(t)], key=lambda s: -rank(s))
        seen_sid, lines = set(), []
        for s in board:
            if s.get("sid") in seen_sid:
                continue
            seen_sid.add(s.get("sid") or id(s))
            head, _, link = disp(s, 110)
            lines.append(f"• <b>{rank(s):.0f}</b> {esc(head)}" + (f' <a href="{esc(link)}">↗</a>' if link else ""))
            if len(lines) >= 5:
                break
        if lines:
            blocks.append("━━━━━━━━━━━━━━━━━━\n📌 <b>STILL ON THE BOARD</b>\n<i>Sent in the last day, listed here once more by title.</i>\n\n" + "\n".join(lines))

    # footer: one line of counts for everything routine since the last digest, plus any warnings
    win = [s for s in state.get("stories", []) if parse_iso(s["first"]) > since]
    c = {
        "small sites down": sum(1 for s in win if s["key"].startswith(("site:", "lic:")) and not known_site(cfg, s["text"])),
        "back online": sum(1 for s in win if s["key"].startswith("back:")),
        "routine wallet moves": sum(1 for s in win if s["key"].startswith("out:") and not instant_worthy(cfg, s)),
        "USDT/USDC freezes": sum(1 for s in win if s["key"].startswith(("fz:", "prop:"))),
        "filtered as off-topic": sum(1 for s in win if s.get("ai_keep") in ("drop", "report", "dup") or s.get("minor")),
    }
    more = max(0, len(recent) - n48)
    if more:
        c["lower-ranked stories"] = more
    if reg_more:
        c["more licence register changes"] = reg_more
    foot = " · ".join(f"{v} {k}" for k, v in c.items() if v)
    warn = []
    for s in win:
        if s["key"].startswith("feed:"):
            warn.append(cut(plain(s["text"]), 160))
        elif s["key"].startswith("cluster:"):
            n = re.search(r"(\d+) casino sites", s["text"])
            warn.append(f"{n.group(1) if n else 'Many'} sites went down at once, probably our network, not the casinos")
    for d in sorted(outage):
        if any(t - parse_iso(x["first"]) <= dt.timedelta(hours=12) for x in flow_days[d]):
            warn.append(f"Deposit data came back empty for {len(flow_days[d])} casino wallets on {d}: "
                        f"probably our data source, not the casinos")
    for ch, g in sorted((state.get("chain_gaps") or {}).items()):
        if parse_iso(g["at"]) > since:
            warn.append(f"Chain watcher ({ch}) had fallen {g['blocks']:,} blocks behind and resumed at the latest blocks; transfers in that gap were not read")
    if state.get("ai_budget"):
        warn.append(f"The AI budget for this month is used up: only big names are being read ({state['ai_budget'].get('skipped', 0)} other items were not read). "
                    "Raise ai.monthly_budget_usd to read everything again")
    if state.get("ai_error"):
        q = len(state.get("ai_queue", []))
        warn.append(f"AI check failing ({state['ai_error']})" + (f", {q} items waiting" if q else ""))
    warn += health_lines(state, t)
    acfg = cfg.get("ai", {}) or {}
    if os.environ.get("ANTHROPIC_API_KEY"):
        foot += (" · " if foot else "") + f"AI this month ${ai_month_spend(state) + ai_run_cost(acfg):.2f} of ${float(acfg.get('monthly_budget_usd', 15)):.0f}"
    tail = (f"<i>Since {when_str(cfg, iso(since))}: {esc(foot)}</i>" if foot else "")
    if warn:
        tail += ("\n" if tail else "") + "\n".join(f"⚠️ {esc(w)}" for w in dict.fromkeys(warn))
    if tail:
        blocks.append("━━━━━━━━━━━━━━━━━━\n" + tail)
    text = "\n\n".join(blocks)
    state["digest_toks"] = [fb_open(state, s, t, "digest", i) for i, s in enumerate(recent[:n48], 1)]
    for s, told in marks:  # the text exists: only now is anything marked as shown or told
        s["shown"] = iso(t)
        if told:
            mark_told(state, s, t, "digest")
    write_back(new + steps)
    print(f"digest: {min(len(recent), n48)} new, {min(len(week), n7)} steps, summary {'ok' if summary and not summary.startswith('⚠') else 'missing'}")
    return text


# ---------------------------------------------------------------- slack
def to_slack(text):
    """Telegram HTML -> Slack mrkdwn. Escaped &amp; &lt; &gt; are what Slack expects too."""
    out = re.sub(r'<a href="([^"]+)">(.*?)</a>', lambda m: f"<{m.group(1)}|{m.group(2)}>", text, flags=re.S)
    out = re.sub(r"</?b>", "*", out)
    out = re.sub(r"</?i>", "_", out)
    out = re.sub(r"</?code>", "`", out)
    return out


def send_slack(http, text, cfg=None):
    url = os.environ.get("SLACK_WEBHOOK_URL")
    if not url:
        return
    for c in split_message(to_slack(text), 3500):
        for attempt in range(2):
            try:
                r = http.post(url, json={"text": c, "unfurl_links": False, "unfurl_media": False})
                if getattr(r, "status_code", 200) == 429:
                    time.sleep(int(r.headers.get("Retry-After", "2") or 2))
                    continue
                break
            except Exception as e:
                log(f"slack: {type(e).__name__}")
                time.sleep(2)
        time.sleep(1.1)


STAGE_FAILS = []


def where(e):
    """Where an error happened, as file line numbers only (the log is public: never the message, which can quote data)."""
    import traceback
    frames = [f for f in traceback.extract_tb(e.__traceback__) if f.filename.endswith("radar.py")][-3:]
    return type(e).__name__ + " at " + " < ".join(f"{f.name}:{f.lineno}" for f in reversed(frames))


def stage(name, fn, *a, **kw):
    """One step of the delivery. A step that fails is logged and skipped; the cycle goes on and the state is
    saved, so one bad answer or one odd story can never stop the radar."""
    try:
        return fn(*a, **kw)
    except Exception as e:
        STAGE_FAILS.append(name)
        ERRORS[f"stage:{name}"] = ERRORS.get(f"stage:{name}", 0) + 1
        print(f"stage {name} failed: {where(e)}")
        return None


def deliver(cfg, state, http, alerts, t, dry):
    """Every run (10 min): judge new items, store them as stories, and send an instant alert only for
    real breaking news (a drain, a hack, a seizure, a top-scored police or regulator story).
    At the digest hours (default 08, 12, 16, 20 local): one digest with an AI summary, the last 48 hours
    and the still-developing stories of the week, each with its date. Everything goes to Telegram,
    and to Slack when SLACK_WEBHOOK_URL is set."""
    tcfg = cfg.get("telegram", {})
    dcfg = cfg.get("digest", {}) or {}
    MUTE[:] = [str(x).lower() for x in dcfg.get("mute", []) if str(x).strip()]
    del STAGE_FAILS[:]
    back = [] if dry else (stage("feedback", fb_read, cfg, state, http, t) or [])  # what the reader tapped or wrote since the last cycle
    if state.get("fit_v") != 1:
        # One-time repair. On 23 Dec 2026 from 16:00 UTC the AI's verdicts were hung on the wrong stories
        # (an obituary carried a wallet alert's summary and score). Every verdict from that window, and any
        # older one that is plainly about another item, is cleared; real news stories are judged again.
        state["fit_v"] = 1
        n_clear = n_again = 0
        for s in state.get("stories", []):
            if not s.get("line"):
                continue
            wrong = not verdict_fits(s["text"], f"{s['line']} {(s.get('facts') or {}).get('story') or ''}")
            if not (wrong or s["first"] >= "2026-12-23T16:00:00Z"):
                continue
            for f in ("line", "why", "summary", "details", "facts", "topic", "dfix", "dscore", "dfixwhy", "dfixstory", "dfix_fg", "dfix_r",
                      "shown", "lead", "instant", "ai_keep", "ai_score", "rubric", "backfilled", "analysis", "low_trust", "date_unsure"):
                s.pop(f, None)
            n_clear += 1
            s["urgent"] = False
            if s["check"] in HARD_CHECKS:
                s["minor"] = False
            elif classify(cfg, {"check": s["check"], "key": s["key"], "text": s["text"], "level": s.get("level", LOW)}) == "major":
                s["minor"] = False  # judged again below, a batch per cycle
                n_again += 1
            else:
                s["minor"], s["ai_keep"], s["ai_score"] = True, "drop", 0
        state["rejudge"] = n_again
        print(f"repair: {n_clear} verdicts cleared, {n_again} stories to judge again")
    sent = Seen(state.get("sent", []))
    fresh = []
    for a in alerts:
        if a.key not in sent:
            sent.add(a.key)
            fresh.append({"key": a.key, "check": a.check, "level": a.level, "text": a.text,
                          "urgent": False, "t": iso(t)})
    state["sent"] = sent.tail(tcfg.get("sent_max", 200000))
    if not dry or tcfg.get("translate_in_dry", False):
        stage("translate", translate_items, http, state, fresh, tcfg.get("translate_per_run", 120))
    queued = state.get("ai_queue", [])  # items the AI could not judge last run
    batch = queued + fresh
    for it in batch:
        it["minor"] = classify(cfg, it) == "minor"
        it["urgent"] = not it["minor"] and is_urgent(cfg, Alert(it["level"], it["check"], it["key"], it["text"]))
        it.pop("ai_pending", None)
    OWN["cfg"] = cfg
    stage("own", own_board, cfg, state, t)  # what the radar measured itself, per brand, for the judge and the alerts
    if ai_on():
        stage("ledger", led_boot, state, t)
        stage("known", led_known, state, os.path.dirname(os.path.abspath(__file__)), t)
        stage("fg_index", fg_index, cfg, http, state, t)  # our own articles are stories the reader knows (cached 3h)
        stage("fg_pages", fg_describe, http, state, t)
        stage("prefold", prefold, state, batch, t)
    if stage("judge", ai_review, cfg, http, batch, state) is None and "judge" in STAGE_FAILS:
        for it in batch:  # the judging step itself broke: everything it should have judged waits for the next cycle
            if not it.get("ai_keep") and not it.get("minor") and it["check"] not in HARD_CHECKS:
                it["ai_pending"] = it.get("ai_pending", 0) + 1
    stage("subjects", settle_subjects, state, batch, t)  # one event, one subject: a stray "gambling operator" verdict on crypto news
    stage("caps", apply_caps, cfg, batch, state)
    if ai_on():
        stage("dates", check_dates, cfg, http, batch, t, state)
        # stored stories that never got a date verdict (a busy cycle) are checked now, best score first,
        # so nothing reaches a digest unchecked
        h48 = dt.timedelta(hours=dcfg.get("recent_hours", 48))
        pending = [s for s in state.get("stories", []) if s["check"] in ("news", "outlets")
                   and s.get("pub_checked") in (None, "skipped") and (s.get("ai_score") or 0) >= 60
                   and t - parse_iso(s["first"]) <= h48 and visible(s)]
        if pending and time.time() < DEADLINE[0] - 45:
            stage("dates_pending", check_dates, cfg, http, pending, t, state, recheck=True, limit=8)
    if ai_on() and state.get("rejudge") and time.time() < DEADLINE[0] - 40:
        # the repaired stories, newest first, a batch per cycle; the pass ends by itself: every story is
        # tried at most twice, and a batch that judges nothing ends it too (the next digest picks up the rest)
        before = len(backfill_todo(cfg, state, t))
        left = stage("rejudge", ai_backfill, cfg, http, state, t, limit=80)
        if left and left < before:
            state["rejudge"] = left
        else:
            state.pop("rejudge", None)
    hold = []
    if ai_on():
        for it in batch:
            if "ai_pending" not in it or it["check"] in HARD_CHECKS:
                continue
            if state.get("ai_error") == NO_CREDIT and t - parse_iso(it.setdefault("held", iso(t))) < dt.timedelta(hours=24):
                hold.append(it)  # the account is out of credit: news waits for it (a day at most) instead of going out unjudged
            elif it.get("ai_pending", 0) <= 0 and t - parse_iso(it.setdefault("held", iso(t))) < dt.timedelta(hours=dcfg.get("ai_wait_hours", 2)):
                hold.append(it)  # it only waited for its turn (over the per-run limit, or the cycle ran out of time): not a failed try
            elif it.get("tries", 0) + 1 >= dcfg.get("ai_max_tries", 3):
                it["ai_failed"] = True  # give up: rule-based result, still filtered
            else:
                it["tries"] = it.get("tries", 0) + 1
                hold.append(it)
    ready = [it for it in batch if it not in hold]
    q_max = dcfg.get("ai_queue_max", 1500)
    if len(hold) > q_max:
        # The list is full (a day without credit, a burst after downtime). The least important items leave it, and
        # they are forgotten as "seen" too, so that they are found again while their feed still lists them. They used
        # to stay marked as seen: gone for good without a word.
        hold.sort(key=lambda it: (bool(it.get("big")), bool(it.get("urgent"))))
        lost, hold = hold[:len(hold) - q_max], hold[len(hold) - q_max:]
        gone = {it["key"] for it in lost}
        state["sent"] = [k for k in state["sent"] if k not in gone]
        state["ai_dropped"] = state.get("ai_dropped", 0) + len(lost)
        log(f"ai queue full: {len(lost)} items put back to be found again")
    state["ai_queue"] = hold
    state.pop("inbox", None)  # an old copy of every item, never read again: 3 MB less to save each cycle
    new_stories = add_to_stories(state, ready, t, keep_hours=max(dcfg.get("memory_days", 14), dcfg.get("keep_days", 7)) * 24,
                                 low_cap=(cfg.get("news", {}) or {}).get("low_trust_max_score", 65))
    new_stories = [s for s in new_stories if s.get("link") != "same_report"]  # one more report of a known story is never told
    if ai_on():
        stage("merge", led_consolidate, cfg, http, state, t)
    stage("ledger_prune", led_prune, state, t)
    out = list(back)  # (text, kind, silent) or (text, kind, silent, {"markup": buttons, "toks": their codes})
    # A story can become ready after the cycle that found it: its date is confirmed a few minutes later, or a
    # proper outlet picks up what a small site had first. Stories of the last hours that were never sent in
    # any form are therefore looked at again, next to the new ones. (Only stories found after this rule came in.)
    ripe_from = state.setdefault("ripe_from", iso(t))
    ripe_h = dt.timedelta(hours=dcfg.get("ripe_hours", 6))
    new_ids = {id(x) for x in new_stories}
    ripe = [x for x in state.get("stories", []) if id(x) not in new_ids and x["first"] >= ripe_from and t - parse_iso(x["first"]) <= ripe_h
            and x["check"] in ("news", "outlets", "telegram", "forum", "x", "pages", "register")
            and x.get("rubric") == RUBRIC  # never a story still carrying a score from older rules
            and not (x.get("lead") or x.get("instant") or x.get("shown")) and not x.get("old_article")]

    # instant alerts: breaking only, capped per day; the rest waits for the digest
    log_t = [x for x in state.get("instant_log", []) if t - parse_iso(x) < dt.timedelta(hours=24)]
    cap = dcfg.get("max_instant_per_day", 8)
    if ai_on() and (cfg.get("ai", {}) or {}).get("gate", True):
        for s in new_stories + ripe:  # a news story about to ring is checked once more, by the stronger model
            if s["check"] in NEWS_CHECKS and not s.get("gated") and s.get("v") and visible(s) and instant_worthy(cfg, s) \
                    and may_push(state, s, t) and time.time() < DEADLINE[0] - 30:
                stage("gate", ai_gate, cfg, http, state, s, t)
    breaking = [s for s in merge_same_wallet(new_stories) + ripe if visible(s) and instant_worthy(cfg, s) and may_push(state, s, t)
                and (s.get("gated") or not s.get("v") or s["check"] not in NEWS_CHECKS)]
    for s in sorted(breaking, key=lambda s: -score(cfg, s)):
        if len(log_t) >= cap:
            break
        s["instant"] = True
        mark_told(state, s, t, "instant")
        for orig in new_stories:
            if orig["key"] == s["key"]:
                orig["instant"] = True
        ripe = [x for x in ripe if x is not s]
        log_t.append(iso(t))
        tok = fb_open(state, s, t, "instant")
        out.append((format_urgent(cfg, s, t), "instant", False, {"markup": fb_keys(tok), "toks": [tok]}))
    state["instant_log"] = log_t

    # leads: strong new stories that are not breaking go out right away in one quiet message,
    # instead of waiting up to four hours for the next digest
    lead_min = dcfg.get("lead_min_score", 70)
    slot = digest_due(cfg, state, t)
    manual = os.environ.get("RADAR_FORCE_DIGEST") == "1"  # "Run workflow" clicked on GitHub
    if lead_min and not (slot or manual):  # with a digest in the same run the stories are in it anyway
        lead_log = [x for x in state.get("lead_log", []) if t - parse_iso(x) < dt.timedelta(hours=24)]
        told = [head_stems(x["text"]) for x in state.get("stories", [])
                if (x.get("lead") or x.get("instant") or x.get("shown")) and t - parse_iso(x["first"]) < dt.timedelta(days=5)]
        told += [head_stems(x["line"]) for x in state.get("stories", [])
                 if x.get("line") and (x.get("lead") or x.get("instant") or x.get("shown")) and t - parse_iso(x["first"]) < dt.timedelta(days=5)]
        fresh_fact = lambda s: (s.get("facts") or {}).get("novelty") in ("new", "follow_up") and not s.get("analysis") \
            and not s.get("low_trust") and not s.get("fg_dup") \
            and not (s["check"] in ("news", "outlets") and s.get("pub_checked") in (None, "skipped")) \
            and not any(same_headline(head_stems(s["text"]), h) or (s.get("line") and same_headline(head_stems(s["line"]), h)) for h in told)
        leads = [s for s in new_stories + ripe if not s.get("instant") and visible(s) and digest_ok(cfg, s) and fresh_fact(s) and may_push(state, s, t)
                 and (s.get("ai_score") or 0) >= lead_min and not s.get("old_article") and not s.get("date_unsure")
                 and s["check"] in ("news", "outlets", "telegram", "forum", "x", "pages", "register")]
        leads = sorted(leads, key=lambda s: -(s.get("ai_score") or 0))[:max(0, dcfg.get("max_leads_per_day", 12) - len(lead_log))][:4]
        if leads:
            slugs = (state.get("fg_index") or {}).get("slugs") or []
            picked = []
            for s in leads:  # two outlets on one event in the same minute are one lead
                if any(same_headline(head_stems(s["text"]), head_stems(p["text"])) for p in picked):
                    s["lead"] = True
                    continue
                picked.append(s)
            leads = picked
            for s in leads:  # one message per lead: each carries its own buttons
                s["lead"] = True
                lead_log.append(iso(t))
                mark_told(state, s, t, "lead")
                tok = fb_open(state, s, t, "lead")
                out.append(("📡 <b>New lead</b>\n\n" + digest_item(cfg, s, slugs), "lead", True, {"markup": fb_keys(tok), "toks": [tok]}))
        state["lead_log"] = lead_log

    if slot or manual:
        stage("backfill", ai_backfill, cfg, http, state, t)
        if ai_on():
            # stories stored before their date could be confirmed get one more check before they are ranked
            h48 = dt.timedelta(hours=dcfg.get("recent_hours", 48))
            again = [s for s in state.get("stories", []) if t - parse_iso(s["first"]) <= h48 and visible(s)]
            if time.time() < DEADLINE[0] - 40:
                stage("dates_digest", check_dates, cfg, http, again, t, state, recheck=True, limit=12)
            ucap = min((cfg.get("news", {}) or {}).get("date_unsure_max_score", 69), dcfg.get("instant_min_score", 85) - 1)
            for s in again:
                if s["check"] in ("news", "outlets") and s.get("pub_checked") in (None, "skipped") and (s.get("ai_score") or 0) >= 60:
                    if outlets(s) >= 3:
                        date_confirm(s, "sources", (cfg.get("news", {}) or {}).get("low_trust_max_score", 65))
                    else:
                        mark_unsure(s, ucap)  # still no verdict: listed with the warning, never as a top story
        text = stage("digest", format_digest, cfg, state, http, t)
        if text:
            empty = "Nothing new that clears the bar" in text and "DEVELOPING" not in text and "⚠️" not in text
            toks = state.pop("digest_toks", [])
            out.append((text, "digest", dcfg.get("silent", False) or empty,  # a digest with nothing in it makes no sound
                        {"markup": fb_digest_keys(toks), "toks": toks}))
            if slot:  # a manual digest does not use up the scheduled one
                state["digest_slot"] = slot
                state["digest_at"] = iso(t)
        # a digest that could not be built is tried again on the next cycle (the slot stays open for 3 hours)

    # optional old-style report (report_every_hours > 0), Telegram only: includes what the AI dropped
    if tcfg.get("report_every_hours", 0):
        # report every N hours: all stories in the window, merged, urgent first
        every = dt.timedelta(hours=tcfg.get("report_every_hours", 5))
        last = state.get("report_at")
        if not last:
            state["report_at"] = iso(t - dt.timedelta(seconds=1))
        elif t - parse_iso(last) >= every:
            window = [s for s in state.get("stories", []) if parse_iso(s["last"]) > parse_iso(last)]
            state["report_at"] = iso(t)
            n_urg = sum(1 for s in window if s["urgent"])
            window_major = [s for s in window if not s.get("minor")]
            meta = state.get("sites_meta", {})
            head = (f"📚 <b>{tcfg.get('report_every_hours', 5)}-hour report</b> · {(parse_iso(last) + dt.timedelta(seconds=1)).astimezone(local_tz(cfg)):%d %b %H:%M}–{t.astimezone(local_tz(cfg)):%H:%M}\n"
                    f"{len(window_major)} stories, {n_urg} urgent\n"
                    f"<i>{meta.get('known', 0)} sites · {len(state.get('wallets', {})) + len(state.get('discovered_wallets', {}))} wallets · "
                    f"{state.get('outlets_meta', {}).get('feeds', 0)} outlet feeds · "
                    f"{len(state.get('registers', {}).get('anjouan') or {})}+{len(state.get('registers', {}).get('curacao') or {})} licences</i>")
            health = health_lines(state, t)
            if health:
                head += "\n⚠️ <b>Not working:</b> " + esc("; ".join(health))
            urg = [s for s in window if s["urgent"] and still_urgent(cfg, s)]
            rest_w = [s for s in window if s not in urg and not s.get("minor")]
            minor_w = [s for s in window if s not in urg and s.get("minor") and s.get("ai_keep") != "drop"
                       and not NON_LATIN.search(disp(s)[0])]
            parts = []
            if urg:
                parts.append(f"🚨 <b>URGENT</b> ({len(urg)})\n" + "\n".join(
                    "• " + esc(disp(s)[0]) + (f' <a href="{esc(disp(s)[2])}">↗</a>' if disp(s)[2] else "")
                    for s in urg[:40]))
            if rest_w:
                parts.append(format_group_list(cfg, rest_w, tcfg.get("report_items_per_type", 30)))
            if minor_w:
                parts.append(f"🔎 <b>Also seen, probably not relevant</b> ({len(minor_w)})\n\n"
                             + "\n".join("• " + esc(disp(s, 110)[0]) for s in minor_w[:tcfg.get("report_minor_items", 15)])
                             + (f"\n<i>+{len(minor_w) - tcfg.get('report_minor_items', 15)} more</i>" if len(minor_w) > tcfg.get("report_minor_items", 15) else ""))
            dropped = [s for s in window if s.get("ai_keep") == "drop"]
            if dropped:
                parts.append(f"🗑 <b>Filtered out by the AI</b> ({len(dropped)}), check now and then that nothing good is here\n"
                             + "\n".join("• " + esc(disp(s, 90)[0]) + (f" <i>({esc(s['why'])})</i>" if s.get("why") else "")
                                          for s in dropped[:20]))
            body = "\n\n".join(parts) if parts else "Nothing new in this window."
            out.append((head + "\n\n" + body, "report", False))

    if state.get("ai_error") == NO_CREDIT and ai_on():
        told = state.get("credit_told")
        if not told or t - parse_iso(told) >= dt.timedelta(hours=12):
            state["credit_told"] = iso(t)
            out.append(("⚠️ <b>The AI has stopped: the Anthropic API account has no credit left</b>\nAdd credit at console.anthropic.com "
                        "(Plans &amp; Billing); the radar picks up by itself within five minutes. Until then news, forum and social items "
                        f"wait unjudged ({len(state.get('ai_queue', []))} waiting now, a day at most) and nothing from them is sent. On-chain, site, "
                        "licence and register alerts keep working.", "notice", False))
    elif state.get("credit_told") and not state.get("ai_error"):
        state.pop("credit_told")
    if STAGE_FAILS:
        tr = state.setdefault("trouble", {})
        tr["n"] = tr.get("n", 0) + 1
        if tr["n"] >= 3 and (not tr.get("told") or t - parse_iso(tr["told"]) >= dt.timedelta(hours=6)):
            tr["told"] = iso(t)
            out.append(("⚠️ <b>Radar needs a look</b>\nA step of the radar failed in " + str(tr["n"]) + " cycles in a row ("
                        + esc(", ".join(dict.fromkeys(STAGE_FAILS))) + "). The other steps keep running; details are in the run log.",
                        "notice", True))
    elif state.get("trouble"):
        state["trouble"]["n"] = 0
    cost = ai_book_spend(cfg, state)
    print(f"ai: {len(batch)} items in, run cost ${cost:.4f}, month ${ai_month_spend(state):.2f}"
          + (f", folded {sum(1 for it in batch if it.get('folded'))}" if any(it.get("folded") for it in batch) else "")
          + ("".join(f", {k} {v}" for k, v in sorted(JUDGE_STATS.items())) if JUDGE_STATS else ""))
    # A message Telegram would not take (it was down, or refused us for a minute) is kept and sent first on the next
    # cycle. The stories in it are already marked as told, so without this they were never sent at all.
    local = t.astimezone(local_tz(cfg))
    if state.pop("score_ask", None) or (slot and local.weekday() == 0 and state.get("score_week") != f"{local:%G-%V}"):
        state["score_week"] = f"{local:%G-%V}"  # every Monday with the first digest, or when the reader writes /score
        out.append((fb_scorecard(cfg, state, t), "notice", True))
    waiting = [] if dry else [(m["text"], m["kind"], m["silent"], m.get("tries", 0), m.get("extra") or {}) for m in state.pop("outbox", [])]
    for text, kind, silent, tries, extra in waiting + [(o[0], o[1], o[2], 0, (o[3] if len(o) > 3 else None) or {}) for o in out]:
        if dry:
            print(text + "\n")
            continue
        topic_name = {"instant": "urgent", "digest": "updates", "lead": "updates", "report": "reports", "notice": "updates"}.get(kind, kind)
        mids = []
        ok = send_telegram(http, text, cfg, topic_name, silent, **({"markup": extra["markup"], "sink": mids} if extra.get("markup") else {}))
        for tok in extra.get("toks") or []:
            if tok in (state.get("fb_open") or {}):
                state["fb_open"][tok]["mids"] = mids  # a reply in words to this message is about these stories
        if ok is False and tries < 6 and kind in ("instant", "lead", "digest"):
            state.setdefault("outbox", []).append({"text": text, "kind": kind, "silent": silent, "tries": tries + 1, "extra": extra})
            state["outbox"] = state["outbox"][-20:]
            continue
        if kind in ((cfg.get("slack", {}) or {}).get("send") or ["instant", "lead", "digest"]):
            send_slack(http, text, cfg)
    return fresh


def _fernet():
    """State is encrypted when RADAR_STATE_KEY is set, so a copy of the cache is
    unreadable without the secret."""
    key = os.environ.get("RADAR_STATE_KEY")
    if not key:
        return None
    import base64
    from cryptography.fernet import Fernet
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()))


def load_state(path):
    if not os.path.exists(path):
        return {}
    try:
        raw = open(path, "rb").read()
        f = _fernet()
        if f and not raw.lstrip().startswith(b"{"):
            raw = f.decrypt(raw)
        return json.loads(raw)
    except Exception:
        log("state unreadable, starting fresh")
        return {}


def selftest(cfg, state, http, n=40):
    """Consistency check for the ranking: the same stories are scored twice from scratch.
    Prints counts only (the repo is public)."""
    import copy
    pool = [s for s in state.get("stories", []) if s["check"] in ("news", "outlets", "telegram", "forum", "x")][-n:]
    if not pool:
        print("selftest: no stories in state yet")
        return
    runs = []
    for _ in range(2):
        c = copy.deepcopy(pool)
        for s in c:
            for f in ("dscore", "dwhy", "ddup", "dfix", "dstory", "dfix_r"):
                s.pop(f, None)
        ai_rerank(cfg, http, state, c, None)
        runs.append(c)
    a, b = runs
    both = [(x.get("dscore"), y.get("dscore")) for x, y in zip(a, b) if x.get("dscore") is not None and y.get("dscore") is not None]
    if not both:
        print(f"selftest: AI returned nothing for {len(pool)} stories (errors: {ERRORS}, answer: {RERANK_STATS})")
        return
    same = sum(1 for x, y in both if x == y)
    near = sum(1 for x, y in both if abs(x - y) <= 5)
    worst = max(abs(x - y) for x, y in both)
    diff = {}
    for x, y in zip(a, b):
        for k in ("event", "subject", "scale", "novelty"):
            u, v = (x.get("dfacts") or {}).get(k), (y.get("dfacts") or {}).get(k)
            if u and v and u != v:
                diff[f"{k}:{min(u, v)}/{max(u, v)}"] = diff.get(f"{k}:{min(u, v)}/{max(u, v)}", 0) + 1
    print(f"selftest: answers that changed between the two passes: {diff}")
    print(f"selftest: {len(both)} stories scored twice | identical {same} ({100 * same // len(both)}%) | "
          f"within 5 points {near} ({100 * near // len(both)}%) | largest gap {worst} | of {len(pool)} | cost ${ai_run_cost(cfg.get('ai', {}) or {}):.4f}")


def save_state(path, state):
    raw = json.dumps(state, separators=(",", ":")).encode()
    f = _fernet()
    if f:
        raw = f.encrypt(raw)
    tmp = path + ".tmp"
    open(tmp, "wb").write(raw)
    os.replace(tmp, path)



# ---------------------------------------------------------------- solana
SOL_RPC = ["https://api.mainnet-beta.solana.com", "https://solana-rpc.publicnode.com"]
SOL_MINTS = {"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": ("USDC", 1.0), "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB": ("USDT", 1.0)}


def sol_rpc(http, method, params):
    last = None
    for u in SOL_RPC:
        try:
            r = http.post(u, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=15)
            j = r.json()
            if "error" in j:
                raise RuntimeError(str(j["error"])[:120])
            return j["result"]
        except Exception as e:
            last = e
    raise RuntimeError(f"solana {method}: {last}")


def sol_price(http):
    try:
        d = http.json("https://api.geckoterminal.com/api/v2/simple/networks/solana/token_price/So11111111111111111111111111111111111111112")
        return float(list(d["data"]["attributes"]["token_prices"].values())[0])
    except Exception:
        return 0.0


def sol_changes(tx, owner):
    """USD-free balance changes for `owner` in one parsed transaction:
    {asset: (delta, post_balance)} and, per asset, the account that gained the most."""
    meta = tx.get("meta") or {}
    keys = [k["pubkey"] if isinstance(k, dict) else k for k in tx["transaction"]["message"]["accountKeys"]]
    out, gainers = {}, {}
    if owner in keys:
        i = keys.index(owner)
        pre, post = meta["preBalances"][i], meta["postBalances"][i]
        out["SOL"] = ((post - pre) / 1e9, post / 1e9)
        best = max(((meta["postBalances"][j] - meta["preBalances"][j], keys[j]) for j in range(len(keys)) if keys[j] != owner), default=(0, None))
        if best[0] > 0:
            gainers["SOL"] = best[1]
    bal = {}
    for side in ("preTokenBalances", "postTokenBalances"):
        for b in meta.get(side) or []:
            mint = b.get("mint")
            if mint not in SOL_MINTS:
                continue
            amt = float((b.get("uiTokenAmount") or {}).get("uiAmount") or 0)
            k = (b.get("owner"), mint)
            bal.setdefault(k, [0.0, 0.0])[0 if side.startswith("pre") else 1] = amt
    for (own, mint), (pre, post) in bal.items():
        sym = SOL_MINTS[mint][0]
        if own == owner:
            out[sym] = (post - pre, post)
        elif post - pre > 0 and (sym not in gainers or post - pre > bal.get((gainers[sym], mint), [0, 0])[1] - bal.get((gainers[sym], mint), [0, 0])[0]):
            gainers[sym] = own
    return out, gainers


def check_solana(cfg, state, http, t, budget=None, base_dir="."):
    """Solana casino wallets and leads: big outflows (SOL, USDC, USDT), with the same hack
    signals as the EVM watcher: new receiver, share of balance, fan-in, follow the receiver."""
    scfg = cfg.get("solana", {})
    pinned, disc = load_wallets(cfg, state, base_dir)
    wallets = {w["address"]: (w["name"], w.get("kind", "hot"), float(w.get("min_usd") or 0))
               for w in pinned + disc if w["chain"] == "solana"}
    sus = state.setdefault("suspects", {})
    for key, v in list(sus.items()):
        if key.startswith("solana:") and key[7:] not in wallets:
            wallets[key[7:]] = (v["name"], "suspect", 10000.0)
    if not wallets:
        return []
    st = state.setdefault("solana", {"last": {}})
    first = not st["last"]
    px = {"SOL": None, "USDC": 1.0, "USDT": 1.0}
    min_usd = scfg.get("outflow_min_usd", cfg.get("chains", {}).get("outflow_min_usd", 250000))
    hist_all = state.setdefault("outhist", {})
    alerts, moves = [], []
    for addr in rotate(sorted(wallets), state.setdefault("cursors", {}), "solana", scfg.get("wallets_per_run", 60)):
        if budget and not budget.ok(6):
            break
        name, kind, wmin = wallets[addr]
        try:
            sigs = sol_rpc(http, "getSignaturesForAddress", [addr, {"limit": 25}])
        except Exception as e:
            log(f"solana {name}: {e}")
            continue
        last = st["last"].get(addr)
        new = []
        for x in sigs:
            if x["signature"] == last:
                break
            if not x.get("err"):
                new.append(x["signature"])
        if sigs:
            st["last"][addr] = sigs[0]["signature"]
        if first or last is None:
            continue  # first sighting: remember where we are, no alerts
        for sig in reversed(new[:15]):
            try:
                tx = sol_rpc(http, "getTransaction", [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}])
            except Exception as e:
                log(f"solana tx: {e}")
                continue
            if not tx:
                continue
            ch, gainers = sol_changes(tx, addr)
            for sym, (delta, post) in ch.items():
                if delta >= 0:
                    continue
                if sym == "SOL" and px["SOL"] is None:
                    px["SOL"] = sol_price(http)
                usd = -delta * (px[sym] or 0)
                floor = wmin if kind in ("parked", "suspect") and wmin else min_usd
                if usd < min(floor, scfg.get("look_min_usd", 25000)):
                    continue
                dst = gainers.get(sym)
                tag, level, fresh, extra = "", LOW, False, ""
                if dst:
                    try:
                        n = len(sol_rpc(http, "getSignaturesForAddress", [dst, {"limit": 5}]))
                        if n <= scfg.get("fresh_max_txs", 3):
                            tag, level, fresh = f" to a FRESH address ({n} txs)", HIGH, True
                    except Exception:
                        pass
                share = -delta / (-delta + post) if (-delta + post) else 0
                if share >= cfg.get("chains", {}).get("share_urgent", 0.4):
                    extra += f" [{share:.0%} OF ITS BALANCE]"
                hk = f"solana:{addr}"
                hist = [h for h in hist_all.get(hk, []) if t - parse_iso(h[0]) < dt.timedelta(days=30)]
                biggest = max((h[1] for h in hist), default=0)
                if biggest and usd >= 3 * biggest:
                    extra += f" [{usd / biggest:.0f}X ITS BIGGEST IN 30 DAYS]"
                hist.append((iso(t), usd))
                hist_all[hk] = sorted(hist, key=lambda h: -h[1])[:20]
                if usd < floor and "OF ITS BALANCE" not in extra and not ("ITS BIGGEST" in extra and fresh):
                    continue
                if kind == "parked":
                    level = HIGH
                elif kind == "suspect":
                    level, extra = HIGH, extra + " [SUSPECT WALLET MOVED]"
                if dst:
                    moves.append(("solana", addr, dst, usd, fresh, name))
                    if fresh and usd >= cfg.get("chains", {}).get("suspect_min_usd", 100_000):
                        sus.setdefault(f"solana:{dst}", {"name": f"New wallet that got ${usd:,.0f} from {name}",
                                                         "until": iso(t + dt.timedelta(hours=72))})
                alerts.append(Alert(level, "chain", f"out:{sig}:{sym}",
                    f"OUTFLOW: {name} sent ${usd:,.0f} {sym}{tag}{extra} on solana. https://solscan.io/tx/{sig}"))
    alerts += fan_in(state, moves, t, cfg)
    return alerts

# ---------------------------------------------------------------- prediction markets: disputed resolutions
def check_markets(cfg, state, http, t, budget=None):
    """Polymarket's own data says which markets have their proposed outcome under dispute. A dispute on a market
    with real money in it is seen here the minute it is raised, not when an outlet writes it up."""
    mcfg = cfg.get("markets", {}) or {}
    st = state.setdefault("markets", {})
    if not mcfg.get("polymarket_disputes", True) or not due(st, "at", t, mcfg.get("every_minutes", 20)):
        return []
    rows = http.get("https://gamma-api.polymarket.com/markets?uma_resolution_status=disputed&closed=false&limit=100&order=volumeNum&ascending=false",
                    retry=False, timeout=20).json()
    if not isinstance(rows, list):
        raise ValueError("markets not read")
    first = "seen" not in st
    seen, alerts = dict(st.get("seen") or {}), []
    floor = mcfg.get("dispute_min_usd", 1000000)
    for m in rows:
        mid, vol = str(m.get("id") or ""), float(m.get("volumeNum") or 0)
        try:
            n = json.loads(m.get("umaResolutionStatuses") or "[]").count("disputed")
        except ValueError:
            n = 1
        if not mid or vol < floor or m.get("umaResolutionStatus") != "disputed":
            continue
        had = seen.get(mid, 0)
        seen[mid] = max(n, had)
        if first or had:
            continue  # told once per market: later rounds of the same dispute are the same story
        q = re.sub(r"\s+", " ", str(m.get("question") or "")).strip()
        alerts.append(Alert(LOW, "pages", f"pm:dispute:{mid}", f"POLYMARKET RESOLUTION DISPUTED: \"{q[:160]}\" (${vol / 1e6:.1f}M traded). The proposed "
                            f"outcome has been challenged through the UMA oracle" + (f", {n} times so far" if n > 1 else "") + ". Polymarket's own "
                            f"market data. https://polymarket.com/market/{m.get('slug') or ''}"))
    st["seen"] = dict(list(seen.items())[-3000:])
    print(f"markets: {len(rows)} disputed, {len(alerts)} new over ${floor / 1e6:.0f}M")
    return alerts


# ---------------------------------------------------------------- player complaint boards
COMPLAINT_BOARDS = [{"id": "ag", "name": "AskGamblers", "url": "https://www.askgamblers.com/casino-complaints",
                     "link_pattern": r"/casino-complaints/[a-z0-9-]{25,}"}]
MONEY_STUCK_RE = re.compile(r"withdraw|payout|redemption|redeem|cash ?out|not paid|refus|unpaid|delay|pending|confiscat|closed|blocked|locked|"
                            r"frozen|verif|kyc|winnings|balance", re.I)


def check_complaints(cfg, state, http, t, budget=None):
    """One complaint about a casino is nothing. Several new ones about the same watched brand within three days
    is the earliest sign there is that payouts have stopped, days before anybody writes about it."""
    ccfg = cfg.get("complaints", {}) or {}
    st = state.setdefault("complaints", {})
    if not ccfg.get("on", True) or not due(st, "at", t, ccfg.get("every_minutes", 30)):
        return []
    watched = {brand_norm(b) for b in cfg.get("wallet_brands", []) + (cfg.get("forum", {}) or {}).get("brands", []) + TIER1 + BLOCK_BRANDS
               + (cfg.get("news", {}) or {}).get("extra_brands", []) + ccfg.get("brands", [])}
    seen, log_ = set(st.get("seen") or []), list(st.get("log") or [])
    got = 0
    for b in ccfg.get("boards") or COMPLAINT_BOARDS:
        try:
            r = http.get(b["url"], retry=False, timeout=20)
            r.raise_for_status()
            links = page_links({"url": b["url"], "link_pattern": b["link_pattern"]}, r.text)
        except Exception as e:
            log(f"complaints {b['id']}: {type(e).__name__}")
            continue
        first = b["id"] not in (st.get("boards") or [])
        st["boards"] = sorted(set(st.get("boards") or []) | {b["id"]})
        for url, title in links:
            if url in seen or " - " not in title:
                continue
            seen.add(url)
            got += 1
            shown = re.sub(r"\s+(casino|sportsbook|sweepstakes|social casino)$", "", title.split(" - ")[0].strip(), flags=re.I)
            brand = brand_norm(shown)
            if first or brand not in watched or not MONEY_STUCK_RE.search(title):
                continue
            log_.append([iso(t), brand, b["name"], cut(re.sub(r"\s+(Resolved|Unresolved|Rejected|Opened|Closed)$", "", title.split(" - ", 1)[1].strip()), 90), url, shown])
    cutoff = iso(t - dt.timedelta(hours=ccfg.get("window_hours", 72)))
    log_ = [x for x in log_ if x[0] >= cutoff]
    alerts, told = [], dict(st.get("told") or {})
    for brand in sorted({x[1] for x in log_}):
        rows = [x for x in log_ if x[1] == brand]
        last = told.get(brand)
        if len(rows) < ccfg.get("cluster", 3) or (last and t - parse_iso(last) < dt.timedelta(days=ccfg.get("quiet_days", 7))):
            continue
        told[brand] = iso(t)
        alerts.append(Alert(HIGH, "forum", f"cmp:{brand}:{t:%Y%m%d}", f"COMPLAINT CLUSTER: {len(rows)} new player complaints about {rows[-1][5]} in "
                            f"{ccfg.get('window_hours', 72)} hours on {', '.join(sorted({x[2] for x in rows}))}, all about money or accounts: "
                            + "; ".join(x[3] for x in rows[-4:]) + f". {rows[-1][4]}"))
    st["seen"], st["log"], st["told"] = sorted(seen)[-6000:], log_[-400:], told
    print(f"complaints: {got} new, {len(log_)} on watched brands in the window, {len(alerts)} clusters")
    return alerts


CHECKS = {"markets": check_markets, "complaints": check_complaints, "forum": check_forum, "freezes": check_freezes, "proposals": check_freeze_proposals, "tokens": check_tokens,
          "wallets": check_wallets, "discover": discover_wallets, "chains": check_chains, "messages": check_messages,
          "hacks": check_hacks, "sites": check_sites, "news": check_news, "outlets": check_outlets,
          "registers": check_registers, "pages": check_pages, "telegram": check_telegram, "x": check_x, "courts": check_courts,
          "solana": check_solana}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--state", default="state.json")
    ap.add_argument("--only", help="comma list of checks to run")
    ap.add_argument("--dry", action="store_true", help="print instead of sending")
    ap.add_argument("--budget", type=float, default=None, help="seconds for all checks (default from config)")
    ap.add_argument("--selftest", action="store_true", help="score the latest stories twice and report how often they agree")
    args = ap.parse_args()
    cfg = merge_private(yaml.safe_load(open(args.config, encoding="utf-8")))
    state = load_state(args.state)
    http, t = Http(), now()
    http.rest = {k: v for k, v in (state.get("host_rest") or {}).items() if v > time.time()}
    if args.selftest:
        selftest(cfg, state, http)
        return
    budget = Budget(args.budget or cfg.get("run_budget_seconds", 38))
    names = args.only.split(",") if args.only else list(CHECKS)
    alerts = []

    def run(name):
        t0 = time.time()
        try:
            got = CHECKS[name](cfg, state, http, t, budget)
            record_health(state, name, True, t)
        except Resting as e:
            log(f"{name}: {e}")
            record_health(state, name, False, t)
            got = []
        except Exception as e:
            log(f"{name} failed: {type(e).__name__}: {e}")
            record_health(state, name, False, t)
            got = []
        print(f"{name}: {len(got)} alerts in {time.time() - t0:.1f}s")
        return got

    # On the very first run the Anjouan register is loaded before the site sweep,
    # so the sweep knows every licensed domain. After that everything runs in parallel.
    parallel = list(names)
    if "registers" in names and not state.get("registers", {}).get("anjouan"):
        alerts += run("registers")
        parallel.remove("registers")
    with ThreadPoolExecutor(max(1, len(parallel))) as ex:
        for got in ex.map(run, parallel):
            alerts += got
    try:
        deliver(cfg, state, http, alerts, t, args.dry and not QUIET)
    except Exception as e:
        # nothing is saved: the same alerts are found again and delivered on the next cycle
        print(f"deliver failed: {where(e)}")
        if ERRORS:
            print("source errors: " + ", ".join(f"{k} {v}" for k, v in sorted(ERRORS.items())))
        try:
            old = load_state(args.state)  # as it was before this cycle, plus the count of failed cycles
            tr = old.setdefault("trouble", {})
            tr["n"] = tr.get("n", 0) + 1
            if tr["n"] >= 3 and (not tr.get("told") or t - parse_iso(tr["told"]) >= dt.timedelta(hours=6)) and not args.dry:
                tr["told"] = iso(t)
                send_telegram(http, "⚠️ <b>Radar needs a look</b>\n" + str(tr["n"]) + " check cycles in a row could not finish. "
                              "Nothing is lost: the same alerts are picked up again once it runs. Details are in the run log.", cfg, "updates", True)
            if old:
                save_state(args.state, old)
        except Exception as e2:
            print(f"deliver failed twice: {where(e2)}")
        sys.exit(3)
    if ERRORS:
        print("source errors: " + ", ".join(f"{k} {v}" for k, v in sorted(ERRORS.items())))
    state["host_rest"] = http.rest
    state["last_run"] = iso(t)
    save_state(args.state, state)


if __name__ == "__main__":
    main()
