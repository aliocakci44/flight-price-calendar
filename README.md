# Flight Price Calendar

A self-hosted, privacy-friendly flight price calendar powered by Google Flights data.
Pick any origin/destination (airports **or** whole cities — e.g. `IST + SAW` are scanned
together when you pick Istanbul), browse a multi-month cheapest-price calendar, and click
a day to see the cheapest itineraries with a deep link to Google Flights.

Fully implemented in Python **standard library only** — no `pip install` required,
Python 3.8+ is enough.

```
python webapp.py --port 8124
# open http://localhost:8124
```

## Features

- **Monthly calendar view** — cheapest price per day for up to ~11 months ahead.
  When a local Chrome/Chromium/Edge is available, one search page plus Google's
  own signed `GetCalendarGraph` request yields ~60 days at once; all returned
  days are cached (~2 h) so overlapping months reuse them (~1 request per month,
  fewer across a year). Chrome closes after 2 minutes idle and relaunches on
  demand. Without Chrome it falls back to one search page per day in parallel
  (~20–40 s for the first load of a month). Results are cached for ~2 h.
- **City = all airports** — selecting a city scans every airport in it and merges
  results per day (cheapest wins).
- **Day view** — cheapest itineraries for a chosen day, with direct links to
  Google Flights for booking.
- **"Nonstop only" toggle** and currency selector (EUR/USD/TRY/GBP/...);
  the cache is per-currency.
- **11 languages** (tr, en, de, fr, es, it, nl, pt, pl, ro, ru), selected client-side;
  the preference lives in `localStorage` and is never sent to the server.
- **No cookies for price data** — the calendar API is cookie-free. A session cookie
  exists only if you enable the (optional) login system.
- **Multi-user login (optional)** — invite-code registration, scrypt-hashed passwords,
  30-day `HttpOnly` session cookies, per-IP login-attempt throttling.
  With no users registered and no `FLEX_AUTH` set, the site runs open (local dev mode).
- **Self-protection** — daily request budget, per-IP rate limit, and a circuit breaker
  that stops hammering Google when it answers 429/403.

## How the data is fetched

Browsers cannot query Google Flights directly (no CORS), so the Python server acts
as the proxy:

```
Browser  ──/api/*──▶  webapp.py  ──fast path──▶  local Chrome (CDP)  ──▶  Google Flights
                          │    └─fallback────▶  stdlib HTTPS GET (search page)
                          ▼
                   SQLite cache (route, date, price, currency only)
```

- **Fast path (monthly calendar, `browser_rpc.py`)**: Google's `GetCalendarGraph`
  endpoint now requires the `x-goog-batchexecute-bgr` signature, which only the
  page's own JS can produce. The server launches an installed Chrome/Chromium/Edge
  with a throwaway profile off-screen (headful), loads one search page for the
  month, clicks "Price graph", and reads the page's own signed response over the
  Chrome DevTools Protocol. One page + one request returns ~60 days of daily prices.
  Every returned day is stored in a `graph_days` cache (~2 h), so later month
  requests reuse overlapping days and only fetch missing dates. After each request
  the page is blanked; after 2 minutes idle (`FLEX_BROWSER_IDLE`) Chrome is closed
  and relaunched on the next request.
- **Fallback (day itineraries and no-Chrome months, `rpc_transport.py`)**: a fresh,
  cookie-less stdlib HTTP GET of the public search page (`/travel/flights?tfs=…`).
  Flight rows come from the inline `ds:1` payload, merging both the "Top flights"
  (`payload[2][0]`) and "Other flights" (`payload[3][0]`) lists. Monthly fallback
  fetches one page per date in parallel.
- Calendar months and individual days are cached in SQLite (~2 h / ~20 min); stale
  cache is served as a fallback if Google refuses or the budget is exhausted.
- Set `FLEX_BROWSER=0` to disable the browser fast path; `FLEX_CHROME=/path/to/chrome`
  pins the browser binary explicitly.

This is an **unofficial** client of Google Flights' public search page — built for
personal use. Expect occasional breakage when Google changes its internal format.

## Requirements

- Python 3.8+ (standard library only; tested on Windows, Linux and Android/Termux)
- Optional: a locally installed Chrome, Chromium or Edge for the fast path. It must
  be able to open a headful window (positioned off-screen); on a headless server
  use `FLEX_BROWSER=0` or a virtual display (e.g. Xvfb).
