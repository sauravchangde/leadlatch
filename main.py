import hashlib
import hmac
import os
import random
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy import create_engine, text

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

_DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///leads.db")
# Render / Heroku ship "postgres://" — SQLAlchemy 2.x requires "postgresql://"
if _DATABASE_URL.startswith("postgres://"):
    _DATABASE_URL = _DATABASE_URL.replace("postgres://", "postgresql://", 1)

RETELL_SECRET = os.getenv("RETELL_SECRET", "")
VALID_STATUSES = {"new", "contacted", "booked", "closed"}

_engine = create_engine(
    _DATABASE_URL,
    connect_args={"check_same_thread": False} if _DATABASE_URL.startswith("sqlite") else {},
    pool_pre_ping=True,
)

# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def _existing_columns(conn) -> set[str]:
    if _DATABASE_URL.startswith("sqlite"):
        rows = conn.execute(text("PRAGMA table_info(leads)")).fetchall()
        return {r[1] for r in rows}
    rows = conn.execute(text("""
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'leads'
    """)).fetchall()
    return {r[0] for r in rows}


def _init_db() -> None:
    with _engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS leads (
                id             TEXT PRIMARY KEY,
                caller_name    TEXT NOT NULL DEFAULT 'Unknown',
                caller_phone   TEXT NOT NULL DEFAULT '',
                issue_summary  TEXT NOT NULL DEFAULT '',
                booked_slot    TEXT NOT NULL DEFAULT '',
                raw_transcript TEXT NOT NULL DEFAULT '',
                status         TEXT NOT NULL DEFAULT 'new',
                created_at     TEXT NOT NULL,
                updated_at     TEXT NOT NULL
            )
        """))
        # Migrate tables created before status/updated_at were added
        cols = _existing_columns(conn)
        if "status" not in cols:
            conn.execute(text("ALTER TABLE leads ADD COLUMN status TEXT NOT NULL DEFAULT 'new'"))
        if "updated_at" not in cols:
            conn.execute(text("ALTER TABLE leads ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''"))


@contextmanager
def _db():
    with _engine.begin() as conn:
        yield conn


# ---------------------------------------------------------------------------
# Webhook signature verification (HMAC-SHA256 over raw body)
# Set RETELL_SECRET env var to enable; omit to skip (dev mode)
# ---------------------------------------------------------------------------

def _verify_signature(raw_body: bytes, signature: str) -> bool:
    expected = hmac.new(
        RETELL_SECRET.encode(),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


# ---------------------------------------------------------------------------
# Parsing — tolerant, never crashes on missing / wrong-type fields
# ---------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_payload(payload: dict[str, Any]) -> dict[str, str]:
    analysis: dict = payload.get("call_analysis") or {}

    transcript_raw = payload.get("transcript", "")
    if isinstance(transcript_raw, list):
        transcript = "\n".join(
            f"{t.get('role', 'unknown').upper()}: {t.get('content', '')}"
            for t in transcript_raw
            if isinstance(t, dict)
        )
    else:
        transcript = str(transcript_raw or "")

    now = _now()
    return {
        "id": str(uuid.uuid4()),
        "caller_name":    str(analysis.get("caller_name")    or "Unknown"),
        "caller_phone":   str(analysis.get("caller_phone")   or ""),
        "issue_summary":  str(analysis.get("issue_summary")  or ""),
        "booked_slot":    str(analysis.get("booked_slot")    or ""),
        "raw_transcript": transcript,
        "status":         "new",
        "created_at":     now,
        "updated_at":     now,
    }


# ---------------------------------------------------------------------------
# Upsert — if a lead with the same phone already exists, update it instead
# of creating a duplicate.  Empty phone numbers are always inserted fresh.
# ---------------------------------------------------------------------------

def _upsert_lead(lead: dict[str, str]) -> dict[str, str]:
    with _db() as conn:
        if lead["caller_phone"]:
            row = conn.execute(
                text("SELECT id FROM leads WHERE caller_phone = :phone"),
                {"phone": lead["caller_phone"]},
            ).fetchone()
            if row:
                lead["id"] = row[0]
                conn.execute(
                    text("""
                        UPDATE leads
                        SET caller_name    = :caller_name,
                            issue_summary  = :issue_summary,
                            booked_slot    = :booked_slot,
                            raw_transcript = :raw_transcript,
                            updated_at     = :updated_at
                        WHERE id = :id
                    """),
                    lead,
                )
                return {**lead, "_action": "updated"}

        conn.execute(
            text("""
                INSERT INTO leads
                    (id, caller_name, caller_phone, issue_summary, booked_slot,
                     raw_transcript, status, created_at, updated_at)
                VALUES
                    (:id, :caller_name, :caller_phone, :issue_summary, :booked_slot,
                     :raw_transcript, :status, :created_at, :updated_at)
            """),
            lead,
        )
        return {**lead, "_action": "created"}


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    _init_db()
    yield


app = FastAPI(title="LeadLatch — Voice-AI Lead Capture", lifespan=lifespan)


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class CallEndedPayload(BaseModel):
    model_config = {"extra": "allow"}

    transcript: Any = None
    call_analysis: dict[str, Any] | None = None


class StatusUpdate(BaseModel):
    status: str


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def dashboard():
    with open("static/index.html") as f:
        return f.read()


@app.post("/webhook/call-ended", status_code=201)
async def webhook_call_ended(
    request: Request,
    x_retell_signature: str = Header(default=""),
):
    raw_body = await request.body()

    if RETELL_SECRET and not _verify_signature(raw_body, x_retell_signature):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    payload = await request.json()
    lead = _parse_payload(payload)
    result = _upsert_lead(lead)
    return {"status": "ok", "lead_id": result["id"], "action": result["_action"]}


@app.get("/leads")
def get_leads():
    with _db() as conn:
        rows = conn.execute(
            text("SELECT * FROM leads ORDER BY created_at DESC")
        ).fetchall()
    return [dict(r._mapping) for r in rows]


@app.patch("/leads/{lead_id}/status")
def update_status(lead_id: str, body: StatusUpdate):
    if body.status not in VALID_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"status must be one of: {', '.join(sorted(VALID_STATUSES))}",
        )
    with _db() as conn:
        row = conn.execute(
            text("SELECT id FROM leads WHERE id = :id"), {"id": lead_id}
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Lead not found")
        conn.execute(
            text("UPDATE leads SET status = :status, updated_at = :now WHERE id = :id"),
            {"status": body.status, "now": _now(), "id": lead_id},
        )
    return {"status": "ok", "lead_id": lead_id, "new_status": body.status}


# ---------------------------------------------------------------------------
# Simulated call library — 50 realistic home-service scenarios
# ---------------------------------------------------------------------------

_FAKE_PAYLOADS: list[dict] = [
    # ── Plumbing ──────────────────────────────────────────────────────────
    {"call_analysis": {"caller_name": "Maria Lopez",      "caller_phone": "512-555-0001", "issue_summary": "Kitchen sink clogged, needs urgent visit.",           "booked_slot": "2026-06-26T10:00:00-05:00"}, "transcript": [{"role":"agent","content":"Hi, HomeFixPro. How can I help?"},{"role":"user","content":"My kitchen sink is clogged bad."},{"role":"agent","content":"Name and number?"},{"role":"user","content":"Maria Lopez, 512-555-0001."},{"role":"agent","content":"Tomorrow 10 AM work?"},{"role":"user","content":"Perfect, thanks."}]},
    {"call_analysis": {"caller_name": "James Okafor",     "caller_phone": "512-555-0002", "issue_summary": "Burst pipe in basement, water everywhere.",             "booked_slot": "2026-06-25T14:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro, what's the issue?"},{"role":"user","content":"Pipe burst in my basement!"},{"role":"agent","content":"We can be there at 2 PM today. Name?"},{"role":"user","content":"James Okafor, 512-555-0002."},{"role":"agent","content":"Confirmed, James."},{"role":"user","content":"Please hurry."}]},
    {"call_analysis": {"caller_name": "Linda Park",       "caller_phone": "512-555-0003", "issue_summary": "Water heater not producing hot water.",                 "booked_slot": "2026-06-27T09:00:00-05:00"}, "transcript": [{"role":"agent","content":"Hi, HomeFixPro!"},{"role":"user","content":"No hot water, I think the heater died."},{"role":"agent","content":"Can do Friday 9 AM. Your name?"},{"role":"user","content":"Linda Park, 512-555-0003."},{"role":"agent","content":"Booked, Linda!"},{"role":"user","content":"Thank you."}]},
    {"call_analysis": {"caller_name": "Carlos Mendez",    "caller_phone": "512-555-0004", "issue_summary": "Running toilet won't stop, wasting water.",            "booked_slot": "2026-06-28T11:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro, how can I help?"},{"role":"user","content":"My toilet keeps running non-stop."},{"role":"agent","content":"Saturday 11 AM? Name?"},{"role":"user","content":"Carlos Mendez, 512-555-0004."},{"role":"agent","content":"See you then!"},{"role":"user","content":"Great."}]},
    {"call_analysis": {"caller_name": "Patricia Williams","caller_phone": "512-555-0005", "issue_summary": "Very low water pressure throughout house.",             "booked_slot": "2026-06-27T14:00:00-05:00"}, "transcript": [{"role":"agent","content":"Hi, HomeFixPro!"},{"role":"user","content":"Water pressure is almost nothing."},{"role":"agent","content":"Friday 2 PM okay? Name?"},{"role":"user","content":"Patricia Williams, 512-555-0005."},{"role":"agent","content":"Confirmed!"},{"role":"user","content":"Thank you."}]},
    {"call_analysis": {"caller_name": "Raymond Chen",     "caller_phone": "512-555-0006", "issue_summary": "Leaky bathroom faucet dripping constantly.",            "booked_slot": "2026-06-29T10:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro, what's going on?"},{"role":"user","content":"Bathroom faucet won't stop dripping."},{"role":"agent","content":"Sunday 10 AM? Your name?"},{"role":"user","content":"Raymond Chen, 512-555-0006."},{"role":"agent","content":"See you Sunday."},{"role":"user","content":"Perfect."}]},
    {"call_analysis": {"caller_name": "Tanya Robinson",   "caller_phone": "512-555-0007", "issue_summary": "Garbage disposal jammed and making noise.",             "booked_slot": "2026-06-26T16:00:00-05:00"}, "transcript": [{"role":"agent","content":"Hi, HomeFixPro!"},{"role":"user","content":"Garbage disposal is jammed."},{"role":"agent","content":"Today 4 PM? Name?"},{"role":"user","content":"Tanya Robinson, 512-555-0007."},{"role":"agent","content":"Booked!"},{"role":"user","content":"Thanks."}]},
    {"call_analysis": {"caller_name": "Derek Patel",      "caller_phone": "512-555-0008", "issue_summary": "Sump pump failed, basement flooding risk.",             "booked_slot": "2026-06-25T16:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro emergency line!"},{"role":"user","content":"Sump pump failed and it's been raining all day."},{"role":"agent","content":"4 PM today, name?"},{"role":"user","content":"Derek Patel, 512-555-0008."},{"role":"agent","content":"On our way!"},{"role":"user","content":"Please hurry."}]},
    {"call_analysis": {"caller_name": "Susan Nguyen",     "caller_phone": "512-555-0009", "issue_summary": "Shower drain slow, probable hair clog.",                "booked_slot": "2026-06-28T13:00:00-05:00"}, "transcript": [{"role":"agent","content":"Hi, HomeFixPro!"},{"role":"user","content":"Shower drains really slow, think it's clogged."},{"role":"agent","content":"Saturday 1 PM? Name?"},{"role":"user","content":"Susan Nguyen, 512-555-0009."},{"role":"agent","content":"Done!"},{"role":"user","content":"Great."}]},
    {"call_analysis": {"caller_name": "Marcus Johnson",   "caller_phone": "512-555-0010", "issue_summary": "Water softener leaking and needs replacement.",         "booked_slot": "2026-06-30T10:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro, how can I help?"},{"role":"user","content":"Water softener is leaking everywhere."},{"role":"agent","content":"Monday 10 AM works? Name?"},{"role":"user","content":"Marcus Johnson, 512-555-0010."},{"role":"agent","content":"Booked!"},{"role":"user","content":"Thanks."}]},

    # ── HVAC ──────────────────────────────────────────────────────────────
    {"call_analysis": {"caller_name": "Angela Torres",    "caller_phone": "512-555-0011", "issue_summary": "AC unit not cooling, blowing warm air.",                "booked_slot": "2026-06-26T08:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro, what's the issue?"},{"role":"user","content":"AC is running but blowing hot air."},{"role":"agent","content":"Tomorrow 8 AM. Name?"},{"role":"user","content":"Angela Torres, 512-555-0011."},{"role":"agent","content":"See you then!"},{"role":"user","content":"Thanks."}]},
    {"call_analysis": {"caller_name": "Robert Kim",       "caller_phone": "512-555-0012", "issue_summary": "Furnace not turning on in cold weather.",                "booked_slot": "2026-06-27T07:00:00-05:00"}, "transcript": [{"role":"agent","content":"Hi, HomeFixPro!"},{"role":"user","content":"Heater won't turn on and it's freezing in here."},{"role":"agent","content":"Friday 7 AM? Name?"},{"role":"user","content":"Robert Kim, 512-555-0012."},{"role":"agent","content":"We'll get you warm!"},{"role":"user","content":"Thank you."}]},
    {"call_analysis": {"caller_name": "Fatima Al-Hassan", "caller_phone": "512-555-0013", "issue_summary": "Thermostat unresponsive, temperature out of control.",   "booked_slot": "2026-06-26T12:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro, how can I help?"},{"role":"user","content":"Thermostat screen is blank and AC won't respond."},{"role":"agent","content":"Tomorrow noon? Name?"},{"role":"user","content":"Fatima Al-Hassan, 512-555-0013."},{"role":"agent","content":"Confirmed!"},{"role":"user","content":"Perfect."}]},
    {"call_analysis": {"caller_name": "Gary Thompson",    "caller_phone": "512-555-0014", "issue_summary": "Duct cleaning needed, dusty air throughout home.",       "booked_slot": "2026-06-29T09:00:00-05:00"}, "transcript": [{"role":"agent","content":"Hi, HomeFixPro!"},{"role":"user","content":"Air feels dusty, need duct cleaning."},{"role":"agent","content":"Sunday 9 AM? Your name?"},{"role":"user","content":"Gary Thompson, 512-555-0014."},{"role":"agent","content":"Booked!"},{"role":"user","content":"Thanks."}]},
    {"call_analysis": {"caller_name": "Mei-Ling Wu",      "caller_phone": "512-555-0015", "issue_summary": "Heat pump making loud grinding noise.",                  "booked_slot": "2026-06-27T15:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Heat pump is making a horrible grinding sound."},{"role":"agent","content":"Friday 3 PM? Name?"},{"role":"user","content":"Mei-Ling Wu, 512-555-0015."},{"role":"agent","content":"Confirmed!"},{"role":"user","content":"Please be prompt."}]},
    {"call_analysis": {"caller_name": "Stephen Davis",    "caller_phone": "512-555-0016", "issue_summary": "Mini-split remote broken, unit stuck on max cold.",      "booked_slot": "2026-06-28T10:00:00-05:00"}, "transcript": [{"role":"agent","content":"Hi, HomeFixPro!"},{"role":"user","content":"Mini-split remote is dead and AC is blasting on max."},{"role":"agent","content":"Saturday 10 AM? Name?"},{"role":"user","content":"Stephen Davis, 512-555-0016."},{"role":"agent","content":"See you Saturday!"},{"role":"user","content":"Great."}]},
    {"call_analysis": {"caller_name": "Keisha Brown",     "caller_phone": "512-555-0017", "issue_summary": "Air filter hasn't been changed in 2 years, needs service.","booked_slot": "2026-06-30T13:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro, what do you need?"},{"role":"user","content":"Need HVAC serviced, filter's probably disgusting."},{"role":"agent","content":"Monday 1 PM? Name?"},{"role":"user","content":"Keisha Brown, 512-555-0017."},{"role":"agent","content":"Done!"},{"role":"user","content":"Thanks."}]},
    {"call_analysis": {"caller_name": "Paul Guerrero",    "caller_phone": "512-555-0018", "issue_summary": "AC compressor tripping breaker repeatedly.",             "booked_slot": "2026-06-26T11:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"AC keeps tripping the breaker every hour."},{"role":"agent","content":"Tomorrow 11 AM? Your name?"},{"role":"user","content":"Paul Guerrero, 512-555-0018."},{"role":"agent","content":"Confirmed, Paul!"},{"role":"user","content":"Perfect."}]},

    # ── Electrical ────────────────────────────────────────────────────────
    {"call_analysis": {"caller_name": "Nancy Foster",     "caller_phone": "512-555-0019", "issue_summary": "Multiple outlets in kitchen stopped working.",           "booked_slot": "2026-06-27T10:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro, hi!"},{"role":"user","content":"Half my kitchen outlets are dead."},{"role":"agent","content":"Friday 10 AM? Name?"},{"role":"user","content":"Nancy Foster, 512-555-0019."},{"role":"agent","content":"Booked!"},{"role":"user","content":"Thanks."}]},
    {"call_analysis": {"caller_name": "Elijah Scott",     "caller_phone": "512-555-0020", "issue_summary": "Lights flickering throughout house, possible wiring issue.","booked_slot": "2026-06-28T09:00:00-05:00"}, "transcript": [{"role":"agent","content":"Hi, HomeFixPro!"},{"role":"user","content":"Lights keep flickering in every room."},{"role":"agent","content":"Saturday 9 AM? Name?"},{"role":"user","content":"Elijah Scott, 512-555-0020."},{"role":"agent","content":"See you then."},{"role":"user","content":"Great."}]},
    {"call_analysis": {"caller_name": "Brenda Walsh",     "caller_phone": "512-555-0021", "issue_summary": "Electrical panel upgrade needed, 60A to 200A.",          "booked_slot": "2026-07-01T08:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Need the panel upgraded, it's only 60 amps."},{"role":"agent","content":"Next Tuesday 8 AM? Name?"},{"role":"user","content":"Brenda Walsh, 512-555-0021."},{"role":"agent","content":"Scheduled!"},{"role":"user","content":"Perfect."}]},
    {"call_analysis": {"caller_name": "Darnell Hayes",    "caller_phone": "512-555-0022", "issue_summary": "Ceiling fan installation in master bedroom.",             "booked_slot": "2026-06-29T14:00:00-05:00"}, "transcript": [{"role":"agent","content":"Hi, HomeFixPro!"},{"role":"user","content":"Need a ceiling fan installed."},{"role":"agent","content":"Sunday 2 PM? Name?"},{"role":"user","content":"Darnell Hayes, 512-555-0022."},{"role":"agent","content":"Done!"},{"role":"user","content":"Appreciate it."}]},
    {"call_analysis": {"caller_name": "Irene Castillo",   "caller_phone": "512-555-0023", "issue_summary": "Smoke detectors beeping, need replacement.",             "booked_slot": "2026-06-26T15:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Smoke detectors beeping non-stop, driving me crazy."},{"role":"agent","content":"Today 3 PM? Name?"},{"role":"user","content":"Irene Castillo, 512-555-0023."},{"role":"agent","content":"On it!"},{"role":"user","content":"Thank you."}]},
    {"call_analysis": {"caller_name": "Trevor Mack",      "caller_phone": "512-555-0024", "issue_summary": "EV charger installation in garage.",                     "booked_slot": "2026-06-30T09:00:00-05:00"}, "transcript": [{"role":"agent","content":"Hi, HomeFixPro!"},{"role":"user","content":"Need a Level 2 EV charger installed in my garage."},{"role":"agent","content":"Monday 9 AM? Name?"},{"role":"user","content":"Trevor Mack, 512-555-0024."},{"role":"agent","content":"Confirmed!"},{"role":"user","content":"Great."}]},
    {"call_analysis": {"caller_name": "Josephine Lee",    "caller_phone": "512-555-0025", "issue_summary": "Outdoor landscape lighting stopped working.",            "booked_slot": "2026-06-28T16:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"All my outdoor lights went out last night."},{"role":"agent","content":"Saturday 4 PM? Name?"},{"role":"user","content":"Josephine Lee, 512-555-0025."},{"role":"agent","content":"Booked!"},{"role":"user","content":"Thanks."}]},
    {"call_analysis": {"caller_name": "Vincent Cruz",     "caller_phone": "512-555-0026", "issue_summary": "Whole-home generator installation quote needed.",        "booked_slot": "2026-07-02T10:00:00-05:00"}, "transcript": [{"role":"agent","content":"Hi, HomeFixPro!"},{"role":"user","content":"Want to get a whole-home generator installed."},{"role":"agent","content":"Wednesday 10 AM for a quote? Name?"},{"role":"user","content":"Vincent Cruz, 512-555-0026."},{"role":"agent","content":"See you then!"},{"role":"user","content":"Perfect."}]},

    # ── Roofing ───────────────────────────────────────────────────────────
    {"call_analysis": {"caller_name": "Dorothy Evans",    "caller_phone": "512-555-0027", "issue_summary": "Roof leaking into living room after storm.",             "booked_slot": "2026-06-25T17:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Roof is leaking right into my living room!"},{"role":"agent","content":"Emergency slot 5 PM today. Name?"},{"role":"user","content":"Dorothy Evans, 512-555-0027."},{"role":"agent","content":"On our way!"},{"role":"user","content":"Thank goodness."}]},
    {"call_analysis": {"caller_name": "Arnold Price",     "caller_phone": "512-555-0028", "issue_summary": "Several shingles missing after high winds.",              "booked_slot": "2026-06-27T11:00:00-05:00"}, "transcript": [{"role":"agent","content":"Hi, HomeFixPro!"},{"role":"user","content":"Wind storm knocked a bunch of shingles off."},{"role":"agent","content":"Friday 11 AM? Name?"},{"role":"user","content":"Arnold Price, 512-555-0028."},{"role":"agent","content":"Booked!"},{"role":"user","content":"Thanks."}]},
    {"call_analysis": {"caller_name": "Sylvia Moreno",    "caller_phone": "512-555-0029", "issue_summary": "Gutters full, need cleaning before rainy season.",        "booked_slot": "2026-06-29T08:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Gutters are full of debris, need cleaning."},{"role":"agent","content":"Sunday 8 AM? Name?"},{"role":"user","content":"Sylvia Moreno, 512-555-0029."},{"role":"agent","content":"Done!"},{"role":"user","content":"Great."}]},
    {"call_analysis": {"caller_name": "Howard Bell",      "caller_phone": "512-555-0030", "issue_summary": "Annual roof inspection for insurance documentation.",     "booked_slot": "2026-06-30T11:00:00-05:00"}, "transcript": [{"role":"agent","content":"Hi, HomeFixPro!"},{"role":"user","content":"Insurance needs a roof inspection report."},{"role":"agent","content":"Monday 11 AM? Name?"},{"role":"user","content":"Howard Bell, 512-555-0030."},{"role":"agent","content":"Confirmed!"},{"role":"user","content":"Perfect."}]},
    {"call_analysis": {"caller_name": "Cynthia Reed",     "caller_phone": "512-555-0031", "issue_summary": "Skylight leaking, water stain on ceiling.",              "booked_slot": "2026-06-28T14:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Skylight is leaking and there's a water stain spreading."},{"role":"agent","content":"Saturday 2 PM? Name?"},{"role":"user","content":"Cynthia Reed, 512-555-0031."},{"role":"agent","content":"Booked!"},{"role":"user","content":"Thank you."}]},

    # ── Pest Control ──────────────────────────────────────────────────────
    {"call_analysis": {"caller_name": "Frank Morgan",     "caller_phone": "512-555-0032", "issue_summary": "Ant infestation in kitchen, trails along counters.",     "booked_slot": "2026-06-27T12:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro, what's up?"},{"role":"user","content":"Ants everywhere in my kitchen."},{"role":"agent","content":"Friday noon? Name?"},{"role":"user","content":"Frank Morgan, 512-555-0032."},{"role":"agent","content":"We'll take care of it!"},{"role":"user","content":"Great."}]},
    {"call_analysis": {"caller_name": "Gloria Rivera",    "caller_phone": "512-555-0033", "issue_summary": "Mouse sightings in pantry, droppings found.",            "booked_slot": "2026-06-26T14:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Saw a mouse in my pantry, found droppings too."},{"role":"agent","content":"Tomorrow 2 PM? Name?"},{"role":"user","content":"Gloria Rivera, 512-555-0033."},{"role":"agent","content":"Confirmed!"},{"role":"user","content":"Please come soon."}]},
    {"call_analysis": {"caller_name": "Leonard Hayes",    "caller_phone": "512-555-0034", "issue_summary": "Cockroach infestation, seen in bathroom and kitchen.",   "booked_slot": "2026-06-25T18:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Roaches in the bathroom and kitchen, it's bad."},{"role":"agent","content":"Tonight 6 PM, last slot. Name?"},{"role":"user","content":"Leonard Hayes, 512-555-0034."},{"role":"agent","content":"See you tonight!"},{"role":"user","content":"Thank you."}]},
    {"call_analysis": {"caller_name": "Mildred Spencer",  "caller_phone": "512-555-0035", "issue_summary": "Termite damage found in basement wood beams.",           "booked_slot": "2026-06-27T08:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Found termite damage in my basement."},{"role":"agent","content":"Friday 8 AM for inspection? Name?"},{"role":"user","content":"Mildred Spencer, 512-555-0035."},{"role":"agent","content":"Booked!"},{"role":"user","content":"Thank you."}]},
    {"call_analysis": {"caller_name": "Oliver Grant",     "caller_phone": "512-555-0036", "issue_summary": "Wasp nest in attic, family can't go near it.",          "booked_slot": "2026-06-26T09:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Big wasp nest in the attic, my kids are terrified."},{"role":"agent","content":"Tomorrow 9 AM? Name?"},{"role":"user","content":"Oliver Grant, 512-555-0036."},{"role":"agent","content":"We'll remove it safely."},{"role":"user","content":"Thank you so much."}]},

    # ── Appliance Repair ──────────────────────────────────────────────────
    {"call_analysis": {"caller_name": "Phyllis Tucker",   "caller_phone": "512-555-0037", "issue_summary": "Dishwasher not draining, standing water at bottom.",    "booked_slot": "2026-06-28T12:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Dishwasher isn't draining, full of water."},{"role":"agent","content":"Saturday noon? Name?"},{"role":"user","content":"Phyllis Tucker, 512-555-0037."},{"role":"agent","content":"Done!"},{"role":"user","content":"Thanks."}]},
    {"call_analysis": {"caller_name": "Reginald Ford",    "caller_phone": "512-555-0038", "issue_summary": "Washing machine shaking violently during spin cycle.",   "booked_slot": "2026-06-27T16:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Washer is shaking and banging terribly."},{"role":"agent","content":"Friday 4 PM? Name?"},{"role":"user","content":"Reginald Ford, 512-555-0038."},{"role":"agent","content":"Confirmed!"},{"role":"user","content":"Great."}]},
    {"call_analysis": {"caller_name": "Sheila Diaz",      "caller_phone": "512-555-0039", "issue_summary": "Dryer not heating, clothes coming out still wet.",       "booked_slot": "2026-06-29T11:00:00-05:00"}, "transcript": [{"role":"agent","content":"Hi, HomeFixPro!"},{"role":"user","content":"Dryer runs but no heat, clothes stay wet."},{"role":"agent","content":"Sunday 11 AM? Name?"},{"role":"user","content":"Sheila Diaz, 512-555-0039."},{"role":"agent","content":"Booked!"},{"role":"user","content":"Thanks."}]},
    {"call_analysis": {"caller_name": "Thomas Yuen",      "caller_phone": "512-555-0040", "issue_summary": "Refrigerator not cooling, food spoiling.",               "booked_slot": "2026-06-25T15:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro emergency!"},{"role":"user","content":"Fridge stopped cooling, food is going bad!"},{"role":"agent","content":"Today 3 PM. Name?"},{"role":"user","content":"Thomas Yuen, 512-555-0040."},{"role":"agent","content":"We're coming!"},{"role":"user","content":"Hurry please."}]},
    {"call_analysis": {"caller_name": "Uma Patel",        "caller_phone": "512-555-0041", "issue_summary": "Oven not reaching set temperature, baking ruined.",     "booked_slot": "2026-06-28T15:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Oven won't get hot enough, everything's undercooked."},{"role":"agent","content":"Saturday 3 PM? Name?"},{"role":"user","content":"Uma Patel, 512-555-0041."},{"role":"agent","content":"Confirmed!"},{"role":"user","content":"Perfect."}]},
    {"call_analysis": {"caller_name": "Victor Osei",      "caller_phone": "512-555-0042", "issue_summary": "Microwave sparking and making burning smell.",           "booked_slot": "2026-06-26T13:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Microwave started sparking and smells burnt."},{"role":"agent","content":"Tomorrow 1 PM? Name?"},{"role":"user","content":"Victor Osei, 512-555-0042."},{"role":"agent","content":"We'll check it out!"},{"role":"user","content":"Thanks."}]},

    # ── Handyman / Other ──────────────────────────────────────────────────
    {"call_analysis": {"caller_name": "Wanda Fischer",    "caller_phone": "512-555-0043", "issue_summary": "Interior painting needed, 3 bedrooms.",                 "booked_slot": "2026-07-01T09:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Need 3 bedrooms painted."},{"role":"agent","content":"Tuesday 9 AM for an estimate? Name?"},{"role":"user","content":"Wanda Fischer, 512-555-0043."},{"role":"agent","content":"Booked!"},{"role":"user","content":"Thanks."}]},
    {"call_analysis": {"caller_name": "Xavier Powell",    "caller_phone": "512-555-0044", "issue_summary": "Large hole in drywall needs patching.",                  "booked_slot": "2026-06-29T13:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Big hole in my drywall from a door handle."},{"role":"agent","content":"Sunday 1 PM? Name?"},{"role":"user","content":"Xavier Powell, 512-555-0044."},{"role":"agent","content":"Done!"},{"role":"user","content":"Perfect."}]},
    {"call_analysis": {"caller_name": "Yvonne Stewart",   "caller_phone": "512-555-0045", "issue_summary": "Sprinkler system not turning on, some heads broken.",    "booked_slot": "2026-06-30T14:00:00-05:00"}, "transcript": [{"role":"agent","content":"Hi, HomeFixPro!"},{"role":"user","content":"Sprinklers won't run and two heads are broken."},{"role":"agent","content":"Monday 2 PM? Name?"},{"role":"user","content":"Yvonne Stewart, 512-555-0045."},{"role":"agent","content":"Confirmed!"},{"role":"user","content":"Great."}]},
    {"call_analysis": {"caller_name": "Zachary Coleman",  "caller_phone": "512-555-0046", "issue_summary": "Front door doesn't close properly, lock misaligned.",    "booked_slot": "2026-06-27T13:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Front door sticks and the lock won't line up."},{"role":"agent","content":"Friday 1 PM? Name?"},{"role":"user","content":"Zachary Coleman, 512-555-0046."},{"role":"agent","content":"See you then!"},{"role":"user","content":"Thanks."}]},
    {"call_analysis": {"caller_name": "Alice Romero",     "caller_phone": "512-555-0047", "issue_summary": "Cracked window pane in living room, needs replacement.", "booked_slot": "2026-06-28T11:00:00-05:00"}, "transcript": [{"role":"agent","content":"Hi, HomeFixPro!"},{"role":"user","content":"Living room window cracked, needs new glass."},{"role":"agent","content":"Saturday 11 AM? Name?"},{"role":"user","content":"Alice Romero, 512-555-0047."},{"role":"agent","content":"Booked!"},{"role":"user","content":"Thank you."}]},
    {"call_analysis": {"caller_name": "Bernard Gibson",   "caller_phone": "512-555-0048", "issue_summary": "Hardwood floor scratched and warped in dining area.",    "booked_slot": "2026-06-30T15:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Dining room floor is scratched up and warping."},{"role":"agent","content":"Monday 3 PM? Name?"},{"role":"user","content":"Bernard Gibson, 512-555-0048."},{"role":"agent","content":"Confirmed!"},{"role":"user","content":"Perfect."}]},
    {"call_analysis": {"caller_name": "Clara Hoffman",    "caller_phone": "512-555-0049", "issue_summary": "Tree branch fell on fence, needs removal and repair.",   "booked_slot": "2026-06-26T07:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Tree branch fell on my fence last night."},{"role":"agent","content":"Tomorrow 7 AM? Name?"},{"role":"user","content":"Clara Hoffman, 512-555-0049."},{"role":"agent","content":"See you bright and early!"},{"role":"user","content":"Thanks."}]},
    {"call_analysis": {"caller_name": "Dennis Huang",     "caller_phone": "512-555-0050", "issue_summary": "Deck boards rotting, full deck inspection needed.",      "booked_slot": "2026-07-02T09:00:00-05:00"}, "transcript": [{"role":"agent","content":"HomeFixPro!"},{"role":"user","content":"Deck boards are rotting through, pretty unsafe."},{"role":"agent","content":"Wednesday 9 AM? Name?"},{"role":"user","content":"Dennis Huang, 512-555-0050."},{"role":"agent","content":"Booked!"},{"role":"user","content":"Thank you."}]},
]


@app.post("/simulate-call", status_code=201)
def simulate_call():
    """Insert one random lead from the 50-call library."""
    payload = random.choice(_FAKE_PAYLOADS)
    lead = _parse_payload(payload)
    result = _upsert_lead(lead)
    return {
        "status":  "ok",
        "lead_id": result["id"],
        "action":  result["_action"],
        "lead":    lead,
    }


@app.post("/simulate-calls/batch", status_code=201)
def simulate_calls_batch(count: int = 50):
    """
    Seed the database with multiple fake leads at once.
    ?count=N  — how many to insert (1–50, default 50).
    Picks without replacement so you get variety.
    """
    count = max(1, min(count, len(_FAKE_PAYLOADS)))
    payloads = random.sample(_FAKE_PAYLOADS, count)
    results = []
    for payload in payloads:
        lead = _parse_payload(payload)
        result = _upsert_lead(lead)
        results.append({
            "lead_id": result["id"],
            "action":  result["_action"],
            "name":    lead["caller_name"],
        })
    return {"status": "ok", "seeded": len(results), "leads": results}
