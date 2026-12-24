"""Side tools next to the radar. Each tool is a module in tools/<name>/<name>.py with one entry point,
run(cfg, state, http, now) -> [{"key", "kind", "text"}], its own config.yaml and its own part of the saved state
(tools_state.json, encrypted like the radar's). A tool that fails never stops the others. The repo is public:
the log shows counts and error kinds only."""
import argparse
import datetime as dt
import importlib
import os
import sys
import time

import requests
import yaml

import radar

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = "tools_state.json"


class Web:
    """The one door to the network for every tool: a polite client with a plain browser-like identity."""

    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
                               "Accept-Language": "en;q=0.9"})
        self.calls = 0

    def get(self, url, timeout=20, headers=None, params=None):
        self.calls += 1
        return self.s.get(url, timeout=timeout, headers=headers, params=params)


def due(entry, last, now):
    """Is this tool's turn? `every` in minutes, or `at` as local hours on given weekdays (Madrid time)."""
    if not last:
        return True
    last = radar.parse_iso(last)
    if entry.get("every_minutes"):
        return now - last >= dt.timedelta(minutes=entry["every_minutes"] - 1)
    local = now.astimezone(radar.local_tz({"telegram": {"timezone": entry.get("timezone", "Europe/Madrid")}}))
    days = entry.get("weekdays")  # 0 = Monday
    if days is not None and local.weekday() not in days:
        return False
    hour = entry.get("hour", 8)
    slot = local.replace(hour=hour, minute=0, second=0, microsecond=0)
    return local >= slot and last.astimezone(local.tzinfo) < slot


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="run just this tool, whatever its schedule")
    ap.add_argument("--dry", action="store_true", help="print the messages instead of sending them; nothing is saved")
    ap.add_argument("--budget", type=int, default=240, help="seconds for the whole run")
    args = ap.parse_args()
    plan = yaml.safe_load(open(os.path.join(HERE, "tools", "tools.yaml"), encoding="utf-8")) or {}
    rcfg = radar.merge_private(yaml.safe_load(open(os.path.join(HERE, "config.yaml"), encoding="utf-8")))
    state = radar.load_state(os.path.join(HERE, STATE))
    runs, sent = state.setdefault("_runs", {}), state.setdefault("_sent", [])
    now, t0, web = radar.now(), time.time(), Web()
    out = []
    for entry in plan.get("tools", []):
        name = entry["name"]
        if args.only and args.only != name:
            continue
        if not args.only and (not entry.get("enabled", True) or not due(entry, runs.get(name), now)):
            continue
        if time.time() - t0 > args.budget:
            print(f"tools: out of time before {name}")
            break
        t1, before = time.time(), web.calls
        try:
            mod = importlib.import_module(f"tools.{name}.{name}")
            cfg = yaml.safe_load(open(os.path.join(HERE, "tools", name, "config.yaml"), encoding="utf-8")) or {}
            for k, v in (entry.get("config") or {}).items():  # settings for this deployment, over the tool's own defaults
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
            cfg.setdefault("radar_state_path", os.path.join(HERE, "state.json"))
            msgs = mod.run(cfg, state.setdefault(name, {}), web, now) or []
            runs[name] = radar.iso(now)
            fresh = [m for m in msgs if m.get("key") and m.get("text") and m["key"] not in sent]
            for m in fresh:
                sent.append(m["key"])
                out.append((name, entry, m))
            print(f"tool {name}: {len(fresh)} new of {len(msgs)} messages, {web.calls - before} requests, {time.time() - t1:.0f}s")
        except Exception as e:
            print(f"tool {name}: failed ({radar.where(e)})")
    state["_sent"] = sent[-5000:]
    http = radar.Http()
    for name, entry, m in out:
        text = m["text"][:3900]
        if args.dry:
            print(f"--- {name} [{m.get('kind')}]\n{text}\n")
            continue
        radar.send_telegram(http, text, rcfg, entry.get("topic", "updates"), silent=(m.get("kind") != "alert") or entry.get("silent", False))
    if not args.dry:
        radar.save_state(os.path.join(HERE, STATE), state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
