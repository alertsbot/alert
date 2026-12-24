"""Rebuild sample_output.txt from the real data in fixtures/. Offline. Run: python tests/build_sample.py

Two runs, both on real suggestion lists:
  1. 9 Oct 2026: the five Google answers the fetch service had stored from that day (baseline).
  2. 24 Dec 2026: the 68 answers read live that day (55 Google, 5 YouTube, 8 Yahoo).
Seeds that were not read live on 24 Dec answer with an empty list here, so the real weekly run sees more.
"""
from __future__ import annotations

import copy
import datetime as dt
import os
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)

import guide_demand as gd            # noqa: E402
from fakehttp import FakeHTTP, load  # noqa: E402


def main() -> None:
    with open(os.path.join(HERE, "..", "config.yaml"), encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    cfg["limits"]["pause_seconds"] = 0
    guides = load("guide_pages.json")["pages"]
    old = load("stored_suggestions_2026-10-09.json")["engines"]
    live = load("live_suggestions.json")["engines"]

    # run 1: only the five seeds that have a stored October answer, Google only
    cfg1 = copy.deepcopy(cfg)
    cfg1["seeds"] = sorted(old["google"])
    cfg1["templates"] = {}
    cfg1["expansion"]["deep_when_at_least"] = 99
    for name in cfg1["engines"]:
        cfg1["engines"][name]["enabled"] = name == "google"
    state = {}
    first = gd.run(cfg1, state, FakeHTTP(suggestions=old, guides=guides),
                   dt.datetime(2026, 10, 9, 8, 30, tzinfo=dt.timezone.utc))

    # run 2: the shipped config on the live answers
    http = FakeHTTP(suggestions=live, guides=guides)
    second = gd.run(cfg, state, http, dt.datetime(2026, 12, 24, 18, 0, tzinfo=dt.timezone.utc))
    lc = state["last_cycle"]
    asked = set()
    for url, params in http.calls:
        if "suggestqueries" in url:
            asked.add(("youtube" if params.get("ds") == "yt" else "google", params.get("q")))
        elif "yahoo" in url:
            asked.add(("yahoo", params.get("command")))
    n_live = sum(1 for eng, qs in live.items() for q in qs if (eng, q) in asked)

    out = [
        "SAMPLE OUTPUT, guide_demand",
        "Built offline by tests/build_sample.py from real suggestion lists (see fixtures/README.md).",
        "Message 1 is the first-run line, from five Google answers stored on 9 Oct 2026.",
        f"Messages 2 onward are the report from {n_live} answers read live on 24 Dec 2026 "
        f"({lc['questions']} distinct questions, {lc['questions_kept']} kept).",
        "NEW marks are real: those questions were not in the 9 Oct answer to the same query.",
        "Only 5 of the seeds have an October answer, so only they can show NEW. A normal weekly run compares",
        f"all seeds. It makes about {lc['requests']} requests; here every seed not read live returned nothing.",
        "The Wikipedia line is off in this sample (it needs contact details in config.yaml).",
        "",
    ]
    for m in first + second:
        out.append(f"--- {m['kind']} | {m['key']} | {len(m['text'])} chars ---")
        out.append(m["text"])
        out.append("")
    path = os.path.join(HERE, "..", "sample_output.txt")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out))
    csv_path = os.path.join(HERE, "..", "sample_clusters.csv")
    rows = gd.export_csv(state, csv_path)
    print(f"messages={len(first) + len(second)} csv_rows={rows} new={lc['new']}")


if __name__ == "__main__":
    main()