- An internet connection (that's it)

## Quick start

```bash
git clone <repo-url>
cd <repo-name>
python webapp.py --port 8124
```

Open <http://localhost:8124>. The page loads empty; choose a route and the calendar
appears. Each person running this gets their own independent instance: their own
cache, their own limits, and Google requests leaving from their own IP.

## Command-line options

| Flag | Meaning |
|---|---|
| `--port N` | Port to listen on (default `8124`) |
| `--host ADDR` | Bind address (default `127.0.0.1`; use `0.0.0.0` to expose on your LAN) |
| `--invite` | Print a single-use invite code and exit |
| `--add-user NAME:PASSWORD` | Create a user directly (bypasses invite codes) |

The first time a user registers, the site locks itself behind the login page.
While no user exists and `FLEX_AUTH` is unset, the site is open (local development).

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `FLEX_BUDGET` | `3000` | Max Google requests per day per install (`0` = unlimited). One browser graph call = one request for ~60 days; the no-Chrome fallback uses one page per date (~30 requests per month per airport pair). When exhausted, cached routes are served stale; uncached routes get HTTP 503. |
| `FLEX_IP_LIMIT` | `20` | Calendar API requests per minute per client IP (`0` = off). |
| `FLEX_BROWSER` | `1` | Set to `0` to disable the Chrome/Chromium fast path (year-round page transport only). |
| `FLEX_BROWSER_IDLE` | `120` | Seconds of inactivity before the fast-path Chrome closes itself (`0` keeps it running). The next request relaunches it (~5–7 s). |
| `FLEX_CHROME` | *(auto)* | Explicit path to a Chrome/Chromium/Edge binary. When unset, common install locations are probed. |
| `FLEX_AUTH` | *(empty)* | Optional Basic Auth fallback, e.g. `name:password` (comma-separated for several users). |
| `FLEX_TS_SITE` / `FLEX_TS_SECRET` | *(empty)* | Cloudflare Turnstile widget keys for the login/register forms. Empty = widget hidden and verification skipped. |

Session data, invite codes and the daily usage counter live in `data/users.db`;
the price cache in `data/webcache.db`. Both are created on first run.
Neither file contains personal data beyond the usernames you create yourself.

## Public deployment (optional)

The server binds to localhost by default. If you want it reachable from the internet
without opening ports, a common pattern is a reverse tunnel, e.g.
[Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/):

```
Visitor ─▶ Cloudflare edge (bot protection) ─▶ cloudflared connector ─▶ your machine:8124
```

In that setup you can add Turnstile to the login forms via
`FLEX_TS_SITE` / `FLEX_TS_SECRET`, and Cloudflare's Bot Fight Mode gives you edge-level
protection on top. The per-IP limiter reads `X-Forwarded-For`, so it keeps working
behind the tunnel.

## Project layout

```
webapp.py                  HTTP server: routing, auth, cache, budgets, rate limits
browser_rpc.py             Optional Chrome/CDP bridge for Google's signed GetCalendarGraph
rpc_transport.py           Google Flights page transport (URL building, ds:1 extraction)
collectors/google_flights.py   Payload decoding helpers (flight rows, TFS encoder)
web/                       Static UI (vanilla JS, no build step)
  index.html / app.js      Monthly calendar page
  day.html / day.js        Day page
  login.html / register.html / auth.js   Auth pages (+ Turnstile support)
  i18n.js                  UI translations (11 languages)
  style.css                Shared styles (dark theme, responsive)
  places.json              Airport/city suggestions (OurAirports-derived data)
```

## Privacy notes

- The calendar/price API works without any cookie; nothing about visitors is stored
  server-side beyond aggregate per-day request counters.
- Language preference is `localStorage`-only, never transmitted.
- The optional session cookie is `HttpOnly`, `SameSite=Lax` (and `Secure` behind HTTPS),
  used solely for authentication; `logout` deletes it.
- Fallback requests to Google are cookie-less single HTTP requests — no Google session,
  no tracking cookies, no NID.
- The browser fast path uses a temporary Chrome profile inside `data/` (separate from
  your own browser profile), disables extensions and sync, and is deleted on exit;
  no Google session or personal cookies are reused.

## Disclaimer

This project queries an undocumented Google Flights endpoint and is not affiliated
with, endorsed by, or supported by Google. Use it for personal, low-volume purposes;
respect Google's terms of service. The authors provide no warranty — APIs may break
at any time.
