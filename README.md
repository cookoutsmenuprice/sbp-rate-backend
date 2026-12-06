# SBP Rate Backend

Small FastAPI backend that serves the **State Bank of Pakistan (SBP) daily
USD/PKR interbank rate** (mark-to-market revaluation rate) for Nabeel's
Dollar Converter file.

- `GET /rates` → `{"interbank": 276.35, "buying": 277.55, "selling": 280.90,
  "m2m": 276.3531, "source": "investify.pk (SBP rate)",
  "source_url": "https://www.investify.pk/dollar-rate-in-pakistan",
  "updated_at": "2026-12-04", "first_seen_at": "2026-12-04T23:54:00+05:00",
  "checked_at": "2026-12-05T10:50:00+00:00",
  "stale": false}`
  - `interbank` = SBP M2M rate rounded to 2 decimals.
  - `buying` = interbank + 1.20, `selling` = interbank + 4.55 (the
    open-market spread observed on 5 Dec 2026).
  - `source` / `source_url` always say which source supplied the value.
  - `updated_at` = the date the published rate last changed.
    `first_seen_at` = when the backend first saw that date (full
    timestamp). The sources only publish a date, so for the 4 Dec rate
    this is SBP's usual evening publish time (23:54 PKT); when a new
    rate date appears, it is the real time the backend first observed
    it. The converter shows this as the rate's update time.
    `checked_at` = when the backend last checked a live source.
    `stale` = true when the value comes from cache/snapshot because
    every live source failed.
- `GET /health` → `{"status": "ok"}`. It refreshes the rates first, so a
  keep-awake ping also refreshes the data.
- `GET /` → service info.

## Sources (tried in order, first one that parses wins)

1. **SBP itself** — `https://www.sbp.org.pk/` (homepage "M2M Revaluation
   Rate" block) and `https://www.sbp.org.pk/ecodata/index2.asp`.
   Verified 2026-12-05: SBP sits behind Cloudflare and answers server
   fetches with HTTP 403, so from a datacenter IP this fails and the
   backend falls through. It is still tried first.
2. **Investify** — `https://www.investify.pk/dollar-rate-in-pakistan`,
   whose page data carries the SBP rate explicitly
   (`"interbank": {"provider": "sbp", "day": "2026-12-04", ...
   "rates": {"USD": {"rate": 276.3531}}}`).
3. **searchable.pk** — `https://searchable.pk/data/usd-pkr`
   ("State Bank of Pakistan (interbank closing)"), headline rate plus a
   dated history used to find when the value last changed.

If all three fail, the last cached value is served with `stale: true`.
With no cache at all, the 5 Dec 2026 snapshot is served
(276.35 / 277.55 / 280.90). The backend never answers 500 for `/rates`.

The SBP rate is published once per business day (evening), so the value
only changes on working days — weekends show Friday's rate, which is
correct, not stale.

## Run locally

```bash
pip install -r requirements.txt
uvicorn server:app --host 0.0.0.0 --port 8004
# then: curl http://127.0.0.1:8004/health
#        curl http://127.0.0.1:8004/rates
```

## Deploy on Render (free)

1. Create a GitHub repo (e.g. `sbp-rate-backend`) and push these 4 files:
   `server.py`, `requirements.txt`, `render.yaml`, `README.md`.
   No secrets, no `.env`, no env vars needed.
2. In Render: **New → Web Service → Build and deploy from a Git
   repository** → pick the repo.
3. Render reads `render.yaml`: free plan, build command
   `pip install -r requirements.txt`, start command
   `uvicorn server:app --host 0.0.0.0 --port $PORT`, health check `/health`.
   If it asks, confirm those values by hand.
4. Wait for "Live". Your URL is `https://sbp-rate.onrender.com`
   (name may differ if taken). Check it:
   `https://sbp-rate.onrender.com/rates` should show the SBP rate.
5. Give that URL to the Dollar Converter file (it fetches `/rates`).

## IMPORTANT: do NOT keep this one awake on the same Render account

Render free gives **~750 instance-hours per month**. Nabeel's apsgja
backend already runs always-awake on that account (~720h/month), so
there are almost no free hours left. If you add a 5-minute UptimeRobot
ping on **this** service too, the account's hours run out mid-month and
**both** services stop until next month.

So: let this service **sleep**. The first fetch after idle takes ~1 min
to wake it up, then it answers normally — and the converter already
falls back to its saved 276.35 snapshot while waiting, so nothing
breaks. Only if you want it always awake, use a **second Render
account** for this service (its own 750h) and only then add an
UptimeRobot monitor on `/health` every 5 minutes.
