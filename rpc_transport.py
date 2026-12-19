# -*- coding: utf-8 -*-
"""Google Flights page transport — reads the ds:1 payload from the search page.

2026-12-17: the RPC endpoints (GetShoppingResults, GetCalendarGraph) answer
unsigned requests with gRPC code 13 (ErrorResponse). The signature
(x-goog-batchexecute-bgr) is produced by the page's own JS; a plain HTTP
client cannot make it. The public search page is not gated that way:
  GET https://www.google.com/travel/flights?tfs=<tfs>&hl=en&gl=US&curr=EUR
Flight rows arrive inline in the page's AF_initDataCallback({key:'ds:1', ...})
blob; data[3][0] rows have the same layout as the old RPC payload ->
collectors.google_flights.parse_payload is reused as-is.

The page carries no calendar grid: fetch_price uses one page per date.
fetch_calendar_prices first tries Chrome's signed GetCalendarGraph (~60 days,
one request); without Chrome it falls back to one page per date.

Privacy: no cookies; every request is a fresh, single stdlib HTTP call.
"""
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
PARENT = os.path.dirname(HERE)
sys.path.insert(0, PARENT)

from collectors.google_flights import encode_tfs, parse_payload   # noqa: E402

PAGE_URL = "https://www.google.com/travel/flights"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36")

PAGE_ATTEMPTS = 3       # retry when the page has no ds:1 (transient throttle)
PAGE_PAUSE = 0.8        # base pause between attempts (seconds)

# AF_initDataCallback({key: 'ds:1', hash: '..', data:[...], sideChannel: {}});
_DS_BLOB = re.compile(r"AF_initDataCallback\((\{.*?\})\);", re.S)
_DS_KEY = re.compile(r"key:\s*'([^']+)'")
_DS_DATA = re.compile(r"data:(.*?), sideChannel", re.S)

# tfs max_stops: pbj stops enum 0=any, 1=nonstop, 2=one_or_fewer
_MAX_STOPS = {"0": 0, "1": 1}


def build_page_url(origin, dest, date_s, currency="EUR", mode="0"):
    """Search-page URL: tfs (protobuf) + language/currency/country."""
    tfs = encode_tfs(date_s, origin, dest,
                     max_stops=_MAX_STOPS.get(str(mode)))
    qs = urllib.parse.urlencode({"tfs": tfs, "hl": "en", "gl": "US",
                                 "curr": currency})
    return PAGE_URL + "?" + qs


def _extract_ds1(html):
    """Decodes the ds:1 blob in the page.
    Returns (payload|None, is_error_response)."""
    for m in _DS_BLOB.finditer(html):
        blob = m.group(1)
        k = _DS_KEY.search(blob)
        if not k or k.group(1) != "ds:1":
            continue
        if "ErrorResponse" in blob:
            return None, True
        d = _DS_DATA.search(blob)
        if not d:
            continue
        try:
            payload = json.loads(d.group(1))
        except ValueError:
            return None, False
        if isinstance(payload, list) and len(payload) >= 4:
            return payload, False
        # unexpected short payload (e.g. quota reply [[..],[[8,...]]])
        # is not a flight list -> treat as error (never cache "0 days")
        return None, True
    return None, False


def fetch_page_payload(origin, dest, date_s, currency="EUR", mode="0"):
    """Fetches the search page and returns its ds:1 payload. Error -> RuntimeError."""
    url = build_page_url(origin, dest, date_s, currency=currency, mode=mode)
    last = None
    for attempt in range(PAGE_ATTEMPTS):
        if attempt:
            time.sleep(PAGE_PAUSE * attempt)
        req = urllib.request.Request(url, headers={
            "User-Agent": UA,
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip",
        })
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                raw = resp.read()
                enc = (resp.headers.get("Content-Encoding") or "").lower()
                if "gzip" in enc:
                    raw = gzip.decompress(raw)
                html = raw.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code == 429 or exc.code >= 500:
                # temporary rate limit: wait a little and retry
                if attempt + 1 < PAGE_ATTEMPTS:
                    time.sleep(2.5 * (attempt + 1))
                continue
            raise
        payload, is_err = _extract_ds1(html)
        if payload is not None:
            return payload
        if is_err:
            last = RuntimeError(
                "Google ErrorResponse: no ds:1 (temporary throttle)")
        else:
            last = RuntimeError(
                "ds:1 not found (bot/consent page?)")
    raise last


def fetch_itins(origin, dest, date_s, currency="EUR", mode="0"):
    """Page -> flight list. (Used by the day page.)"""
    payload = fetch_page_payload(origin, dest, date_s,
                                 currency=currency, mode=mode)
    return parse_payload(payload)


def _cheapest_price(itins, mode):
    """Cheapest price in the flight list; stop filter re-applied defensively."""
    max_stops = _MAX_STOPS.get(str(mode))
    prices = []
    for it in itins:
        p = it.get("price")
        if not isinstance(p, (int, float)):
            continue
        if max_stops is not None and (it.get("stops_n") or 0) > max_stops:
            continue
        prices.append(p)
    return min(prices) if prices else None


def fetch_price(origin, dest, date_s, currency="EUR", mode="0"):
    """Cheapest price for one date (page transport). None = no flights."""
    payload = fetch_page_payload(origin, dest, date_s,
                                 currency=currency, mode=mode)
    return _cheapest_price(parse_payload(payload), mode)


def _browser_graph():
    """Chrome signed GetCalendarGraph bridge if available, else None."""
    try:
        import browser_rpc
    except Exception:
        return None
    try:
        return browser_rpc if browser_rpc.available() else None
    except Exception:
        return None


def fetch_calendar_prices(origin, dest, from_d, to_d,
                          currency="EUR", mode="0"):
    """Date range -> {date: cheapest price|None}.

    Primary path: Chrome's signed GetCalendarGraph (~60 days, one page).
    Without Chrome / on failure: one page per date (sequential; for
    background jobs). Raises the last error if no date could be fetched."""
    out = {}
    d = date.fromisoformat(from_d)
    end = date.fromisoformat(to_d)
    last = None
    succeeded = 0
    br = _browser_graph()
    while d <= end:
        span_end = min(end, d + timedelta(days=52))
        if br is not None:
            try:
                prices = br.calendar_graph(origin, dest, d.isoformat(),
                                           currency=currency, mode=mode)
            except Exception as exc:
                last = exc
                prices = None
            if prices is not None:
                while d <= span_end:
                    out[d.isoformat()] = prices.get(d.isoformat())
                    succeeded += 1
                    d += timedelta(days=1)
                continue
        ds = d.isoformat()
        try:
            out[ds] = fetch_price(origin, dest, ds,
                                  currency=currency, mode=mode)
            succeeded += 1
        except Exception as exc:
            out[ds] = None
            last = exc
        d += timedelta(days=1)
    if succeeded == 0 and last is not None:
        raise last
    return out
