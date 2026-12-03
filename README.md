# TikTok Ads Scraper — TikTok Ad Library Ads, Advertisers and Creatives in Python

[![release](https://img.shields.io/github/v/release/2scraper/tiktok-ads-scraper?sort=semver)](https://github.com/2scraper/tiktok-ads-scraper/releases)
[![tests](https://github.com/2scraper/tiktok-ads-scraper/actions/workflows/tests.yml/badge.svg)](https://github.com/2scraper/tiktok-ads-scraper/actions/workflows/tests.yml)
[![canary](https://github.com/2scraper/tiktok-ads-scraper/actions/workflows/canary.yml/badge.svg)](https://github.com/2scraper/tiktok-ads-scraper/actions/workflows/canary.yml)
[![python](https://img.shields.io/badge/python-3.9%20%7C%203.12-blue)](pyproject.toml)
[![licence](https://img.shields.io/badge/licence-MIT-green)](LICENSE)
[![engines](https://img.shields.io/badge/engines-Playwright%20%7C%20Selenium%20%7C%20pyppeteer%20%7C%20CDP-informational)](#quick-start)
[![runs without an account](https://img.shields.io/badge/runs%20without-an%20account-brightgreen)](#requirements)

**TikTok ads scraper** — an open-source (MIT) Python tool that reads the TikTok Ad Library, TikTok's EU ad library at library.tiktok.com and writes each ad's advertiser, creatives and media URLs, first and last shown dates and TikTok's audience bucket, across 33 regions, to JSON or CSV. It needs no account and no proxy. One header minted by the library's own JavaScript gates the search, so a browser is a prerequisite, and since 2026-11-23 the search is also behind a 3D shape captcha, which the engines solve through a 2Captcha API key (measured 2026-12-02). Use it to build a dataset of ads by region or advertiser, or compare two runs with `diff_runs.py`.

Extract advertisements from **TikTok's EU Ad Library** — the advertiser,
the creatives, the dates an ad ran, TikTok's own audience bucket, and the
policy reason where an ad was rejected. 33 regions.

Playwright, Selenium or Puppeteer. No account, no proxy; a 2Captcha key
for the search's captcha (since 2026-11-23).

---

## Requirements

- One browser engine: Playwright (recommended), Selenium or pyppeteer.
- **A 2Captcha API key** (`TWOCAPTCHA_KEY`), since 2026-11-23: every search
  is answered with TikTok's 3D shape captcha, and the engines solve it — see
  [Captchas](#captchas). Without a key the run exits `3` (blocked).
- No TikTok account and no proxy. Through a 2Captcha Scraping Browser API
  profile (`--cdp-endpoint`) the same captcha appeared and was solved on
  2026-12-02, but the run's own searches were then refused (HTTP 421) while
  Playwright sent them from this machine; they are now sent from inside the
  remote page, which has not yet been verified live (the endpoint answered
  HTTP 500 to every connection afterwards).

`library.tiktok.com` is TikTok's advertising transparency library, run to
satisfy EU/EEA obligations. Its search endpoint is a plain POST. Measured
**2026-09-22** from Hetzner, Helsinki, it was served to a bare datacentre
address with no credentials of any kind:

| request | result |
|---|---|
| the browser's headers | HTTP 200, 12 ads |
| the same, **minus `x-ccl-str`** | **HTTP 421** |
| `content-type` + `user-agent` + `referer` + `x-ccl-str` only | HTTP 200, 12 ads |

So exactly **one header** gates it — and that header is minted by the
library's own JavaScript. There is no global to read it from, and a plain
`fetch` issued from inside the page gets 421 too, because the app attaches
it in its own HTTP client.

**That makes a browser a prerequisite here, not a fallback** — the reverse
of tiktok-profile-scraper and tiktok-video-scraper, whose pages are
server-rendered. The engine
opens the library, lets it search once, keeps the header it sent, and every
request after that is a cheap POST. `--transport http` is refused up front
with that reason rather than failing later on a 421 nobody can interpret.

---

## Captchas

**Since 2026-11-23 the Ad Library answers every search with TikTok's 3D
shape captcha.** Measured 2026-12-02 from a GitHub runner and a Hetzner
server with no proxy, and through a Scraping Browser profile; headless or
headful; with cookies accepted or declined. The search answers HTTP 200 with
an **empty body** and a `bdturing-verify` header
(`{"type":"verify","subtype":"3d",...}`), and the page opens a dialog:
*"Select 2 objects that are the same shape"*.

The engines name that state `shape_captcha` (it used to read as an empty
refusal) and, with a key and `--solve-captcha when-blocked` (the default),
solve it in the page:

1. open the library with the whole search in its address (the page then
   searches by itself; a clicked Search on the bare page sent no request on
   2026-12-02);
2. send the challenge image to 2Captcha's
   [`CoordinatesTask`](https://2captcha.com/api-docs/coordinates) as PNG
   (the page's own image is WebP, which the task refuses; the page converts
   it, so no imaging library is needed), click the two points that come
   back, and press Confirm;
3. a refused answer loads a new image: it is reported with
   `reportIncorrect` and answered again, as a new solve;
4. after "Verification complete", open the search again — the page's own
   retried search got HTTP 421 — and keep the token it sends.

Measured 2026-12-02 on GitHub runners: about **$0.0012 a solve** and
16–79 s each; 8 of 13 answers were accepted, and a run needed one to three
solves.
Each image is one paid solve, and every solve counts against
`--max-solves` (default **6** for the whole run; up to 3 for one page).
`--solve-captcha never`, no key, or a spent budget stop solving and the run
reports it as **blocked** (exit `3`, or `6` with the ads already saved). The
sidecar records `solves_spent` and `max_solves`.

After a solve the search request must carry the page's own client
parameters (`aid`, `app_name`, `screen_width`, …): this repo's earlier
request answered HTTP 421 "system busy" with a fresh token, while the
page's own request was served (2026-12-02). They are copied from the
request the page really sent.

---

## Quick start

```bash
git clone https://github.com/2scraper/tiktok-ads-scraper
cd tiktok-ads-scraper
python3 -m venv venv
./venv/bin/pip install -r requirements.txt -r requirements-playwright.txt
./venv/bin/python -m playwright install chromium
cp .env.example .env       # then set TWOCAPTCHA_KEY in it (see Captchas)
./venv/bin/python playwright_scraper.py --region DE
```

**One clone, one virtualenv.** The four tiktok-* repos share top-level
module names (`product_parser`, `output_writer`, `playwright_scraper`, …),
so `pip install .` of two of them into one environment makes the second
silently replace the first. The commands above never do that — keep it
that way, and give each repo its own venv.

Several regions, deeper, both formats:

```bash
./venv/bin/python playwright_scraper.py --region DE,FR,GB,IT \
    --pages 10 --days 90 --format both
```

A named advertiser:

```bash
./venv/bin/python playwright_scraper.py --region DE --query nike
```

---

## Read this before you trust a page count

**`offset` is a decoy.** The request body carries one, the library's own UI
increments it, and it does nothing: measured, offsets 0, 12 and 24 returned
the **identical twelve ads in the identical order**. Pagination is by
`search_id`, a base64 cursor the response hands back:

```json
{"last_sort": [1790109992000], "next_cursor": 12}
```

A scraper that trusted `offset` would re-collect page one for as long as it
was asked to and report a complete run of duplicates. This repo reads the
cursor, and reads the END of the listing out of it too — a cursor that
stops advancing ends the run whatever `has_more` claims.

**`limit` is a decoy too.** 12, 50 and 100 all return twelve.

**And an ad id is not unique.** An EU ad buy commonly runs in several
member states at once and the library lists it under each. Measured, page
one of five regions fetched within the same few seconds:

| pair | ad ids shared |
|---|---|
| DE vs IT | 11 of 12 |
| DE vs FR | 9 of 12 |
| DE vs PL | 9 of 12 |
| **DE vs GB** | **1 of 12** |

GB is outside the EU and is bought separately, which is exactly the shape
you would expect. So every row carries `row_key` (`{region}:{ad_id}`) and
that is what deduping and diffing join on. Before it existed, a two-region
run collapsed France's twelve ads to two.

---

## Complete is not exhaustive, and here the gap is enormous

The library reports **17,343,646 ads for Germany alone** and serves
**twelve** per request. A thorough hundred-page run holds 1,200 of them —
0.0069%.

Every run records `site_total_per_region`, `ads_per_region` and
`sample_share_pct` in its sidecar, and the closing log prints the fraction
in words. A run that fetched every page it asked for is **complete**; it is
not exhaustive, and the two are different sentences.

The sidecar also records `why_each_region_stopped` — `cursor_exhausted`,
`cursor_stalled`, `has_more_false`, `short_page` or `no_ads` — so "we
stopped" is never just a number.

**A short page under a large total is an incomplete run, not the end.**
The library serves twelve ads per page: 45 of the 47 cursor pages in the
canary's artifacts from 2026-10-09 to 2026-10-15 (when it still ran daily)
carried exactly twelve. Both exceptions came from one run on 2026-10-13. France's first page
carried two ads, with `has_more: false` beside `total: 17,071,905`, and
Germany's second page carried eleven. The library documents no cap that
would explain that, so a page with fewer than twelve ads, while the
response's own total says more remain, is a listing cut short. The run
keeps the ads it got, records each such page under `short_pages`, ends
with `stop_reason: short_page` and status `partial`, and exits **6**. A
short last page that brings the count up to the total is the real end of
the listing, and the run is complete.

---

## What you get

26 columns per ad. The ones worth naming:

| column | note |
|---|---|
| `sku`, `ad_id` | the ad id — **not unique across regions** |
| `row_key` | `{region}:{ad_id}`, which is |
| `advertiser_name` | 211 of 216 measured carry one; five are published anonymously |
| `region` | which of the 33 the ad was found in — a column, because the same ad runs in several |
| `first_shown_at`, `last_shown_at`, `days_shown` | TikTok publishes these in **milliseconds**; read as seconds they land in the year 58,700 |
| `creative_type`, `video_count`, `image_count` | derived from the creatives the ad carries, not from `show_mode`, whose meaning TikTok documents nowhere |
| `video_urls`, `cover_urls`, `image_urls` | the library's own proxied media URLs, which answer HTTP 302 to the real files |
| `estimated_audience` | TikTok's bucket, e.g. `"0-1K"` — a **string**, because it is a range and turning it into a number would be a guess |
| `rejection_info` | TikTok's own policy reason on a rejected ad. 2 of 216 measured, and stored in a canonical (sorted-key) form so two byte-equal responses cannot diff against each other |
| `audit_status`, `sor_audit_status`, `show_mode`, `ad_type` | TikTok's own values, passed through unmapped |

**CSV cells that a spreadsheet would run as a formula are escaped.** A
text cell beginning with `=`, `+`, `-`, `@`, a tab or a line break gets a
leading `'` in the CSV only; numbers and the JSON output are unchanged, and
the sidecar's `csv_cells_escaped` says how many cells were touched. Output
files are written atomically and follow your umask; an existing file keeps
its mode.

**`impression` and `spent` are not columns.** TikTok publishes both fields
on every ad and both were empty on **all 216 measured** across six regions
and three pages each. The likely reason is that the EU rules attach spend
and reach to *political* advertising and TikTok prohibits political
advertising outright — so they may be structurally empty rather than
sparse. The measurement is recorded in `output_writer.py` so anyone can add
them back with a better one.

---

## Scope: 33 regions, and the rest of the world is not one of them

```
AT BE BG CH CY CZ DE DK EE ES FI FR GB GR HR HU IE IS IT LI LT
LU LV MT NL NO PL PT RO SE SI SK TR
```

`--region US` is refused **with that reason** — it is a real country the
library does not cover, not a typo. Measured: `region=US` and `region=BR`
return a body that is not JSON at all, while DE, FR and GB return ads.

---

## Exit codes

| code | meaning |
|---|---|
| 0 | ok |
| 1 | crash |
| 2 | bad usage |
| 3 | blocked — including TikTok's 3D shape captcha left unsolved: no key, `--solve-captcha never`, `--max-solves` spent, or every answer refused |
| 4 | zero ads — including "the query matched nothing", which is a real answer (the library says `total: 0`) |
| 5 | the content was never obtained — including a response that states ads exist (`total` above zero or `has_more` true) and carries none |
| 6 | partial — including a region whose listing was cut short (fewer than twelve ads on a page while the stated total says more remain) |

**A run that finds nothing writes nothing**, so an earlier good output
survives.

**`--allow-empty` is for a genuine empty result only.** With it, a run
that finished and found nothing writes an empty JSON (`[]`), a CSV holding
only its header, and a sidecar with `status: empty` and its `stop_reason`,
and still exits `4`. It never turns a blocked or failed run into an empty
one. A blocked run still exits `3`. A run whose content was never obtained,
including a response that states ads exist and carries none, still exits
`5`. A run that saved ads and then stopped early, a cut-short listing
included, still exits `6`. For the zero-row failures no empty row file is
written, and an earlier output at the same `--out` is left untouched,
sidecar included. Only when nothing earlier exists there does a blocked or
failed `--allow-empty` run write a sidecar on its own, with
`status: blocked` or `failed`. `diff_runs.py` compares an `empty` run like
a complete one.

**`--query` filters since v0.1.2, and did not before.** Until then the
keyword was sent without the search type the library's own UI sends, and
the library ignored it: measured 2026-09-29 in DE over the same window,
`nike` and a nonsense word both answered the whole region (19,000,309 and
19,000,308); with the type, `nike` answered 416 and the nonsense word 0.
A keyword search matches more than the advertiser's name, so rows from
resellers are expected. The sidecar records `query`, `query_type`,
`ad_type` and `window_days`, and `diff_runs.py` refuses two runs that
asked different questions.

An HTTP 421 mid-run is **not** a block: it means the token went stale, and
the remedy is to mint another, which the run does by re-priming. Rotating
an exit would spend a proxy budget on the wrong problem.

---

## Configuration

```bash
cp .env.example .env
python3 env_config.py      # prints what was picked up, WITHOUT printing secrets
```

Variables: `TWOCAPTCHA_KEY`, `TIKTOK_CDP_ENDPOINT`, `TIKTOK_PROXY`,
`TIKTOK_URL`. `TWOCAPTCHA_KEY` is needed since 2026-11-23 for the search's
captcha (see [Captchas](#captchas)); the others are optional.

The 2Captcha **Scraper API** path is deliberately **not implemented** here,
and the distinction matters: a service that fetches a URL cannot mint a
header for a request it is not making. That is a feature request, not a
limitation of the product — and the three browser engines do the job.

---

## The weekly canary

`.github/workflows/canary.yml` runs a real scrape every Monday from a bare
GitHub runner with no proxy, and is expected green. Since 2026-11-23 that
runner meets the shape captcha too, so the job passes the
`TWOCAPTCHA_KEY` repository secret and caps each run at three paid solves
(`--max-solves 3`); without the secret it fails and names it. It asserts
that the run recorded its solves and stayed within the cap.

A second job runs the same scrape through a 2Captcha Scraping Browser
profile from the `TIKTOK_CDP_ENDPOINT` secret, with the same key, and fails
naming either secret when it is not set.

---

## Guides

- [How to run the 2scraper scrapers: setup, proxies, exit codes and access modes](https://2captcha.com/h/how-to-run-2scraper-open-source-scrapers) — installation, `.env`, `.meta.json` for the whole family.

## Related scrapers

Same CLI conventions, same output contract (one row per item, JSON or CSV, a `.meta.json` sidecar and shared exit codes):

- [TikTok Profile scraper](https://github.com/2scraper/tiktok-profile-scraper) — Exact follower, like and video counts, bio, verification…
- [TikTok Video scraper](https://github.com/2scraper/tiktok-video-scraper) — TikTok videos with exact engagement, sound, hashtags…
- [Weibo scraper](https://github.com/2scraper/weibo-scraper) — Hot feed, account timelines and post comments…
- [YouTube scraper](https://github.com/2scraper/youtube-scraper) — Comment threads, replies, video metadata and search
- [Facebook Ads scraper](https://github.com/2scraper/facebook-ads-scraper) — Ads from Meta Ad Library keyword and advertiser searches
- [Facebook scraper](https://github.com/2scraper/facebook-pages-scraper) — Public Facebook Pages — contacts, followers, owner…

All scrapers: [github.com/2scraper](https://github.com/2scraper) · Need another site? [Open a request](https://github.com/2scraper/.github/issues/new?title=%5BScraper%20request%5D%20)

## Contributing

```bash
python3 smoke_test.py       # the offline suite — no network, no browser needed
python3 -m pytest
```

---

## Licence

MIT. See `LICENSE`.

Captcha solving, the Scraping Browser API, proxies and fingerprints are
four separately-billed [2Captcha](https://2captcha.com) products behind one
key. This repo uses captcha solving for the search's 3D shape captcha
(since 2026-11-23); the Scraping Browser API, proxies and fingerprints are
optional.
