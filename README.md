# LeadLatch — Voice-AI Lead Capture

Turn every phone call a home-service business gets into a lead it can act on.

An AI phone agent (built on [Retell](https://www.retellai.com/)) answers the call, asks what's wrong and books a time. When the call ends, Retell sends a webhook to LeadLatch. LeadLatch saves the caller, the issue, the booked slot and the full transcript as a lead. The business then works its leads from a simple dashboard: **new → contacted → booked → closed**.

Built with Python, FastAPI, SQLAlchemy, SQLite (local) / PostgreSQL (deployed), and a single-page HTML dashboard.

---

## How it works

```
Caller ──► Retell AI voice agent ──(call ended webhook)──► POST /webhook/call-ended
                                                              │  verify signature (HMAC-SHA256)
                                                              │  parse call_analysis + transcript
                                                              ▼
                                                        leads table (upsert by phone)
                                                              │
                         Dashboard  GET /  ◄── GET /leads ────┘
                         status      PATCH /leads/{id}/status
```

1. **Webhook in.** `POST /webhook/call-ended` takes the raw body. If `RETELL_SECRET` is set, it checks an HMAC-SHA256 signature of the body against the `X-Retell-Signature` header, and rejects a mismatch with 401.
2. **Tolerant parsing.** Name, phone, issue summary and booked slot come from Retell's `call_analysis`. The transcript can arrive as text or as a list of turns; turns are flattened to `ROLE: text` lines. Missing or wrong-type fields fall back to safe defaults instead of crashing the webhook.
3. **One lead per caller.** If a lead with the same phone number already exists, it is updated rather than duplicated. Calls with no phone number are always stored as new leads.
4. **Work the leads.** `GET /leads` returns the leads, newest first. `PATCH /leads/{id}/status` moves a lead through `new`, `contacted`, `booked` and `closed`. Any other status is refused with 422, and an unknown lead returns 404.
5. **Demo without a phone line.** `POST /simulate-call` adds one lead, and `POST /simulate-calls/batch?count=N` adds up to 50. They come from a library of 50 made-up calls (plumbing, HVAC, electrical, roofing, pest control, appliances, handyman), all using 555 numbers.

## API

| Method | Path | What it does |
|---|---|---|
| GET | `/` | Dashboard |
| POST | `/webhook/call-ended` | Retell call-ended webhook → creates or updates a lead |
| GET | `/leads` | All leads, newest first |
| PATCH | `/leads/{id}/status` | Body `{"status": "contacted"}` |
| POST | `/simulate-call` | Add one simulated lead |
| POST | `/simulate-calls/batch?count=N` | Add N simulated leads (1–50) |

Interactive docs: `/docs` (FastAPI / OpenAPI).

## Run it locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # SQLite by default, no setup needed
uvicorn main:app --reload --port 8000
```

Open http://localhost:8000, then fill the dashboard with demo data:
```bash
curl -X POST "http://localhost:8000/simulate-calls/batch?count=20"
```

## Deploy

`render.yaml` sets up a Render web service plus a managed PostgreSQL database. Set `RETELL_SECRET` in the Render dashboard. The app accepts `postgres://` URLs (as Render and Heroku provide them) and rewrites them to `postgresql://` for SQLAlchemy 2.x. The table is created on start-up, and older tables get the `status` and `updated_at` columns added if they are missing.

Then point the Retell agent's call-ended webhook at `https://<your-service>/webhook/call-ended`.

## Design choices
- **Upsert by phone number.** A customer who calls back shouldn't become a second lead. The latest call's details overwrite the old ones, and the lead's status is kept.
- **Never crash the webhook.** Webhook senders retry failed calls, and a parsing crash could lose a lead. Parsing falls back to defaults instead.
- **Signature check is opt-in for local development.** With `RETELL_SECRET` unset, every request is accepted, which makes local testing easy. Always set it in production.
- **One file, raw SQL through SQLAlchemy.** The project is small, so a single module keeps it easy to read. The same SQL runs on SQLite and PostgreSQL.

## Not built yet
- No login. The dashboard and the lead endpoints are open, so put them behind auth before using them with real customers.
- No calendar sync. The booked slot is stored, but not pushed to a calendar.
- No automated test suite yet.
