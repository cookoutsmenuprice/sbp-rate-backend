#!/usr/bin/env python3
"""
SBP USD/PKR interbank rate backend for Nabeel's Dollar Converter.

Serves the State Bank of Pakistan (SBP) daily mark-to-market (M2M)
revaluation rate for USD/PKR -- the official interbank reference rate
Nabeel follows -- plus Buying / Selling derived from it with the fixed
open-market spread observed on 5 Dec 2026 (interbank 276.35 ->
buying 277.55 / selling 280.90, i.e. +1.20 / +4.55).

Sources, tried in order (first one that parses wins):
  1. SBP itself -- https://www.sbp.org.pk/ homepage ("USD/PKR Rates ...
     M2M Revaluation Rate" block) and the ecodata index page.
     NOTE (verified 2026-12-05): SBP sits behind Cloudflare and answers
     server fetches with HTTP 403 "Attention Required", so from a
     datacenter IP (this VM, and Render too) the direct fetch fails and
     the backend falls through. It is still attempted first, so if SBP
     ever lets the request through, SBP wins.
  2. Investify -- https://www.investify.pk/dollar-rate-in-pakistan
     Its page payload carries the SBP rate explicitly
     ("interbank": {"provider": "sbp", "day": "2026-12-04", ...
     "rates": {"USD": {"rate": 276.3531}}}), i.e. the SBP M2M rate
     republished with its date.
  3. searchable.pk -- https://searchable.pk/data/usd-pkr
     "State Bank of Pakistan (interbank closing)", headline rate plus a
     dated history, from which the date the value last changed is taken.

The response always says which source supplied the value (`source`,
`source_url`). If every live source fails, the last cached value is
served with stale=true. It never answers 500: with no cache at all the
5 Dec 2026 snapshot (276.35 / 277.55 / 280.90) is served, stale=true.

GET /health  -> {"status": "ok"} (refreshes rates first, so a
                 keep-awake ping also refreshes the data)
GET /rates   -> {"interbank", "buying", "selling", "m2m", "source",
                 "source_url", "updated_at", "first_seen_at", "checked_at",
                 "stale"}
                 "first_seen_at" is when the backend first saw this
                 updated_at date (full timestamp). The sources only publish
                 a date, so for the 4 Dec rate it is SBP's usual evening
                 publish time (23:54 PKT); for a new rate it is the real
                 time the backend first observed it.
GET /        -> service info

No secrets, no env vars. Local port 8004 (8000 video, 8001 voice,
8002 gas/wasa, 8003 apsgja); Render supplies $PORT.
"""

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from bs4 import BeautifulSoup
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

# ---------------------------------------------------------------- config

CACHE_FILE = Path(__file__).with_name("rates_cache.json")
REFRESH_MIN_SECONDS = 300          # re-check live sources at most every 5 min
REQUEST_TIMEOUT = 20.0
SPREAD_BUYING = 1.20               # 5 Dec 2026: 277.55 - 276.35
SPREAD_SELLING = 4.55              # 5 Dec 2026: 280.90 - 276.35
MIN_PLAUSIBLE = 200.0              # sanity guard: reject absurd parses
MAX_PLAUSIBLE = 400.0

# Snapshot used only when no live source and no cache exist yet.
FALLBACK = {
    "interbank": 276.35,
    "buying": 277.55,
    "selling": 280.90,
    "m2m": 276.3531,
    "source": "snapshot (5 Dec 2026)",
    "source_url": "https://www.sbp.org.pk/",
    "updated_at": "2026-12-04",
    # When this updated_at value was first seen by the backend (full timestamp).
    # The sources only publish a date, so for the 4 Dec rate this is SBP's
    # usual evening publish time; when a new date first appears, refresh()
    # stamps the real first-seen time here.
    "first_seen_at": "2026-12-04T23:54:00+05:00",
    "checked_at": None,
    "stale": True,
}

UA = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    )
}

_MONTHS = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
}

# ---------------------------------------------------------------- app

app = FastAPI(title="SBP USD/PKR Rate")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],   # the converter fetches from file:// (Origin: null)
    allow_methods=["*"],
    allow_headers=["*"],
)

_lock = threading.Lock()
_cache = dict(FALLBACK)            # in-memory cache, loaded from disk below
_cache["checked_at"] = None
_last_attempt = 0.0                # epoch of last live-check attempt


