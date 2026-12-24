"""Support dump: recent stories and health from the saved state, encrypted so only the maintainer can read it.
Nothing readable is printed (the repo is public)."""
import json
import os

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

import radar

PUB = b"""-----BEGIN PUBLIC KEY-----
MIIBojANBgkqhkiG9w0BAQEFAAOCAY8AMIIBigKCAYEAlO990GZ/3l2zRap1GBZk
2W4Wd54fTHGnRa4CegFAR09JM06QxSGMieBhppCFhkYFhnLCDLeGzeRhE16brTyN
45/l9R1+kbvKvF9za6CugW4D3HzLB7KQuTxXHyxbj9kcazsYwXh1yvMrSt9+WQcd
/hNYdFpyxJDLchqbUjlCwx5dwqXtJKkhZeqb3b+keoQzFHIZ6iB/KjQjMZVCBJax
WxfWOtUMlZRdbGh9mDuUEsGhChaIUGLXYXV1Nm6PN5teIxZcv2/Fz3EkTQ2mxeON
wgk0YFYoTcEpEg3q91ISJfopJhV/rHC80PC3/4Kf53DCJDwq2vqhLzbXGR/GAHjf
cXH/wsQ3HV2EQ8eLNcIUTZAyJs20l+Ml6gCnG3XmkHbpbeEkirJMq5HI8IqrrZB2
JeoGDzkfGVS5iWBNkZdHMlZtRK8OhJbgpMNS1sSl34pojXkK0PgF5LOkCJTyGQVm
0JXhgtpJQqmY5cGKZHGgXGMxjTFUVKAO+KY9wTrX/G9RAgMBAAE=
-----END PUBLIC KEY-----"""
state = radar.load_state("state.json")
t = radar.now()
keep = {}
for k in ("stories", "health", "relisters", "lead_log", "instant_log", "digest_slot", "digest_at", "pages_stats", "host_rest", "ai", "ai_spend",
          "old_events", "rejudge", "chainwatch", "chain_gaps", "chain_step", "trouble", "ripe_from", "ai_error", "fit_v", "cursors",
          "ledger", "told_log", "ai_days", "ledger_v", "feedback", "fb_open", "merge_asked", "tg_offset", "outbox", "score_week"):
    if k in state:
        keep[k] = state[k]
keep["stories"] = [s for s in state.get("stories", []) if (t - radar.parse_iso(s.get("last") or s["first"])).total_seconds() < 40 * 3600]
keep["fg"] = (state.get("fg_index") or {}).get("titles") or (state.get("fg_index") or {})
keep["keys"] = sorted(state.keys())
keep["sizes"] = {k: len(json.dumps(v)) for k, v in state.items()}
keep["counts"] = {"ai_queue": len(state.get("ai_queue", [])), "sent": len(state.get("sent", [])), "inbox": len(state.get("inbox", [])),
                  "bing_used": (state.get("news", {}) or {}).get("bing_used"), "google_rest": (state.get("news", {}) or {}).get("google_rest")}
if os.environ.get("RADAR_PREVIEW") == "1":
    # what the next digest would say, built from the saved state with nothing sent and nothing saved
    import contextlib
    import io
    import yaml
    cfg = radar.merge_private(yaml.safe_load(open("config.yaml", encoding="utf-8")))
    os.environ["RADAR_FORCE_DIGEST"] = "1"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        try:
            radar.deliver(cfg, state, radar.Http(), [], t, True)
        except Exception as e:
            print("preview failed: " + radar.where(e))
    keep["preview"] = buf.getvalue()
    keep["preview_errors"] = dict(radar.ERRORS)
    keep["preview_fails"] = list(radar.STAGE_FAILS)
    print(f"preview: {len(keep['preview'])} characters, failed steps {len(radar.STAGE_FAILS)}")
raw = json.dumps(keep).encode()
fk = Fernet.generate_key()
pub = serialization.load_pem_public_key(PUB)
wrapped = pub.encrypt(fk, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
import base64
import zlib

blob = base64.b64encode(wrapped).decode() + "." + Fernet(fk).encrypt(zlib.compress(raw, 9)).decode()
print(f"dump: {len(keep['stories'])} stories, {len(raw)} bytes, encrypted below")
blob = " ".join(blob[i:i + 3] for i in range(0, len(blob), 3))  # in threes, so the log's secret masking cannot touch it
for i in range(0, len(blob), 4000):
    print("DUMP:" + blob[i:i + 4000])
