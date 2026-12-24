# Fixtures

Read on 2026-12-24 through a web fetch tool (the build machine itself has no open web access).
Everything here is public data or clearly marked as made up.

| File | What it is | Real or made up |
|---|---|---|
| `google_suggest_raw.json` | One Google suggest answer, body verbatim | Real |
| `youtube_suggest_raw.json` | One YouTube suggest answer (`ds=yt`), body verbatim | Real |
| `yahoo_gossip_raw.json` | One Yahoo suggest answer, body verbatim | Real |
| `live_suggestions.json` | 68 suggestion lists: 55 Google, 5 YouTube, 8 Yahoo. Element `[1]` of each answer | Real |
| `stored_suggestions_2026-10-09.json` | Five Google lists the fetch service had stored on 9 Oct 2026 | Real, older |
| `sitemap_editorial_trimmed.xml` | FairGambling editorial sitemap: 9 guides, 11 spotlights, 2 investigations, 3 pulse, 252 news | Real URLs and dates, trimmed |
| `guide_pages.json` | Stand-ins for 5 FairGambling guides | HTML made up. Which names and words are in or missing from each article was checked live |
| `wikipedia_pageviews.json` | Wikimedia pageviews shape | Made up numbers, documented shape, not checked live |

## Exact response shapes

Google and YouTube, `GET https://suggestqueries.google.com/complete/search?client=firefox&hl=en&gl=us&ie=utf-8&oe=utf-8&q=...`
(add `ds=yt` for YouTube):

    ["how to verify provably fair",["how to verify provably fair"],[],{"google:suggestsubtypes":[[22,30]]}]

Element 0 is the query, element 1 the list of up to 10 suggestions, element 2 an empty list, element 3 an
object with one list of subtype numbers per suggestion. An empty answer is `["query",[],[],{...}]`.

Yahoo, `GET https://ff.search.yahoo.com/gossip?output=fxjson&command=...`:

    ["crypto casino kyc",["crypto casino no kyc","crypto casino without kyc"],[],[]]

FairGambling sitemap: `<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">` with
`<url><loc>…</loc><lastmod>2026-12-24T01:51:16.438Z</lastmod></url>` and no other child elements.

## Notes

- Four Google queries (`stake vpn`, `stake withdrawal`, `stake banned`, `stake kyc`) and `roobet withdrawal`
  first came back as the fetch service's stored copy from 9 Oct 2026. Adding `ie=utf-8&oe=utf-8` returned
  the current list. Both versions are kept, which gives one real before and after comparison.
- `how do prediction markets` in `live_suggestions.json` is a stored copy from 18 Dec 2026.
- `is roobet legit` and `is gamdom legit` returned an empty list.
- The sitemap `lastmod` is the last edit, not the publication date. About 40 news items share 2026-12-01.
