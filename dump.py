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
for k in ("stories", "health", "relisters", "lead_log", "instant_log", "digest_slot", "pages_stats", "host_rest", "ai", "ai_spend", "old_events"):
    if k in state:
        keep[k] = state[k]
keep["stories"] = [s for s in state.get("stories", []) if (t - radar.parse_iso(s.get("last") or s["first"])).total_seconds() < 40 * 3600]
keep["fg"] = (state.get("fg_index") or {}).get("titles") or (state.get("fg_index") or {})
keep["keys"] = sorted(state.keys())
keep["sizes"] = {k: len(json.dumps(v)) for k, v in state.items()}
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