def _load_cache() -> None:
    try:
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and MIN_PLAUSIBLE <= float(data["interbank"]) <= MAX_PLAUSIBLE:
            _cache.update(data)
            _cache["stale"] = True   # loaded from disk: not freshly verified
            if not _cache.get("first_seen_at"):
                # Cache written by an older version: best estimate is SBP's
                # usual evening publish time on the rate's own date.
                _cache["first_seen_at"] = f"{_cache['updated_at']}T23:54:00+05:00"
    except Exception:
        pass


def _save_cache() -> None:
    try:
        CACHE_FILE.write_text(json.dumps(_cache, indent=2), encoding="utf-8")
    except Exception:
        pass


_load_cache()

# ---------------------------------------------------------------- helpers


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_dmy(text: str):
    """'04-Dec-2026' / 'December 4, 2026' -> '2026-12-04' (or None)."""
    m = re.search(r"(\d{1,2})-([A-Za-z]{3})-(\d{4})", text)
    if m:
        return f"{int(m.group(3)):04d}-{_MONTHS[m.group(2).title()]:02d}-{int(m.group(1)):02d}"
    m = re.search(r"([A-Za-z]+)\s+(\d{1,2}),\s+(\d{4})", text)
    if m and m.group(1)[:3].title() in _MONTHS:
        return f"{int(m.group(3)):04d}-{_MONTHS[m.group(1)[:3].title()]:02d}-{int(m.group(2)):02d}"
    return None


def _build(m2m: float, source: str, source_url: str, updated_at: str) -> dict:
    interbank = round(m2m, 2)
    return {
        "interbank": interbank,
        "buying": round(interbank + SPREAD_BUYING, 2),
        "selling": round(interbank + SPREAD_SELLING, 2),
        "m2m": m2m,
        "source": source,
        "source_url": source_url,
        "updated_at": updated_at,
        "checked_at": _now_iso(),
        "stale": False,
    }


def _check(m2m) -> bool:
    try:
        return m2m is not None and MIN_PLAUSIBLE <= float(m2m) <= MAX_PLAUSIBLE
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------- sources


def _fetch_sbp(client: httpx.Client):
    """Primary: SBP itself. Homepage M2M block, else ecodata index page."""
    for url in ("https://www.sbp.org.pk/", "https://www.sbp.org.pk/ecodata/index2.asp"):
        try:
            r = client.get(url, headers=UA, timeout=REQUEST_TIMEOUT)
        except Exception:
            continue
        if r.status_code != 200 or "Attention Required" in r.text[:2000]:
            continue  # Cloudflare bot wall (403) -- fall through
        text = BeautifulSoup(r.text, "html.parser").get_text(" ", strip=True)
        m = re.search(r"M2M Revaluation Rate\s*([0-9]+\.[0-9]+)", text)
        if not _check(m.group(1) if m else None):
            continue
        d = re.search(r"As on\s+(\d{1,2}-[A-Za-z]{3}-\d{4})", text)
        updated = _parse_dmy(d.group(1)) if d else None
        return _build(float(m.group(1)), "sbp.org.pk", url,
                      updated or datetime.now(timezone.utc).date().isoformat())
    return None


def _fetch_investify(client: httpx.Client):
    """Fallback 1: Investify republishes the SBP rate with provider 'sbp'."""
    url = "https://www.investify.pk/dollar-rate-in-pakistan"
    try:
        r = client.get(url, headers=UA, timeout=REQUEST_TIMEOUT)
    except Exception:
        return None
    if r.status_code != 200:
        return None
    flat = r.text.replace('\\"', '"')
    m = re.search(
        r'"interbank":\{"status":"[^"]*","provider":"sbp","day":"(\d{4}-\d{2}-\d{2})"',
        flat,
    )
    r2 = re.search(r'"rates":\{"USD":\{"rate":([0-9.]+)', flat)
    if m and _check(r2.group(1) if r2 else None):
        return _build(float(r2.group(1)), "investify.pk (SBP rate)", url, m.group(1))
    # Fallback within the page: JSON-LD Interbank specification + meta date.
    try:
        soup = BeautifulSoup(r.text, "html.parser")
        price = None
        for s in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(s.string or "")
            except Exception:
                continue
            stack = [data]
            while stack:
                node = stack.pop()
                if isinstance(node, dict):
                    if (node.get("@type") == "ExchangeRateSpecification"
                            and "Interbank" in str(node.get("name", ""))):
                        price = (node.get("currentExchangeRate") or {}).get("price")
                        break
                    stack.extend(node.values())
                elif isinstance(node, list):
                    stack.extend(node)
            if price:
                break
        meta = soup.find("meta", attrs={"name": "description"})
        day = _parse_dmy(meta.get("content", "")) if meta else None
        if _check(price):
            return _build(float(price), "investify.pk (SBP rate)", url,
                          day or datetime.now(timezone.utc).date().isoformat())
    except Exception:
        pass
    return None


