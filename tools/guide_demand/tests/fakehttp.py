"""Offline stand-in for the `http` object. Serves the fixtures in ../fixtures in the exact shapes recorded live."""
from __future__ import annotations

import copy
import json
import os
import urllib.parse

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "fixtures")


def load(name: str):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        return json.load(fh) if name.endswith(".json") else fh.read()


class Resp:
    def __init__(self, status=200, text="", payload=None):
        self.status_code = status
        self._payload = payload
        self.text = text if payload is None else json.dumps(payload)
        self.content = self.text.encode("utf-8")

    def json(self):
        if self._payload is None:
            return json.loads(self.text)
        return copy.deepcopy(self._payload)


class FakeHTTP:
    """suggestions: {engine: {query: [suggestion, ...]}} as stored in fixtures/live_suggestions.json."""

    def __init__(self, suggestions=None, sitemap=None, wiki=None, guides=None, dead=(), raise_on=()):
        self.suggestions = copy.deepcopy(suggestions if suggestions is not None
                                         else load("live_suggestions.json")["engines"])
        self.sitemap = sitemap if sitemap is not None else load("sitemap_editorial_trimmed.xml")
        self.wiki = wiki if wiki is not None else load("wikipedia_pageviews.json")
        self.guides = guides if guides is not None else {}
        self.dead = set(dead)            # names: google, youtube, yahoo, sitemap, wikipedia, guides
        self.raise_on = set(raise_on)    # same names, but the call raises instead of returning 500
        self.calls = []

    def _fail(self, name):
        if name in self.raise_on:
            raise ConnectionError(f"{name} unreachable")
        if name in self.dead:
            return Resp(503, "Service Unavailable")
        return None

    def get(self, url, timeout=20, headers=None, params=None):
        params = dict(params or {})
        host = urllib.parse.urlparse(url).netloc
        self.calls.append((url, params))
        if host == "suggestqueries.google.com":
            eng = "youtube" if params.get("ds") == "yt" else "google"
            bad = self._fail(eng)
            if bad:
                return bad
            q = params.get("q", "")
            sugg = self.suggestions.get(eng, {}).get(q, [])
            # shape recorded live: ["q", [...], [], {"google:suggestsubtypes": [[512], ...]}]
            return Resp(payload=[q, list(sugg), [], {"google:suggestsubtypes": [[512] for _ in sugg]}])
        if host == "ff.search.yahoo.com":
            bad = self._fail("yahoo")
            if bad:
                return bad
            q = params.get("command", "")
            # shape recorded live: ["q", [...], [], []]
            return Resp(payload=[q, list(self.suggestions.get("yahoo", {}).get(q, [])), [], []])
        if host == "www.fairgambling.com":
            if url.endswith("sitemap-editorial.xml"):
                return self._fail("sitemap") or Resp(text=self.sitemap)
            bad = self._fail("guides")
            if bad:
                return bad
            page = self.guides.get(url)
            return Resp(text=page) if page else Resp(404, "not found")
        if host == "wikimedia.org":
            bad = self._fail("wikipedia")
            if bad:
                return bad
            title = urllib.parse.unquote(url.split("/user/")[1].split("/")[0])
            items = self.wiki.get("pages", {}).get(title)
            if items is None:
                return Resp(404, json.dumps({"type": "about:blank", "title": "Not found."}))
            return Resp(payload={"items": items})
        return Resp(404, "unknown host")