def _fetch_searchable(client: httpx.Client):
    """Fallback 2: searchable.pk, 'State Bank of Pakistan (interbank closing)'."""
    url = "https://searchable.pk/data/usd-pkr"
    try:
        r = client.get(url, headers=UA, timeout=REQUEST_TIMEOUT)
    except Exception:
        return None
    if r.status_code != 200:
        return None
    flat = r.text.replace('\\"', '"')
    m = re.search(r'"kind":"fx","code":"USD","rate":([0-9.]+)', flat)
    if not _check(m.group(1) if m else None):
        return None
    # Dated history -> the date the value last changed.
    hist = re.findall(r'\{"date":"(\d{4}-\d{2}-\d{2})","value":([0-9.]+)\}', flat)
    updated = None
    for (d0, v0), (d1, v1) in zip(hist, hist[1:]):
        if v1 != v0:
            updated = d1
    if not updated and hist:
        updated = hist[-1][0]
    return _build(float(m.group(1)), "searchable.pk (SBP snapshot)", url,
                  updated or datetime.now(timezone.utc).date().isoformat())


def _fetch_live():
    """Try each source in order; return a fresh rates dict or None."""
    # Proxy + TLS handling: this dev VM can only reach the internet through
    # the sandbox egress proxy set in the environment, while httpx's own
    # env parsing chokes on some no_proxy entries (e.g. "[::1]" ->
    # InvalidURL "Invalid port: ':1]'") and kills every refresh. So read
    # the proxy URL explicitly and pass trust_env=False. The proxy also
    # terminates TLS with its own CA, which Python's default certifi
    # bundle does not trust -- the sandbox provides it via SSL_CERT_FILE,
    # so use that bundle when present (plain certifi default otherwise).
    # On Render there is no proxy env var and no SSL_CERT_FILE, so
    # proxy=None and verify=True: direct requests, same code, both places.
    # (The proxy URL, if any, is only ever read from the environment at
    # runtime; it is never logged or stored.)
    proxy = (
        os.environ.get("https_proxy")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("http_proxy")
        or os.environ.get("HTTP_PROXY")
        or None
    )
    verify = os.environ.get("SSL_CERT_FILE") or True
    with httpx.Client(follow_redirects=True, trust_env=False,
                      proxy=proxy, verify=verify) as client:
        for fn in (_fetch_sbp, _fetch_investify, _fetch_searchable):
            try:
                got = fn(client)
            except Exception:
                got = None
            if got:
                return got
    return None


# ---------------------------------------------------------------- refresh


def refresh(force: bool = False) -> dict:
    """Refresh the cache from live sources (throttled). Never raises."""
    global _last_attempt
    with _lock:
        now = time.time()
        if not force and now - _last_attempt < REFRESH_MIN_SECONDS and _cache.get("checked_at"):
            return _cache
        _last_attempt = now
        try:
            fresh = _fetch_live()
        except Exception:
            fresh = None
        if fresh:
            if fresh.get("updated_at") != _cache.get("updated_at"):
                # A new rate date appeared: stamp when we first saw it.
                fresh["first_seen_at"] = _now_iso()
            elif _cache.get("first_seen_at"):
                fresh["first_seen_at"] = _cache["first_seen_at"]
            _cache.update(fresh)
            _save_cache()
        else:
            # Serve the last cached value, marked stale -- never fail.
            _cache["stale"] = True
            _cache["checked_at"] = _now_iso()
            _save_cache()
        return _cache


# ---------------------------------------------------------------- routes


@app.get("/")
def root():
    return {
        "service": "sbp-rate-backend",
        "description": "Daily SBP USD/PKR interbank rate for the Dollar Converter",
        "endpoints": {"/health": "refresh + status", "/rates": "current rates"},
    }


@app.get("/health")
def health():
    refresh()  # a keep-awake ping also refreshes the data
    return {"status": "ok"}


@app.get("/rates")
def rates():
    refresh()
    return dict(_cache)
