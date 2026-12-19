from __future__ import annotations

import csv
from contextlib import asynccontextmanager, contextmanager
import hashlib
import html
import hmac
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from secrets import compare_digest, token_urlsafe
from typing import Any
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

from operator_lookup import lookup as lookup_operator

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
DB_PATH = Path(os.getenv("DATABASE_PATH", str(BASE_DIR / "data" / "smsgate.db")))
DIRECTORY_PATH = BASE_DIR / "operator_directory.csv"
SMSGATE_MODE = os.getenv("SMSGATE_MODE", "cloud").strip().lower()
if SMSGATE_MODE not in {"cloud", "local", "private"}:
    SMSGATE_MODE = "cloud"
DEFAULT_ROOTS = {
    "cloud": "https://api.sms-gate.app/3rdparty/v1",
    "local": "",
    "private": "",
}
SMSGATE_ROOT = os.getenv("SMSGATE_BASE_URL", DEFAULT_ROOTS[SMSGATE_MODE]).rstrip("/")
SMSGATE_USERNAME = os.getenv("SMSGATE_USERNAME", "")
SMSGATE_PASSWORD = os.getenv("SMSGATE_PASSWORD", "")
SMSGATE_ACCESS_TOKEN = os.getenv("SMSGATE_ACCESS_TOKEN", "")
SMSGATE_PUBLIC_WEBHOOK_URL = os.getenv("SMSGATE_PUBLIC_WEBHOOK_URL", "").rstrip("/")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
WEBHOOK_SIGNING_KEY = os.getenv("SMSGATE_WEBHOOK_SIGNING_KEY", "")
DASHBOARD_USER = os.getenv("DASHBOARD_USER", "admin")
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
DAILY_SEND_LIMIT = max(1, int(os.getenv("DAILY_SEND_LIMIT", "50")))
MIN_SEND_INTERVAL_SECONDS = max(0, int(os.getenv("MIN_SEND_INTERVAL_SECONDS", "5")))
WEBHOOK_MAX_AGE_SECONDS = max(30, int(os.getenv("WEBHOOK_MAX_AGE_SECONDS", "300")))
# Look up a contact's carrier automatically when it is saved (set to "false" to disable).
AUTO_OPERATOR_LOOKUP = os.getenv("AUTO_OPERATOR_LOOKUP", "true").strip().lower() not in {"0", "false", "no", "off"}
# Max contacts handled per "check all missing carriers" call, and the pause between lookups.
BULK_LOOKUP_LIMIT = max(1, int(os.getenv("BULK_LOOKUP_LIMIT", "50")))
BULK_LOOKUP_DELAY_SECONDS = max(0.0, float(os.getenv("BULK_LOOKUP_DELAY_SECONDS", "0.5")))

security = HTTPBasic()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def init_db() -> None:
    with db() as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS contacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                phone TEXT NOT NULL UNIQUE,
                consent INTEGER NOT NULL DEFAULT 0,
                consent_source TEXT,
                consent_recorded_at TEXT,
                consent_revoked_at TEXT,
                operator TEXT,
                operator_lookup_at TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider_message_id TEXT UNIQUE,
                direction TEXT NOT NULL CHECK(direction IN ('incoming','outgoing')),
                contact_id INTEGER,
                phone TEXT NOT NULL,
                message TEXT NOT NULL,
                state TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                raw_json TEXT,
                FOREIGN KEY(contact_id) REFERENCES contacts(id)
            );
            CREATE INDEX IF NOT EXISTS idx_messages_occurred_at ON messages(occurred_at DESC);
            CREATE INDEX IF NOT EXISTS idx_messages_phone ON messages(phone);
            CREATE TABLE IF NOT EXISTS operator_assignments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                contact_id INTEGER NOT NULL,
                operator TEXT NOT NULL,
                assigned_to TEXT NOT NULL DEFAULT '',
                case_reference TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'Pending'
                    CHECK(status IN ('Pending','Assigned','In Progress','Completed','Rejected')),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(contact_id) REFERENCES contacts(id)
            );
            CREATE INDEX IF NOT EXISTS idx_operator_assignments_status
                ON operator_assignments(status, updated_at DESC);
            CREATE TABLE IF NOT EXISTS operator_assignment_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                assignment_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '',
                actor TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                FOREIGN KEY(assignment_id) REFERENCES operator_assignments(id)
            );
            CREATE TABLE IF NOT EXISTS location_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                contact_id INTEGER NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                requester_name TEXT NOT NULL,
                purpose TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                responded_at TEXT,
                latitude REAL,
                longitude REAL,
                accuracy REAL,
                FOREIGN KEY(contact_id) REFERENCES contacts(id)
            );
            CREATE INDEX IF NOT EXISTS idx_location_requests_status
                ON location_requests(status, expires_at);
            CREATE TABLE IF NOT EXISTS location_request_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                request_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                FOREIGN KEY(request_id) REFERENCES location_requests(id)
            );
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS whatsapp_inbound (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                from_wa TEXT NOT NULL,
                raw_text TEXT NOT NULL,
                parsed_phone TEXT,
                valid INTEGER NOT NULL DEFAULT 0,
                reason TEXT,
                contact_id INTEGER,
                received_at TEXT NOT NULL,
                FOREIGN KEY(contact_id) REFERENCES contacts(id)
            );
            CREATE TABLE IF NOT EXISTS operator_protocols (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                operator TEXT NOT NULL UNIQUE,
                service_number TEXT NOT NULL DEFAULT '',
                response_senders_json TEXT NOT NULL DEFAULT '[]',
                request_template TEXT NOT NULL DEFAULT '',
                protocol_reference TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS telecom_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mobile TEXT NOT NULL,
                operator TEXT NOT NULL,
                case_reference TEXT NOT NULL,
                authorization_reference TEXT NOT NULL,
                requester_name TEXT NOT NULL,
                purpose TEXT NOT NULL,
                request_text TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'Draft'
                    CHECK(status IN ('Draft','Submitted','Response received','Closed','Rejected')),
                external_submission_reference TEXT NOT NULL DEFAULT '',
                created_by TEXT NOT NULL,
                submitted_by TEXT,
                submitted_at TEXT,
                response_sender TEXT,
                response_text TEXT,
                response_received_at TEXT,
                latitude REAL,
                longitude REAL,
                maps_link TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_telecom_requests_status
                ON telecom_requests(status, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_telecom_requests_mobile
                ON telecom_requests(mobile, status);
            CREATE TABLE IF NOT EXISTS telecom_request_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                request_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '',
                actor TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                FOREIGN KEY(request_id) REFERENCES telecom_requests(id)
            );
            """
        )
        # Gentle forward migrations for databases created by the initial safe build.
        cols = {row[1] for row in con.execute("PRAGMA table_info(contacts)").fetchall()}
        for name, declaration in (
            ("consent_source", "TEXT"),
            ("consent_revoked_at", "TEXT"),
            ("operator", "TEXT"),
            ("operator_lookup_at", "TEXT"),
            ("source", "TEXT DEFAULT 'dashboard'"),
        ):
            if name not in cols:
                con.execute(f"ALTER TABLE contacts ADD COLUMN {name} {declaration}")
        wa_cols = {row[1] for row in con.execute("PRAGMA table_info(whatsapp_inbound)").fetchall()}
        for name, declaration in (
            ("review_status", "TEXT NOT NULL DEFAULT 'pending'"),
            ("reviewed_by", "TEXT"),
            ("reviewed_at", "TEXT"),
            ("review_notes", "TEXT"),
        ):
            if name not in wa_cols:
                con.execute(f"ALTER TABLE whatsapp_inbound ADD COLUMN {name} {declaration}")
        # Link a case back to the approved WhatsApp intake that originated it.
        wa_cols = {row[1] for row in con.execute("PRAGMA table_info(whatsapp_inbound)").fetchall()}
        if "is_simulation" not in wa_cols:
            con.execute("ALTER TABLE whatsapp_inbound ADD COLUMN is_simulation INTEGER NOT NULL DEFAULT 0")
        telecom_cols = {row[1] for row in con.execute("PRAGMA table_info(telecom_requests)").fetchall()}
        for name, declaration in (
            ("whatsapp_inbound_id", "INTEGER"),
            ("is_simulation", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in telecom_cols:
                con.execute(f"ALTER TABLE telecom_requests ADD COLUMN {name} {declaration}")


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(title="SMSGate Consent Dashboard", version="1.4.0", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def require_dashboard_auth(credentials: HTTPBasicCredentials = Depends(security)) -> str:
    if not DASHBOARD_PASSWORD or DASHBOARD_PASSWORD in {"change-me", "replace-with-a-long-unique-password", "CHANGE_THIS_TO_A_LONG_RANDOM_PASSWORD"}:
        raise HTTPException(503, "Dashboard is locked until DASHBOARD_PASSWORD is set in .env.")
    ok_user = compare_digest(credentials.username, DASHBOARD_USER)
    ok_pass = compare_digest(credentials.password, DASHBOARD_PASSWORD)
    if not (ok_user and ok_pass):
        raise HTTPException(401, "Invalid dashboard login", headers={"WWW-Authenticate": "Basic"})
    return credentials.username


def check_same_origin(request: Request) -> None:
    """Reject cross-site browser writes; SMSGate webhook is checked separately by HMAC."""
    origin = request.headers.get("origin")
    if not origin:
        return
    try:
        parsed = urlparse(origin)
    except ValueError:
        raise HTTPException(403, "Invalid request origin.")
    expected_host = request.headers.get("host", "").lower()
    if not parsed.netloc or parsed.netloc.lower() != expected_host:
        raise HTTPException(403, "Cross-origin request blocked.")


def normalize_indian_mobile(raw: str) -> str:
    digits = re.sub(r"\D", "", raw or "")
    if digits.startswith("91") and len(digits) == 12:
        digits = digits[2:]
    if len(digits) != 10 or digits[0] not in "6789":
        raise HTTPException(400, "Enter a valid Indian 10-digit mobile number.")
    return "+91" + digits


def directory() -> list[dict[str, str]]:
    if not DIRECTORY_PATH.exists():
        return []
    with DIRECTORY_PATH.open(newline="", encoding="utf-8-sig") as f:
        return [
            {"carrier": (r.get("carrier") or "").strip(),
             "aliases": (r.get("aliases") or "").strip()}
            for r in csv.DictReader(f) if (r.get("carrier") or "").strip()
        ]


def canonical_carrier(brand: str | None) -> str | None:
    if not brand:
        return None
    needle = re.sub(r"[^a-z0-9]", "", brand.lower())
    for item in directory():
        for alias in [item["carrier"], *item["aliases"].split("|")]:
            if re.sub(r"[^a-z0-9]", "", alias.lower()) == needle:
                return item["carrier"]
    return brand.strip()


def gateway_auth() -> tuple[dict[str, str], tuple[str, str] | None]:
    headers: dict[str, str] = {"Accept": "application/json"}
    if SMSGATE_ACCESS_TOKEN:
        headers["Authorization"] = f"Bearer {SMSGATE_ACCESS_TOKEN}"
        return headers, None
    if SMSGATE_USERNAME and SMSGATE_PASSWORD:
        import base64
        basic = base64.b64encode(f"{SMSGATE_USERNAME}:{SMSGATE_PASSWORD}".encode()).decode()
        headers["Authorization"] = f"Basic {basic}"
        return headers, None
    raise HTTPException(503, "Add SMSGATE_USERNAME and SMSGATE_PASSWORD (or an access token) to .env.")


def gateway_request(method: str, path: str, **kwargs: Any) -> requests.Response:
    if not SMSGATE_ROOT:
        raise HTTPException(503, "SMSGATE_BASE_URL is missing in .env.")
    headers, _ = gateway_auth()
    headers.update(kwargs.pop("headers", {}) or {})
    try:
        return requests.request(method, f"{SMSGATE_ROOT}/{path.lstrip('/')}",
                                headers=headers, timeout=25, **kwargs)
    except requests.RequestException as exc:
        raise HTTPException(502, f"Could not reach SMSGate: {exc}") from exc


LOOKUP_NOTE = "Best-effort carrier check; Recharge's endpoint is undocumented and may change."


def run_operator_lookup(contact_id: int, phone: str) -> dict[str, Any]:
    """Look up the carrier for one contact and store it.

    Never raises: returns {"operator": <canonical carrier or None>,
    "source_brand": <brand returned by the lookup>, "error": <reason or None>}.
    """
    try:
        result = lookup_operator(phone) or {}
    except Exception as exc:  # network/parsing problems must not break callers
        result = {"operator": None, "error": str(exc)}
    brand = result.get("operator")
    if not brand:
        return {"operator": None, "source_brand": None,
                "error": result.get("error") or "No carrier returned"}
    canonical = canonical_carrier(brand)
    with db() as con:
        con.execute("UPDATE contacts SET operator=?, operator_lookup_at=? WHERE id=?",
                    (canonical, utc_now(), contact_id))
    return {"operator": canonical, "source_brand": brand, "error": None}


def response_error(response: requests.Response, action: str) -> HTTPException:
    body = (response.text or "")[:700]
    if response.status_code == 401:
        detail = f"SMSGate returned 401 for {action}. Check the Cloud username/password in SMSGate; do not use the dashboard login here."
    elif response.status_code == 403:
        detail = (f"SMSGate returned 403 for {action}. The API request reached SMSGate but access was denied. "
                  "Check account/API permissions or ask SMSGate support to inspect the 403. " + body)
    else:
        detail = f"SMSGate rejected {action} (HTTP {response.status_code}): {body}"
    return HTTPException(response.status_code, detail)


def response_json(response: requests.Response) -> dict[str, Any]:
    try:
        value = response.json()
        return value if isinstance(value, dict) else {"data": value}
    except ValueError:
        return {"raw": (response.text or "")[:500]}


class ContactCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    phone: str
    consent: bool
    consent_source: str = Field(default="", max_length=200)


class ConsentUpdate(BaseModel):
    consent: bool
    consent_source: str = Field(default="", max_length=200)


class SendRequest(BaseModel):
    contact_id: int
    message: str = Field(min_length=1, max_length=1600)
    confirm: bool


class LocationShareRequest(BaseModel):
    requester_name: str = Field(min_length=1, max_length=80)
    purpose: str = Field(min_length=5, max_length=240)


class LocationSubmission(BaseModel):
    consent: bool
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    accuracy: float = Field(gt=0, le=10000)


class WebhookSetupRequest(BaseModel):
    confirm: bool


class WhatsAppInbound(BaseModel):
    from_wa: str = Field(min_length=1, max_length=120)
    text: str = Field(min_length=1, max_length=2000)


class SettingsUpdate(BaseModel):
    supabase_url: str | None = None
    supabase_service_key: str | None = None
    whatsapp_sidecar_url: str | None = None
    whatsapp_webhook_token: str | None = None


class OperatorAssignmentCreate(BaseModel):
    contact_id: int
    operator: str = Field(min_length=1, max_length=40)
    assigned_to: str = Field(default="", max_length=100)
    case_reference: str = Field(default="", max_length=100)
    notes: str = Field(default="", max_length=1000)


class OperatorAssignmentUpdate(BaseModel):
    operator: str | None = Field(default=None, min_length=1, max_length=40)
    assigned_to: str | None = Field(default=None, max_length=100)
    case_reference: str | None = Field(default=None, max_length=100)
    notes: str | None = Field(default=None, max_length=1000)
    status: str | None = None


class OperatorProtocolCreate(BaseModel):
    operator: str = Field(min_length=2, max_length=40)
    service_number: str = Field(min_length=3, max_length=30)
    response_senders: list[str] = Field(default_factory=list, max_length=20)
    request_template: str = Field(min_length=1, max_length=1000)
    protocol_reference: str = Field(min_length=3, max_length=500)
    notes: str = Field(default="", max_length=1000)


class TelecomRequestCreate(BaseModel):
    mobile: str
    operator: str = Field(min_length=2, max_length=40)
    case_reference: str = Field(min_length=2, max_length=100)
    authorization_reference: str = Field(min_length=2, max_length=150)
    requester_name: str = Field(min_length=2, max_length=100)
    purpose: str = Field(min_length=10, max_length=500)
    confirm_authorized: bool
    whatsapp_inbound_id: int | None = None


class TelecomRequestSubmit(BaseModel):
    external_submission_reference: str = Field(min_length=2, max_length=150)
    confirm_submitted: bool


class WhatsAppReviewUpdate(BaseModel):
    decision: str = Field(pattern="^(approved|rejected)$")
    notes: str = Field(default="", max_length=500)


ASSIGNMENT_STATUSES = {"Pending", "Assigned", "In Progress", "Completed", "Rejected"}


def normalize_operator_sender(raw: str) -> str:
    """Normalize a numeric sender number or an alphanumeric sender ID."""
    value = (raw or "").strip()
    if not value or len(value) > 32 or not re.fullmatch(r"[A-Za-z0-9+(). _-]+", value):
        raise HTTPException(400, "Each operator response sender must be a specific phone number or sender ID.")
    if re.fullmatch(r"[+().\s-]*\d[+().\s\d-]*", value):
        digits = re.sub(r"\D", "", value)
        if len(digits) < 4 or len(digits) > 15:
            raise HTTPException(400, "Numeric operator sender IDs must contain 4–15 digits.")
        return digits
    return re.sub(r"[^A-Za-z0-9]", "", value).upper()


def operator_request_preview(template: str, mobile: str, case_reference: str) -> str:
    digits = re.sub(r"\D", "", mobile)
    local = digits[-10:]
    return (template.replace("{num}", "91" + local)
                    .replace("{mobile}", local)
                    .replace("{case_reference}", case_reference))


def parse_operator_reply_location(message: str) -> tuple[float | None, float | None, str | None]:
    """Parse a coordinate pair and validate geographic bounds before storing it."""
    text = message or ""
    maps_match = re.search(r"https?://(?:www\.)?google\.[^\s]+?(?:q=|@)(-?\d{1,2}\.\d{3,}),\s*(-?\d{1,3}\.\d{3,})", text, re.I)
    lat_match = re.search(r"\b(?:lat|latitude)\s*[:=]?\s*(-?\d{1,2}\.\d{3,})", text, re.I)
    lng_match = re.search(r"\b(?:lon|long|longitude|lng)\s*[:=]?\s*(-?\d{1,3}\.\d{3,})", text, re.I)
    if maps_match:
        lat, lng = float(maps_match.group(1)), float(maps_match.group(2))
    elif lat_match and lng_match:
        lat, lng = float(lat_match.group(1)), float(lng_match.group(1))
    else:
        return None, None, None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None, None, None
    link = f"https://www.openstreetmap.org/?mlat={lat:.6f}&mlon={lng:.6f}#map=16/{lat:.6f}/{lng:.6f}"
    return lat, lng, link


def mobile_candidates_in_reply(message: str) -> list[str]:
    text = message or ""
    candidates = []
    tagged = re.search(r"(?:MOB|MSISDN)\s*[:\-]?\s*(\d{10,13})", text, re.I)
    if tagged:
        candidates.append(tagged.group(1)[-10:])
    candidates.extend(number[-10:] for number in re.findall(r"(?<!\d)(?:\+?91[-\s]?)?[6-9]\d{9}(?!\d)", text))
    result = []
    for candidate in candidates:
        if re.fullmatch(r"[6-9]\d{9}", candidate) and candidate not in result:
            result.append(candidate)
    return result


def record_operator_reply(sender: str, message: str, occurred_at: str) -> None:
    """Correlate only submitted cases and only from an explicitly allowlisted sender."""
    try:
        sender_key = normalize_operator_sender(sender)
    except HTTPException:
        return
    with db() as con:
        protocols = con.execute("SELECT * FROM operator_protocols").fetchall()
        matching_operators = set()
        for protocol in protocols:
            try:
                allowed = json.loads(protocol["response_senders_json"] or "[]")
            except (TypeError, json.JSONDecodeError):
                allowed = []
            # Only the operator's explicitly documented reply sender IDs are trusted.
            for item in allowed:
                try:
                    item_key = normalize_operator_sender(str(item))
                except HTTPException:
                    continue
                # Long international/local forms compare by their final 10 digits.
                compare_sender = sender_key
                if item_key.isdigit() and sender_key.isdigit() and len(item_key) >= 10 and len(sender_key) >= 10:
                    item_key, compare_sender = item_key[-10:], sender_key[-10:]
                if item_key and item_key == compare_sender:
                    matching_operators.add(protocol["operator"])
        # A shared shortcode/sender across carriers is ambiguous; never pick the first.
        if len(matching_operators) != 1:
            return
        matched_operator = next(iter(matching_operators))

        candidates = mobile_candidates_in_reply(message)
        if not candidates:
            return
        matches = []
        for candidate in candidates:
            rows = con.execute(
                "SELECT * FROM telecom_requests WHERE mobile=? AND operator=? AND status='Submitted'",
                ("+91" + candidate, matched_operator),
            ).fetchall()
            matches.extend(rows)
        unique = {row["id"]: row for row in matches}
        if len(unique) != 1:
            return  # Ambiguous or no match: do not guess.
        request_row = next(iter(unique.values()))
        lat, lng, link = parse_operator_reply_location(message)
        con.execute(
            "UPDATE telecom_requests SET status='Response received', response_sender=?, response_text=?, "
            "response_received_at=?, latitude=?, longitude=?, maps_link=?, updated_at=? WHERE id=?",
            (sender, message[:4000], occurred_at or utc_now(), lat, lng, link, utc_now(), request_row["id"]),
        )
        con.execute(
            "INSERT INTO telecom_request_audit(request_id,action,details,actor,occurred_at) VALUES(?,?,?,?,?)",
            (request_row["id"], "Operator reply received", "Matched to allowlisted sender " + sender[:80], "SMSGate webhook", utc_now()),
        )


@app.get("/api/operator-protocols")
def list_operator_protocols(_: str = Depends(require_dashboard_auth)):
    with db() as con:
        rows = con.execute("SELECT * FROM operator_protocols ORDER BY operator COLLATE NOCASE").fetchall()
    result = []
    for row in rows:
        item = dict(row)
        try:
            item["response_senders"] = json.loads(item.pop("response_senders_json") or "[]")
        except (TypeError, json.JSONDecodeError):
            item["response_senders"] = []
            item.pop("response_senders_json", None)
        result.append(item)
    return result


@app.post("/api/operator-protocols")
def save_operator_protocol(payload: OperatorProtocolCreate, request: Request,
                            actor: str = Depends(require_dashboard_auth)):
    check_same_origin(request)
    operator = None
    service_number = normalize_operator_sender(payload.service_number)
    senders = sorted({normalize_operator_sender(x) for x in payload.response_senders if x.strip()})
    if not senders:
        raise HTTPException(400, "Add at least one documented operator reply sender. Do not guess this value.")
    if "{num}" not in payload.request_template and "{mobile}" not in payload.request_template:
        raise HTTPException(400, "Request template must include {num} or {mobile} as the target-number placeholder.")
    now = utc_now()
    with db() as con:
        con.execute(
            "INSERT INTO operator_protocols(operator,service_number,response_senders_json,request_template,protocol_reference,notes,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(operator) DO UPDATE SET service_number=excluded.service_number, "
            "response_senders_json=excluded.response_senders_json, request_template=excluded.request_template, "
            "protocol_reference=excluded.protocol_reference, notes=excluded.notes, updated_at=excluded.updated_at",
            (operator, service_number, json.dumps(senders), payload.request_template.strip(),
             payload.protocol_reference.strip(), payload.notes.strip(), now, now),
        )
        row = con.execute("SELECT id FROM operator_protocols WHERE operator=?", (operator,)).fetchone()
    return {"status": "saved", "id": row["id"], "operator": operator,
            "note": "Saved for request preparation and reply verification only. This app does not dispatch telecom location requests."}


@app.delete("/api/operator-protocols/{protocol_id}")
def delete_operator_protocol(protocol_id: int, request: Request,
                             _: str = Depends(require_dashboard_auth)):
    check_same_origin(request)
    with db() as con:
        row = con.execute("SELECT operator FROM operator_protocols WHERE id=?", (protocol_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Operator protocol not found.")
        con.execute("DELETE FROM operator_protocols WHERE id=?", (protocol_id,))
    return {"status": "deleted", "operator": row["operator"]}


@app.get("/api/telecom-requests")
def list_telecom_requests(_: str = Depends(require_dashboard_auth)):
    with db() as con:
        rows = con.execute("SELECT * FROM telecom_requests ORDER BY id DESC LIMIT 300").fetchall()
    return [dict(row) for row in rows]


@app.post("/api/telecom-requests")
def create_telecom_request(payload: TelecomRequestCreate, request: Request,
                           actor: str = Depends(require_dashboard_auth)):
    check_same_origin(request)
    if not payload.confirm_authorized:
        raise HTTPException(400, "Confirm that this is an authorised case and that you may record it.")
    mobile = normalize_indian_mobile(payload.mobile)
    operator = canonical_carrier(payload.operator) or payload.operator.strip()
    with db() as con:
        source_intake = None
        if payload.whatsapp_inbound_id is not None:
            source_intake = con.execute(
                "SELECT * FROM whatsapp_inbound WHERE id=?", (payload.whatsapp_inbound_id,)
            ).fetchone()
            if not source_intake:
                raise HTTPException(404, "Linked WhatsApp intake was not found.")
            if not source_intake["valid"] or source_intake["parsed_phone"] != mobile:
                raise HTTPException(400, "The selected WhatsApp intake does not match this validated mobile number.")
            if source_intake["review_status"] != "approved":
                raise HTTPException(409, "Approve the WhatsApp intake before creating its case draft.")
        protocol = con.execute("SELECT * FROM operator_protocols WHERE operator=?", (operator,)).fetchone()
        if not protocol:
            raise HTTPException(400, "Save the operator's documented protocol before creating its request.")
        preview = operator_request_preview(protocol["request_template"], mobile, payload.case_reference.strip())
        now = utc_now()
        cur = con.execute(
            "INSERT INTO telecom_requests(mobile,operator,case_reference,authorization_reference,requester_name,purpose,request_text,status,created_by,created_at,updated_at,whatsapp_inbound_id,is_simulation) "
            "VALUES(?,?,?,?,?,?,?,'Draft',?,?,?,?,0)",
            (mobile, operator, payload.case_reference.strip(), payload.authorization_reference.strip(),
             payload.requester_name.strip(), payload.purpose.strip(), preview, actor, now, now,
             payload.whatsapp_inbound_id),
        )
        request_id = cur.lastrowid
        audit_detail = "Case and authorization references recorded; no request transmitted."
        if source_intake:
            audit_detail += f" Originated from approved WhatsApp intake #{source_intake['id']}."
            con.execute(
                "UPDATE whatsapp_inbound SET review_status='case_created', reviewed_by=?, reviewed_at=?, review_notes=? WHERE id=?",
                (actor, now, f"Linked to telecom request #{request_id}", source_intake["id"]),
            )
        con.execute(
            "INSERT INTO telecom_request_audit(request_id,action,details,actor,occurred_at) VALUES(?,?,?,?,?)",
            (request_id, "Draft created", audit_detail, actor, now),
        )
        row = con.execute("SELECT * FROM telecom_requests WHERE id=?", (request_id,)).fetchone()
    return dict(row)




# ================= Closed synthetic operator exchange simulator =================
SMS_OPERATOR_EXCHANGE_SIMULATION_PATCH_VERSION = "1.0.0"


def ensure_operator_exchange_simulation_schema() -> None:
    """Create a separate simulation ledger; never alter real case status/location fields."""
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS operator_exchange_simulations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telecom_request_id INTEGER NOT NULL,
                sms_intake_id INTEGER NOT NULL,
                operator TEXT NOT NULL,
                target_mobile_suffix TEXT NOT NULL,
                simulated_request TEXT NOT NULL,
                simulated_reply TEXT NOT NULL,
                mock_cell_id TEXT NOT NULL,
                mock_location_label TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'SIMULATED_REPLY_RECEIVED',
                is_simulation INTEGER NOT NULL DEFAULT 1 CHECK(is_simulation=1),
                created_by TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        con.execute("""
            CREATE INDEX IF NOT EXISTS idx_operator_exchange_sim_case
            ON operator_exchange_simulations(telecom_request_id, id DESC)
        """)


@app.post("/api/telecom-requests/{request_id}/simulate-exchange")
def simulate_operator_exchange(request_id: int, request: Request,
                               actor: str = Depends(require_dashboard_auth)):
    """Create a synthetic carrier request/reply for UI and workflow testing only.

    No SMS gateway, carrier, external API, or network endpoint is called.
    The mock result is a non-geographic fixture label, not coordinates.
    """
    check_same_origin(request)
    ensure_sms_workflow_schema()
    ensure_operator_exchange_simulation_schema()

    with db() as con:
        case = con.execute(
            "SELECT * FROM telecom_requests WHERE id=?", (request_id,)
        ).fetchone()
        if not case:
            raise HTTPException(404, "Case record not found.")
        if case["sms_intake_id"] is None:
            raise HTTPException(409, "Only SMS-linked cases can run this simulation.")
        intake = con.execute(
            "SELECT * FROM sms_intake WHERE id=?", (case["sms_intake_id"],)
        ).fetchone()
        if not intake:
            raise HTTPException(409, "Linked SMS intake was not found.")
        detected = intake["operator"] if "operator" in intake.keys() else None
        if not detected:
            raise HTTPException(409, "Run automatic carrier detection before simulating the operator exchange.")

        canonical = canonical_carrier(detected) or str(detected).strip()
        key = canonical.casefold()
        aliases = {
            "jio": "Jio", "reliance jio": "Jio",
            "airtel": "Airtel", "bharti airtel": "Airtel",
            "vi": "Vi", "vodafone idea": "Vi", "idea": "Vi", "vodafone": "Vi",
            "bsnl": "BSNL", "bharat sanchar nigam limited": "BSNL",
        }
        operator = aliases.get(key)
        if not operator:
            raise HTTPException(409, f"No synthetic demo fixture exists for detected operator '{canonical}'. No request was sent.")

        case_ref = str(case["case_reference"] or f"CASE-{request_id}")
        intake_code = str(intake["intake_code"] or f"SMS-{intake['id']}")
        # These are deliberately invented demo tokens, NOT carrier commands.
        request_tokens = {
            "Jio": "SIM-ONLY/JIO/REQUEST",
            "Airtel": "SIM-ONLY/AIRTEL/REQUEST",
            "Vi": "SIM-ONLY/VI/REQUEST",
            "BSNL": "SIM-ONLY/BSNL/REQUEST",
        }
        simulated_request = (
            f"{request_tokens[operator]} | CASE={case_ref} | INTAKE={intake_code} "
            f"| TARGET=***{str(intake['target_mobile'])[-4:]} | NOT-TRANSMITTED"
        )
        mock_cell = f"SIM-{operator.upper().replace(' ', '-')}-CELL-{request_id:06d}"
        mock_location = f"SIMULATED-{operator.upper().replace(' ', '-')}-AREA-{request_id:06d}"
        simulated_reply = (
            f"SIMULATED OPERATOR REPLY | NETWORK={operator.upper()} | CASE={case_ref} "
            f"| CELL_ID={mock_cell} | LOCATION={mock_location} "
            f"| RESULT=SIMULATION_ONLY | NO_REAL_LOCATION"
        )

        # Parse the synthetic reply just as the real workflow would parse a response.
        parsed = {}
        for part in simulated_reply.split("|"):
            if "=" in part:
                name, value = part.strip().split("=", 1)
                parsed[name.strip()] = value.strip()
        if parsed.get("RESULT") != "SIMULATION_ONLY" or not parsed.get("CELL_ID") or not parsed.get("LOCATION"):
            raise HTTPException(500, "Synthetic reply parser validation failed.")

        created_at = utc_now()
        cur = con.execute(
            """INSERT INTO operator_exchange_simulations
               (telecom_request_id,sms_intake_id,operator,target_mobile_suffix,
                simulated_request,simulated_reply,mock_cell_id,mock_location_label,
                status,is_simulation,created_by,created_at)
               VALUES(?,?,?,?,?,?,?,?, 'SIMULATED_REPLY_RECEIVED',1,?,?)""",
            (request_id, intake["id"], operator, str(intake["target_mobile"])[-4:],
             simulated_request, simulated_reply, parsed["CELL_ID"], parsed["LOCATION"],
             actor, created_at),
        )
        simulation_id = cur.lastrowid
        audit_details = (
            f"SIMULATION ONLY. Synthetic {operator} request token created and a mock reply parsed. "
            "No SMS was sent, no operator/external service was contacted, and no geographic location was obtained."
        )
        con.execute(
            "INSERT INTO telecom_request_audit(request_id,action,details,actor,occurred_at) VALUES(?,?,?,?,?)",
            (request_id, "SIMULATION: operator exchange completed", audit_details, actor, created_at),
        )
        sms_intake_audit(
            con, intake["id"], "SIMULATION: mock operator reply parsed",
            f"Simulation #{simulation_id}; {operator}; {parsed['CELL_ID']}; {parsed['LOCATION']}. No external request was sent.",
            actor,
        )
        saved = dict(con.execute(
            "SELECT * FROM operator_exchange_simulations WHERE id=?", (simulation_id,)
        ).fetchone())

    return {
        "status": "simulation_complete",
        "warning": "SIMULATION ONLY — no real SMS, operator, subscriber location, or external service was involved.",
        "simulation": saved,
        "operator": operator,
        "request_text": simulated_request,
        "reply_text": simulated_reply,
        "mock_cell_id": parsed["CELL_ID"],
        "mock_location_label": parsed["LOCATION"],
        "coordinates": None,
        "external_contacted": False,
    }



# ================= SMS-intake-first closed operator simulation v1.1 =================
SMS_INTAKE_FIRST_SIMULATION_PATCH_VERSION = "1.1.0"
SMS_OPERATOR_MASTER_TEMPLATE_SIMULATION_VERSION = "1.2.0"
SMS_OPERATOR_MOCK_REPLY_DELIVERY_VERSION = "1.3.0"
SMS_OPERATOR_STRUCTURED_MOCK_REPLY_VERSION = "1.4.0"


def ensure_sms_intake_operator_simulation_schema() -> None:
    """Keep simulations and their mock-SMS delivery metadata separate from cases."""
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS sms_intake_operator_simulations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sms_intake_id INTEGER NOT NULL,
                operator TEXT NOT NULL,
                target_mobile_suffix TEXT NOT NULL,
                simulated_request TEXT NOT NULL,
                simulated_reply TEXT NOT NULL,
                mock_cell_id TEXT NOT NULL,
                mock_area_label TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'SIMULATED_REPLY_RECEIVED',
                is_simulation INTEGER NOT NULL DEFAULT 1 CHECK(is_simulation=1),
                created_by TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        con.execute("""
            CREATE INDEX IF NOT EXISTS idx_sms_intake_operator_simulations
            ON sms_intake_operator_simulations(sms_intake_id, id DESC)
        """)
        columns = {row[1] for row in con.execute(
            "PRAGMA table_info(sms_intake_operator_simulations)"
        ).fetchall()}
        for name, declaration in (
            ("mock_reply_sms_to_masked", "TEXT"),
            ("mock_reply_sms_provider_id", "TEXT"),
            ("mock_reply_sms_state", "TEXT"),
            ("mock_reply_sms_sent_at", "TEXT"),
            ("mock_reply_sms_error", "TEXT"),
            ("mock_reply_whatsapp_to_masked", "TEXT"),
            ("mock_reply_whatsapp_state", "TEXT"),
            ("mock_reply_whatsapp_sent_at", "TEXT"),
            ("mock_reply_whatsapp_error", "TEXT"),
        ):
            if name not in columns:
                con.execute(f"ALTER TABLE sms_intake_operator_simulations ADD COLUMN {name} {declaration}")


def _simulation_mask_phone(value: str) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    return "***" + digits[-4:] if digits else "unavailable"


@app.post("/api/sms-intake/{intake_id}/simulate-exchange")
def simulate_sms_intake_operator_exchange(intake_id: int, request: Request,
                                          actor: str = Depends(require_dashboard_auth)):
    """Run a local operator simulation and reply to the original intake channel.

    This never sends the operator command. SMS intakes receive a labelled mock SMS
    at the connected gateway handset; WhatsApp intakes receive the same mock reply
    in the original WhatsApp chat. Neither reply contains real location data.
    """
    import json
    import os

    check_same_origin(request)
    ensure_sms_workflow_schema()
    ensure_sms_intake_operator_simulation_schema()

    with db() as con:
        intake = con.execute("SELECT * FROM sms_intake WHERE id=?", (intake_id,)).fetchone()
        source_message = None
        source_whatsapp = None
        if intake and (intake["source_channel"] or "sms") == "whatsapp":
            source_whatsapp = con.execute(
                "SELECT from_wa FROM whatsapp_inbound WHERE id=?",
                (intake["whatsapp_inbound_id"],),
            ).fetchone()
        elif intake and intake["source_message_id"]:
            source_message = con.execute(
                "SELECT raw_json FROM messages WHERE id=? AND direction='incoming'",
                (intake["source_message_id"],),
            ).fetchone()
    if not intake:
        raise HTTPException(404, "SMS intake not found.")
    if intake["status"] == "Rejected":
        raise HTTPException(409, "This intake was rejected and cannot be simulated.")

    detected = intake["operator"] if "operator" in intake.keys() else None
    if not detected:
        detection = detect_sms_intake_operator(intake_id, request, actor)
        detected = detection.get("operator")
    if not detected:
        raise HTTPException(409, "Carrier could not be detected. Retry the carrier lookup before simulation.")

    canonical = canonical_carrier(detected) or str(detected).strip()
    aliases = {
        "jio": "Jio", "reliance jio": "Jio",
        "airtel": "Airtel", "bharti airtel": "Airtel",
        "vi": "Vi", "vodafone idea": "Vi", "idea": "Vi", "vodafone": "Vi",
        "bsnl": "BSNL", "bharat sanchar nigam limited": "BSNL",
    }
    operator = aliases.get(canonical.casefold())
    if not operator:
        raise HTTPException(409, f"No demo fixture exists for detected carrier '{canonical}'.")

    intake_code = str(intake["intake_code"] or f"SMS-{intake_id}")
    mobile_suffix = re.sub(r"\D", "", str(intake["target_mobile"]))[-4:]
    with db() as con:
        run_number = con.execute(
            "SELECT COUNT(*) FROM sms_intake_operator_simulations WHERE sms_intake_id=?",
            (intake_id,),
        ).fetchone()[0] + 1

        master_operator_templates = {
            "Jio": "{num}", "Airtel": "{num}",
            "Vi": "CEL {num}", "BSNL": "Getloc {num}",
        }
        master_template = master_operator_templates[operator]
        rendered_message = master_template.replace("{num}", f"***{mobile_suffix}")
        simulated_destination = f"SIMULATED-{operator.upper().replace(' ', '-')}-DESTINATION-NOT-CONFIGURED"
        simulated_request = (
            f"MASTER_TEMPLATE={master_template} | RENDERED_MESSAGE={rendered_message} "
            f"| DESTINATION={simulated_destination} | INTAKE={intake_code} "
            "| NOT-TRANSMITTED | SIMULATION-ONLY"
        )
        network_slug = operator.upper().replace(" ", "-")
        mock_cell_id = f"SIM-{network_slug}-CELL-{intake_id:06d}-{run_number:03d}"
        mock_area_label = f"SIMULATED-{network_slug}-AREA-{intake_id:06d}-{run_number:03d}"
        # All identifier-like fields below are deliberately invalid synthetic fixtures.
        # Coordinates are the Null Island test marker, never a subscriber/device location.
        request_ref = f"SIM-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{intake_id:06d}-{run_number:03d}"
        simulated_reply = (
            "SIMULATION ONLY — NOT AN OPERATOR RESPONSE\n"
            f"MOB ***{mobile_suffix}\n"
            f"L. Act. SIMULATED {utc_now()}\n"
            f"CGI SIM-404-97-0-{intake_id:06d}-{run_number:03d}\n"
            "VLR SIM-000000000000\n"
            "IMEI 000000000000000 (SYNTHETIC)\n"
            "IMSI 000000000000000 (SYNTHETIC)\n"
            "Lat 0.00000\n"
            "Long 0.00000\n"
            "https://maps.google.com/maps?q=0.00000,0.00000\n"
            "LBS Type:C (SIMULATED)\n"
            f"Request ID:{request_ref}\n"
            f"Area {mock_area_label}\n"
            f"Cell ID {mock_cell_id}\n"
            "RESULT=SIMULATION_ONLY | NO_REAL_LOCATION | NOT_FROM_OPERATOR"
        )
        if (
            "SIMULATION ONLY" not in simulated_reply
            or "NOT AN OPERATOR RESPONSE" not in simulated_reply
            or "Lat 0.00000" not in simulated_reply
            or "Long 0.00000" not in simulated_reply
            or "IMEI 000000000000000 (SYNTHETIC)" not in simulated_reply
            or "IMSI 000000000000000 (SYNTHETIC)" not in simulated_reply
            or "RESULT=SIMULATION_ONLY" not in simulated_reply
            or not mock_cell_id or not mock_area_label
        ):
            raise HTTPException(500, "Structured synthetic reply validation failed.")
        parsed = {"RESULT": "SIMULATION_ONLY", "CELL_ID": mock_cell_id, "AREA": mock_area_label}

        created_at = utc_now()
        cur = con.execute(
            """INSERT INTO sms_intake_operator_simulations
               (sms_intake_id,operator,target_mobile_suffix,simulated_request,simulated_reply,
                mock_cell_id,mock_area_label,status,is_simulation,created_by,created_at)
               VALUES(?,?,?,?,?,?,?,'SIMULATED_REPLY_RECEIVED',1,?,?)""",
            (intake_id, operator, mobile_suffix, simulated_request, simulated_reply, mock_cell_id,
             mock_area_label, actor, created_at),
        )
        simulation_id = cur.lastrowid

    source_channel = (intake["source_channel"] or "sms").lower()
    if source_channel == "whatsapp":
        # WhatsApp intake replies go back to the WhatsApp sender JID, never to
        # the target mobile number contained in that person's message.
        destination_raw = str(source_whatsapp["from_wa"] if source_whatsapp else "").strip()
        delivery = {
            "channel": "whatsapp", "status": "skipped", "to_masked": _simulation_mask_phone(destination_raw),
            "state": "Not sent", "error": None,
            "note": "Original WhatsApp sender was unavailable; no reply was sent.",
        }
        try:
            if not destination_raw:
                raise ValueError("Original WhatsApp sender is missing; mock reply was not sent.")
            base = wa_sidecar()
            token = get_setting("whatsapp_webhook_token", "") or ""
            if not base or not token:
                raise ValueError("WhatsApp sidecar URL or webhook token is not configured.")
            response = requests.post(
                f"{base}/send", json={"to": destination_raw, "text": simulated_reply},
                timeout=20, headers={"X-Token": token},
            )
            if response.status_code not in (200, 201, 202):
                raise RuntimeError(f"WhatsApp sidecar rejected the mock reply (HTTP {response.status_code}).")
            wa_result = response_json(response)
            sent_at = utc_now()
            wa_state = str(wa_result.get("status") or "sent")
            delivery = {
                "channel": "whatsapp", "status": "accepted",
                "to_masked": _simulation_mask_phone(destination_raw),
                "state": wa_state, "error": None,
                "note": "The clearly labelled fictional mock reply was accepted by the WhatsApp sidecar for the original WhatsApp sender.",
            }
            with db() as con:
                con.execute(
                    """UPDATE sms_intake_operator_simulations
                       SET mock_reply_whatsapp_to_masked=?,mock_reply_whatsapp_state=?,
                           mock_reply_whatsapp_sent_at=?,mock_reply_whatsapp_error=NULL WHERE id=?""",
                    (delivery["to_masked"], wa_state, sent_at, simulation_id),
                )
        except Exception as exc:
            error_text = str(getattr(exc, "detail", None) or exc)[:700]
            delivery = {
                "channel": "whatsapp", "status": "failed" if destination_raw else "skipped",
                "to_masked": _simulation_mask_phone(destination_raw),
                "state": "Not sent", "error": error_text, "note": error_text,
            }
            with db() as con:
                con.execute(
                    """UPDATE sms_intake_operator_simulations
                       SET mock_reply_whatsapp_to_masked=?,mock_reply_whatsapp_state='Not sent',
                           mock_reply_whatsapp_error=? WHERE id=?""",
                    (delivery["to_masked"], error_text, simulation_id),
                )
    else:
        # Obtain the SMSGate handset number from the source SMS webhook's
        # recipient field. Existing SMS behaviour is intentionally unchanged.
        envelope = {}
        try:
            if source_message and source_message["raw_json"]:
                envelope = json.loads(source_message["raw_json"])
        except (TypeError, ValueError):
            envelope = {}
        inbound_payload = envelope.get("payload") if isinstance(envelope.get("payload"), dict) else {}
        configured_reply_to = os.getenv("SMSGATE_SIMULATION_REPLY_TO", "").strip()
        destination_raw = str(inbound_payload.get("recipient") or configured_reply_to or "").strip()
        device_id = str(envelope.get("deviceId") or "").strip()
        sim_number = inbound_payload.get("simNumber")
        try:
            sim_number = int(sim_number) if sim_number is not None else None
            if sim_number is not None and sim_number < 1:
                sim_number = None
        except (TypeError, ValueError):
            sim_number = None

        delivery = {
            "channel": "sms", "status": "skipped", "to_masked": "unavailable", "provider_message_id": None,
            "state": "Not sent", "error": None,
            "note": "No full connected-handset number was available in the SMS webhook recipient field.",
        }
        provider_id = None
        gateway_phone = None
        try:
            if not destination_raw:
                raise ValueError("No connected-handset recipient was present in the source webhook. Set SMSGATE_SIMULATION_REPLY_TO in .env only if needed.")
            gateway_phone = normalize_indian_mobile(destination_raw)
            target_phone = normalize_indian_mobile(str(intake["target_mobile"]))
            if gateway_phone == target_phone:
                raise ValueError("Safety check blocked delivery: gateway handset number matches the target number.")

            body = {
                "textMessage": {"text": simulated_reply},
                "phoneNumbers": [gateway_phone],
                "withDeliveryReport": True,
            }
            if device_id:
                body["deviceId"] = device_id
            if sim_number is not None:
                body["simNumber"] = sim_number

            response = gateway_request("POST", "messages", json=body)
            if response.status_code not in (200, 201, 202):
                raise response_error(response, "simulation mock-reply SMS")
            gateway_result = response_json(response)
            provider_id = str(gateway_result.get("id") or gateway_result.get("messageId") or "") or None
            gateway_state = str(gateway_result.get("state") or "Pending")
            sent_at = utc_now()
            delivery = {
                "channel": "sms", "status": "accepted", "to_masked": _simulation_mask_phone(gateway_phone),
                "provider_message_id": provider_id, "state": gateway_state, "error": None,
                "note": "One clearly labelled mock-reply SMS was accepted by SMSGate for the handset that received the source SMS.",
            }
            with db() as con:
                con.execute(
                    """UPDATE sms_intake_operator_simulations
                       SET mock_reply_sms_to_masked=?,mock_reply_sms_provider_id=?,mock_reply_sms_state=?,
                           mock_reply_sms_sent_at=?,mock_reply_sms_error=NULL WHERE id=?""",
                    (delivery["to_masked"], provider_id, gateway_state, sent_at, simulation_id),
                )
                con.execute(
                    """INSERT INTO messages
                       (provider_message_id,direction,contact_id,phone,message,state,occurred_at,raw_json)
                       VALUES(?, 'outgoing', NULL, ?, ?, ?, ?, ?)""",
                    (provider_id, gateway_phone, simulated_reply, gateway_state, sent_at, json.dumps(gateway_result)),
                )
        except Exception as exc:
            error_text = str(getattr(exc, "detail", None) or exc)[:700]
            delivery = {
                "channel": "sms", "status": "failed" if destination_raw else "skipped",
                "to_masked": _simulation_mask_phone(destination_raw),
                "provider_message_id": None, "state": "Not sent", "error": error_text,
                "note": error_text,
            }
            with db() as con:
                con.execute(
                    """UPDATE sms_intake_operator_simulations
                       SET mock_reply_sms_to_masked=?,mock_reply_sms_state='Not sent',mock_reply_sms_error=?
                       WHERE id=?""",
                    (delivery["to_masked"], error_text, simulation_id),
                )

    with db() as con:
        delivery_channel = "WhatsApp" if source_channel == "whatsapp" else "SMS"
        detail = (
            f"Simulation #{simulation_id}; synthetic {operator} reply generated. "
            + (f"Mock {delivery_channel} reply accepted for original sender {delivery['to_masked']}. "
               if delivery["status"] == "accepted" else
               f"Mock {delivery_channel} reply not delivered ({delivery['status']}): {delivery['note']} ")
            + "No operator was contacted; mock area and cell ID are fictional."
        )
        sms_intake_audit(con, intake_id, "SIMULATION: operator exchange completed", detail, actor)
        saved = dict(con.execute(
            "SELECT * FROM sms_intake_operator_simulations WHERE id=?", (simulation_id,)
        ).fetchone())

    warning = (
        f"SIMULATION ONLY — the incoming {source_channel.upper()} message and carrier lookup are real inputs; the operator request, "
        "reply, area and cell ID are fictional. No telecom operator was contacted and no real location was obtained. "
    )
    if delivery["status"] == "accepted":
        warning += f"A separate mock-reply {delivery_channel} was accepted for delivery to the original sender."
    else:
        warning += f"The mock reply was not delivered through {delivery_channel}: " + str(delivery["note"])

    return {
        "status": "simulation_complete", "simulation": True, "warning": warning,
        "intake_id": intake_id, "intake_code": intake_code, "operator": operator,
        "request_text": simulated_request, "reply_text": simulated_reply,
        "mock_cell_id": parsed["CELL_ID"], "mock_area_label": parsed["AREA"],
        "geographic_coordinates": None, "external_contacted": False,
        "mock_reply_delivery": delivery,
        "mock_reply_sms_delivery": delivery if source_channel == "sms" else None,
        "mock_reply_whatsapp_delivery": delivery if source_channel == "whatsapp" else None,
        "record": saved,
    }
@app.get("/api/sms-intake-operator-simulations")
def list_sms_intake_operator_simulations(_: str = Depends(require_dashboard_auth)):
    ensure_sms_workflow_schema()
    ensure_sms_intake_operator_simulation_schema()
    with db() as con:
        rows = con.execute("""
            SELECT s.*, i.intake_code, i.target_mobile, i.source_channel,
                   (SELECT m.state FROM messages m
                    WHERE m.provider_message_id=s.mock_reply_sms_provider_id
                      AND m.direction='outgoing'
                    ORDER BY m.id DESC LIMIT 1) AS mock_reply_sms_live_state
            FROM sms_intake_operator_simulations s
            JOIN sms_intake i ON i.id=s.sms_intake_id
            ORDER BY s.id DESC LIMIT 200
        """).fetchall()
    return [dict(row) for row in rows]

# ================= end SMS-intake-first closed operator simulation =================


@app.get("/api/operator-exchange-simulations")
def list_operator_exchange_simulations(_: str = Depends(require_dashboard_auth)):
    ensure_sms_workflow_schema()
    ensure_operator_exchange_simulation_schema()
    with db() as con:
        rows = con.execute("""
            SELECT s.*, tr.case_reference
            FROM operator_exchange_simulations s
            JOIN telecom_requests tr ON tr.id=s.telecom_request_id
            ORDER BY s.id DESC LIMIT 100
        """).fetchall()
    return [dict(row) for row in rows]

# ================= end closed synthetic operator exchange simulator =================


@app.post("/api/telecom-requests/{request_id}/submit")
def mark_telecom_request_submitted(request_id: int, payload: TelecomRequestSubmit, request: Request,
                                   actor: str = Depends(require_dashboard_auth)):
    check_same_origin(request)
    if not payload.confirm_submitted:
        raise HTTPException(400, "Confirm that the request was submitted through the operator's official authorised channel.")
    with db() as con:
        row = con.execute("SELECT * FROM telecom_requests WHERE id=?", (request_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Request not found.")
        if row["status"] != "Draft":
            raise HTTPException(409, "Only draft requests can be marked submitted.")
        now = utc_now()
        con.execute(
            "UPDATE telecom_requests SET status='Submitted', external_submission_reference=?, submitted_by=?, submitted_at=?, updated_at=? WHERE id=?",
            (payload.external_submission_reference.strip(), actor, now, now, request_id),
        )
        con.execute(
            "INSERT INTO telecom_request_audit(request_id,action,details,actor,occurred_at) VALUES(?,?,?,?,?)",
            (request_id, "Marked submitted externally", payload.external_submission_reference.strip(), actor, now),
        )
        updated = con.execute("SELECT * FROM telecom_requests WHERE id=?", (request_id,)).fetchone()
    return dict(updated)


@app.post("/api/telecom-requests/{request_id}/close")
def close_telecom_request(request_id: int, request: Request,
                          actor: str = Depends(require_dashboard_auth)):
    check_same_origin(request)
    with db() as con:
        row = con.execute("SELECT status FROM telecom_requests WHERE id=?", (request_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Request not found.")
        if row["status"] not in {"Response received", "Submitted", "Draft"}:
            raise HTTPException(409, "This request cannot be closed from its current status.")
        now = utc_now()
        con.execute("UPDATE telecom_requests SET status='Closed', updated_at=? WHERE id=?", (now, request_id))
        con.execute(
            "INSERT INTO telecom_request_audit(request_id,action,details,actor,occurred_at) VALUES(?,?,?,?,?)",
            (request_id, "Closed", "Closed by dashboard user.", actor, now),
        )
    return {"status": "Closed"}


@app.post("/api/demo/run-incident")
def run_incident_simulation(request: Request, actor: str = Depends(require_dashboard_auth)):
    """Run the full incident workflow with synthetic data only.

    This endpoint never sends SMS/WhatsApp, calls SMSGate, queries a carrier,
    or contacts an operator. Coordinates are deliberately the synthetic 0,0
    Null Island marker and must never be interpreted as device location.
    """
    check_same_origin(request)
    demo_mobile = "+919000000000"  # Synthetic fixture only; never dialled or messaged.
    demo_operator = "Jio"          # Simulated value, not a carrier lookup result.
    case_reference = "DEMO-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    now = utc_now()
    with db() as con:
        # 1. Synthetic WhatsApp intake.
        wa_cur = con.execute(
            "INSERT INTO whatsapp_inbound(from_wa,raw_text,parsed_phone,valid,reason,contact_id,received_at,review_status,reviewed_by,reviewed_at,review_notes,is_simulation) "
            "VALUES(?,?,?,?,?,NULL,?,'approved',?,?,?,1)",
            ("simulator@invalid.local", "SIMULATION ONLY — sample mobile 9000000000", demo_mobile, 1,
             "Synthetic fixture; no real WhatsApp message was received.", now, actor, now,
             "Auto-approved by the demo simulator only; not a real intake."),
        )
        inbound_id = wa_cur.lastrowid

        # 2. Render a mock operator-specific request format. No live protocol is changed.
        request_template = "SIMULATED REQUEST — MOBILE {num} — CASE {case_reference} — DO NOT SUBMIT"
        request_text = operator_request_preview(request_template, demo_mobile, case_reference)

        # 3. Create a submitted case against the mock adapter. No external submission occurs.
        cur = con.execute(
            "INSERT INTO telecom_requests(mobile,operator,case_reference,authorization_reference,requester_name,purpose,request_text,status,external_submission_reference,created_by,submitted_by,submitted_at,created_at,updated_at,whatsapp_inbound_id,is_simulation) "
            "VALUES(?,?,?,?,?,?,?,'Submitted','MOCK-NOT-SENT',?,?,?,?,?,?,1)",
            (demo_mobile, demo_operator, case_reference, "SIMULATION-ONLY", "Demo Simulator",
             "Synthetic workflow test; no person, device, carrier or operator was contacted.",
             request_text, actor, actor, now, now, now, inbound_id),
        )
        request_id = cur.lastrowid
        con.execute(
            "UPDATE whatsapp_inbound SET review_status='case_created',review_notes=? WHERE id=?",
            (f"Synthetic demo case #{request_id}", inbound_id),
        )
        steps = [
            "WhatsApp intake created (synthetic fixture; no WhatsApp message sent or received).",
            "Mobile format validated (synthetic fixture; no live subscriber lookup).",
            "Operator assigned as Jio for demonstration only (not a real carrier identification).",
            "Operator-specific request text generated by the mock adapter (not transmitted).",
            "Mock submission recorded (no SMS, API call or operator portal submission).",
        ]
        audit_rows = [
            ("Demo intake created", "Synthetic WhatsApp intake; no external message."),
            ("Mock operator selected", "Jio selected by simulator; not a carrier lookup."),
            ("Mock request generated", "Synthetic request template rendered; no transmission."),
            ("Mock request submitted", "MOCK-NOT-SENT; no operator or external system contacted."),
        ]
        for action, details in audit_rows:
            con.execute(
                "INSERT INTO telecom_request_audit(request_id,action,details,actor,occurred_at) VALUES(?,?,?,?,?)",
                (request_id, action, details, actor, now),
            )

        # 4. Synthetic reply with a deliberately non-real coordinate.
        synthetic_sender = "SIM-JIO"
        synthetic_reply = "SIMULATED RESPONSE ONLY | MSISDN 9000000000 | Lat: 0.000000 Long: 0.000000 | NOT REAL DEVICE DATA"
        lat, lng, link = parse_operator_reply_location(synthetic_reply)
        if lat is None or lng is None or not link:
            raise HTTPException(500, "Internal simulator coordinate fixture failed validation.")
        response_at = utc_now()
        con.execute(
            "UPDATE telecom_requests SET status='Response received',response_sender=?,response_text=?,response_received_at=?,latitude=?,longitude=?,maps_link=?,updated_at=? WHERE id=? AND is_simulation=1",
            (synthetic_sender, synthetic_reply, response_at, lat, lng, link, response_at, request_id),
        )
        con.execute(
            "INSERT INTO telecom_request_audit(request_id,action,details,actor,occurred_at) VALUES(?,?,?,?,?)",
            (request_id, "Synthetic operator reply parsed", "SIM-JIO; fictional coordinates 0,0; not live location data.", "Demo simulator", response_at),
        )
        row = dict(con.execute("SELECT * FROM telecom_requests WHERE id=?", (request_id,)).fetchone())

    steps.extend([
        "Synthetic operator reply received from SIM-JIO (not SMS and not a real operator).",
        "Reply matched to the demo case; coordinates validated and map link generated.",
        "Dashboard case updated with a SIMULATION label and synthetic map point at 0,0.",
    ])
    return {
        "simulation": True,
        "warning": "SIMULATION ONLY — no real phone, WhatsApp, SMS, carrier, operator or location system was contacted. Coordinates 0,0 are fictional test data.",
        "whatsapp_inbound_id": inbound_id,
        "telecom_request": row,
        "steps": steps,
    }


@app.get("/api/telecom-requests/{request_id}/audit")
def get_telecom_request_audit(request_id: int, _: str = Depends(require_dashboard_auth)):
    with db() as con:
        exists = con.execute("SELECT 1 FROM telecom_requests WHERE id=?", (request_id,)).fetchone()
        if not exists:
            raise HTTPException(404, "Request not found.")
        rows = con.execute("SELECT * FROM telecom_request_audit WHERE request_id=? ORDER BY id", (request_id,)).fetchall()
    return [dict(row) for row in rows]


@app.post("/api/whatsapp/inbound/{inbound_id}/review")
def review_whatsapp_inbound(inbound_id: int, payload: WhatsAppReviewUpdate, request: Request,
                            actor: str = Depends(require_dashboard_auth)):
    check_same_origin(request)
    with db() as con:
        row = con.execute("SELECT * FROM whatsapp_inbound WHERE id=?", (inbound_id,)).fetchone()
        if not row:
            raise HTTPException(404, "WhatsApp intake item not found.")
        if not row["valid"] or not row["parsed_phone"]:
            raise HTTPException(400, "Invalid WhatsApp submissions cannot be approved.")
        if row["review_status"] == "case_created":
            raise HTTPException(409, "This intake is already linked to a telecom case and cannot be re-reviewed.")
        now = utc_now()
        con.execute(
            "UPDATE whatsapp_inbound SET review_status=?, reviewed_by=?, reviewed_at=?, review_notes=? WHERE id=?",
            (payload.decision, actor, now, payload.notes.strip(), inbound_id),
        )
    return {"status": payload.decision, "reviewed_by": actor, "note": "Review does not create or send a telecom request. Create a separately authorised case record."}


@app.get("/", include_in_schema=False)
def dashboard(_: str = Depends(require_dashboard_auth)):
    return FileResponse(BASE_DIR / "static" / "index.html")


@app.get("/health")
def health():
    return {"status": "ok", "mode": SMSGATE_MODE}


@app.get("/api/config")
def get_config(_: str = Depends(require_dashboard_auth)):
    return {
        "mode": SMSGATE_MODE,
        "gateway_configured": bool(SMSGATE_ROOT and (SMSGATE_ACCESS_TOKEN or (SMSGATE_USERNAME and SMSGATE_PASSWORD))),
        "public_webhook_configured": bool(SMSGATE_PUBLIC_WEBHOOK_URL.startswith("https://")),
        "webhook_signature_configured": bool(WEBHOOK_SIGNING_KEY),
        "daily_send_limit": DAILY_SEND_LIMIT,
        "base_url": SMSGATE_ROOT,
    }


@app.get("/api/operators")
def get_operators(_: str = Depends(require_dashboard_auth)):
    return directory()


@app.get("/api/contacts")
def get_contacts(_: str = Depends(require_dashboard_auth)):
    with db() as con:
        rows = con.execute("SELECT * FROM contacts ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


@app.post("/api/contacts")
def add_contact(payload: ContactCreate, request: Request, _: str = Depends(require_dashboard_auth)):
    check_same_origin(request)
    if payload.consent is not True:
        raise HTTPException(400, "Record the recipient's consent before adding this contact.")
    phone = normalize_indian_mobile(payload.phone)
    name = payload.name.strip()
    if not name:
        raise HTTPException(400, "Name cannot be blank.")
    with db() as con:
        try:
            cur = con.execute(
                "INSERT INTO contacts(name, phone, consent, consent_source, consent_recorded_at, created_at) VALUES(?,?,?,?,?,?)",
                (name, phone, 1, payload.consent_source.strip() or "Recorded by dashboard user", utc_now(), utc_now())
            )
        except sqlite3.IntegrityError:
            raise HTTPException(409, "That phone number already exists in the contact directory.")
        contact_id = cur.lastrowid
    lookup_info: dict[str, Any] | None = None
    if AUTO_OPERATOR_LOOKUP:
        # The contact is already saved; a failed lookup only leaves the carrier blank.
        lookup_info = run_operator_lookup(contact_id, phone)
    with db() as con:
        row = con.execute("SELECT * FROM contacts WHERE id=?", (contact_id,)).fetchone()
    return {**dict(row), "operator_lookup": lookup_info}


@app.post("/api/contacts/{contact_id}/revoke")
def revoke_consent(contact_id: int, request: Request, _: str = Depends(require_dashboard_auth)):
    check_same_origin(request)
    with db() as con:
        now = utc_now()
        cur = con.execute("UPDATE contacts SET consent=0, consent_revoked_at=? WHERE id=?", (now, contact_id))
        if cur.rowcount == 0:
            raise HTTPException(404, "Contact not found.")
        pending = con.execute(
            "SELECT id FROM location_requests WHERE contact_id=? AND status='pending'",
            (contact_id,)
        ).fetchall()
        con.execute(
            "UPDATE location_requests SET status='revoked',responded_at=? WHERE contact_id=? AND status='pending'",
            (now, contact_id)
        )
        for item in pending:
            con.execute(
                "INSERT INTO location_request_audit(request_id,action,occurred_at) VALUES(?,?,?)",
                (item["id"], "revoked", now)
            )
    return {"status": "consent_revoked"}


@app.post("/api/contacts/{contact_id}/consent")
def renew_consent(contact_id: int, payload: ConsentUpdate, request: Request, _: str = Depends(require_dashboard_auth)):
    check_same_origin(request)
    if payload.consent is not True:
        raise HTTPException(400, "Renewal requires an explicit consent confirmation.")
    with db() as con:
        cur = con.execute(
            "UPDATE contacts SET consent=1, consent_source=?, consent_recorded_at=?, consent_revoked_at=NULL WHERE id=?",
            (payload.consent_source.strip() or "Renewed through dashboard", utc_now(), contact_id)
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Contact not found.")
    return {"status": "consent_renewed"}


@app.post("/api/contacts/{contact_id}/lookup")
def lookup_contact_operator(contact_id: int, request: Request, _: str = Depends(require_dashboard_auth)):
    check_same_origin(request)
    with db() as con:
        contact = con.execute("SELECT * FROM contacts WHERE id=?", (contact_id,)).fetchone()
    if not contact:
        raise HTTPException(404, "Contact not found.")
    if not contact["consent"]:
        raise HTTPException(403, "Carrier lookup is disabled because consent is not recorded.")
    result = run_operator_lookup(contact_id, contact["phone"])
    if not result["operator"]:
        raise HTTPException(502, f"Carrier lookup failed: {result['error']}")
    return {"operator": result["operator"], "source_brand": result["source_brand"], "note": LOOKUP_NOTE}


@app.post("/api/contacts/lookup-missing")
def lookup_missing_operators(request: Request, _: str = Depends(require_dashboard_auth)):
    """Check the carrier of every consented contact that does not have one yet."""
    check_same_origin(request)
    with db() as con:
        pending = con.execute(
            "SELECT id, phone FROM contacts WHERE consent=1 AND (operator IS NULL OR operator='') "
            "ORDER BY id LIMIT ?", (BULK_LOOKUP_LIMIT + 1,)
        ).fetchall()
    batch, remaining = pending[:BULK_LOOKUP_LIMIT], len(pending) > BULK_LOOKUP_LIMIT
    results = []
    for i, contact in enumerate(batch):
        if i and BULK_LOOKUP_DELAY_SECONDS:
            time.sleep(BULK_LOOKUP_DELAY_SECONDS)  # be gentle with the lookup endpoint
        results.append({"contact_id": contact["id"], "phone": contact["phone"],
                        **run_operator_lookup(contact["id"], contact["phone"])})
    found = sum(1 for r in results if r["operator"])
    return {"checked": len(results), "found": found, "failed": len(results) - found,
            "more_remaining": remaining, "results": results, "note": LOOKUP_NOTE}


@app.get("/api/operator-assignments")
def get_operator_assignments(_: str = Depends(require_dashboard_auth)):
    with db() as con:
        rows = con.execute(
            """SELECT a.*, c.name AS contact_name, c.phone AS contact_phone,
                      c.consent AS contact_consent
               FROM operator_assignments a
               JOIN contacts c ON c.id=a.contact_id
               ORDER BY a.updated_at DESC, a.id DESC LIMIT 500"""
        ).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/operator-assignments")
def create_operator_assignment(payload: OperatorAssignmentCreate, request: Request,
                               actor: str = Depends(require_dashboard_auth)):
    check_same_origin(request)
    operator = canonical_carrier(payload.operator)
    allowed = {item["carrier"] for item in directory()}
    if operator not in allowed:
        raise HTTPException(400, "Choose an operator from the configured operator directory.")
    with db() as con:
        contact = con.execute("SELECT * FROM contacts WHERE id=?", (payload.contact_id,)).fetchone()
        if not contact:
            raise HTTPException(404, "Contact not found.")
        if not contact["consent"]:
            raise HTTPException(403, "Assignment blocked: contact consent is not active.")
        now = utc_now()
        cur = con.execute(
            """INSERT INTO operator_assignments
               (contact_id, operator, assigned_to, case_reference, notes, status, created_at, updated_at)
               VALUES(?,?,?,?,?,'Assigned',?,?)""",
            (payload.contact_id, operator, payload.assigned_to.strip(),
             payload.case_reference.strip(), payload.notes.strip(), now, now)
        )
        assignment_id = cur.lastrowid
        con.execute(
            "INSERT INTO operator_assignment_audit(assignment_id,action,details,actor,occurred_at) VALUES(?,?,?,?,?)",
            (assignment_id, "created", f"Assigned to {operator}", actor, now)
        )
        row = con.execute(
            """SELECT a.*, c.name AS contact_name, c.phone AS contact_phone,
                      c.consent AS contact_consent
               FROM operator_assignments a JOIN contacts c ON c.id=a.contact_id WHERE a.id=?""",
            (assignment_id,)
        ).fetchone()
    return dict(row)


@app.patch("/api/operator-assignments/{assignment_id}")
def update_operator_assignment(assignment_id: int, payload: OperatorAssignmentUpdate,
                               request: Request, actor: str = Depends(require_dashboard_auth)):
    check_same_origin(request)
    changes = payload.dict(exclude_unset=True)
    if not changes:
        raise HTTPException(400, "No assignment changes supplied.")
    if "status" in changes and changes["status"] not in ASSIGNMENT_STATUSES:
        raise HTTPException(400, "Invalid status.")
    if "operator" in changes:
        operator = canonical_carrier(changes["operator"])
        allowed = {item["carrier"] for item in directory()}
        if operator not in allowed:
            raise HTTPException(400, "Choose an operator from the configured operator directory.")
        changes["operator"] = operator
    for key in ("assigned_to", "case_reference", "notes"):
        if key in changes and changes[key] is not None:
            changes[key] = changes[key].strip()
    with db() as con:
        old = con.execute("SELECT * FROM operator_assignments WHERE id=?", (assignment_id,)).fetchone()
        if not old:
            raise HTTPException(404, "Assignment not found.")
        contact = con.execute("SELECT consent FROM contacts WHERE id=?", (old["contact_id"],)).fetchone()
        if not contact or not contact["consent"]:
            raise HTTPException(403, "Assignment updates blocked because contact consent is not active.")
        assignments = ", ".join(f"{key}=?" for key in changes)
        values = list(changes.values()) + [utc_now(), assignment_id]
        con.execute(f"UPDATE operator_assignments SET {assignments}, updated_at=? WHERE id=?", values)
        now = utc_now()
        details = "; ".join(f"{k}: {old[k]} -> {v}" for k, v in changes.items())
        con.execute(
            "INSERT INTO operator_assignment_audit(assignment_id,action,details,actor,occurred_at) VALUES(?,?,?,?,?)",
            (assignment_id, "updated", details, actor, now)
        )
        row = con.execute(
            """SELECT a.*, c.name AS contact_name, c.phone AS contact_phone,
                      c.consent AS contact_consent
               FROM operator_assignments a JOIN contacts c ON c.id=a.contact_id WHERE a.id=?""",
            (assignment_id,)
        ).fetchone()
    return dict(row)


@app.get("/api/operator-assignments/{assignment_id}/audit")
def get_operator_assignment_audit(assignment_id: int, _: str = Depends(require_dashboard_auth)):
    with db() as con:
        exists = con.execute("SELECT id FROM operator_assignments WHERE id=?", (assignment_id,)).fetchone()
        if not exists:
            raise HTTPException(404, "Assignment not found.")
        rows = con.execute(
            "SELECT action,details,actor,occurred_at FROM operator_assignment_audit WHERE assignment_id=? ORDER BY id DESC",
            (assignment_id,)
        ).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/smsgate/test")
def test_smsgate(request: Request, _: str = Depends(require_dashboard_auth)):
    check_same_origin(request)
    response = gateway_request("GET", "devices")
    if response.status_code >= 400:
        raise response_error(response, "connection test")
    try:
        devices = response.json()
    except ValueError:
        devices = []
    return {"status": "connected", "device_count": len(devices) if isinstance(devices, list) else None}


@app.post("/api/send")
def send_sms(payload: SendRequest, request: Request, _: str = Depends(require_dashboard_auth)):
    check_same_origin(request)
    if not payload.confirm:
        raise HTTPException(400, "Confirm that the recipient consented and this SMS should be sent.")
    message = payload.message.strip()
    if not message:
        raise HTTPException(400, "Message cannot be blank.")
    with db() as con:
        contact = con.execute("SELECT * FROM contacts WHERE id=?", (payload.contact_id,)).fetchone()
        if not contact:
            raise HTTPException(404, "Contact not found.")
        if not contact["consent"]:
            raise HTTPException(403, "Sending blocked: this contact's consent is not active.")
        today_prefix = datetime.now(timezone.utc).date().isoformat() + "%"
        sent_today = con.execute(
            "SELECT COUNT(*) FROM messages WHERE direction='outgoing' AND occurred_at LIKE ? AND state NOT LIKE 'failed%'",
            (today_prefix,)
        ).fetchone()[0]
        last = con.execute("SELECT occurred_at FROM messages WHERE direction='outgoing' ORDER BY id DESC LIMIT 1").fetchone()
    if sent_today >= DAILY_SEND_LIMIT:
        raise HTTPException(429, f"Daily sending limit ({DAILY_SEND_LIMIT}) reached.")
    if last and MIN_SEND_INTERVAL_SECONDS:
        try:
            elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(last[0])).total_seconds()
            if elapsed < MIN_SEND_INTERVAL_SECONDS:
                raise HTTPException(429, f"Wait {int(MIN_SEND_INTERVAL_SECONDS - elapsed) + 1}s before sending again.")
        except ValueError:
            pass

    body = {"textMessage": {"text": message}, "phoneNumbers": [contact["phone"]], "withDeliveryReport": True}
    response = gateway_request("POST", "messages", json=body)
    if response.status_code not in (200, 201, 202):
        raise response_error(response, "SMS send")
    result = response_json(response)
    provider_id = str(result.get("id") or "") or None
    state = str(result.get("state") or "Pending")
    with db() as con:
        con.execute(
            "INSERT INTO messages(provider_message_id,direction,contact_id,phone,message,state,occurred_at,raw_json) VALUES(?,?,?,?,?,?,?,?)",
            (provider_id, "outgoing", payload.contact_id, contact["phone"], message, state, utc_now(), json.dumps(result))
        )
    return {"status": "accepted", "provider_message_id": provider_id, "provider_response": result,
            "note": "Accepted by SMSGate queue; final delivery depends on device/SIM/network."}



def _location_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _get_valid_location_request(token: str):
    token_hash = _location_token_hash(token)
    now = utc_now()
    with db() as con:
        row = con.execute(
            """SELECT lr.*, c.name AS contact_name, c.consent AS contact_consent
               FROM location_requests lr
               JOIN contacts c ON c.id=lr.contact_id
               WHERE lr.token_hash=?""",
            (token_hash,)
        ).fetchone()
        if not row:
            return None
        if row["status"] != "pending":
            return None
        if row["expires_at"] <= now:
            con.execute(
                "UPDATE location_requests SET status='expired' WHERE id=? AND status='pending'",
                (row["id"],)
            )
            con.execute(
                "INSERT INTO location_request_audit(request_id,action,occurred_at) VALUES(?,?,?)",
                (row["id"], "expired", now)
            )
            return None
        if not row["contact_consent"]:
            con.execute(
                "UPDATE location_requests SET status='revoked', responded_at=? WHERE id=? AND status='pending'",
                (now, row["id"])
            )
            con.execute(
                "INSERT INTO location_request_audit(request_id,action,occurred_at) VALUES(?,?,?)",
                (row["id"], "revoked", now)
            )
            return None
        return dict(row)


@app.post("/api/contacts/{contact_id}/location-share-request")
def create_location_share_request(
    contact_id: int,
    payload: LocationShareRequest,
    request: Request,
    _: str = Depends(require_dashboard_auth)
):
    check_same_origin(request)

    base = urlparse(PUBLIC_BASE_URL)
    if base.scheme != "https" or not base.netloc or base.username or base.password:
        raise HTTPException(
            503,
            "Set PUBLIC_BASE_URL to your public HTTPS app URL in .env before creating location requests."
        )

    requester = payload.requester_name.strip()
    purpose = payload.purpose.strip()
    if not requester or len(purpose) < 5:
        raise HTTPException(400, "Requester name and a clear purpose are required.")

    with db() as con:
        contact = con.execute("SELECT * FROM contacts WHERE id=?", (contact_id,)).fetchone()
        if not contact:
            raise HTTPException(404, "Contact not found.")
        if not contact["consent"]:
            raise HTTPException(403, "Ordinary SMS consent is not active for this contact.")

        today_prefix = datetime.now(timezone.utc).date().isoformat() + "%"
        sent_today = con.execute(
            "SELECT COUNT(*) FROM messages WHERE direction='outgoing' AND occurred_at LIKE ? AND state NOT LIKE 'failed%'",
            (today_prefix,)
        ).fetchone()[0]
        last = con.execute(
            "SELECT occurred_at FROM messages WHERE direction='outgoing' ORDER BY id DESC LIMIT 1"
        ).fetchone()

    if sent_today >= DAILY_SEND_LIMIT:
        raise HTTPException(429, f"Daily sending limit ({DAILY_SEND_LIMIT}) reached.")
    if last and MIN_SEND_INTERVAL_SECONDS:
        try:
            elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(last[0])).total_seconds()
            if elapsed < MIN_SEND_INTERVAL_SECONDS:
                raise HTTPException(429, f"Wait {int(MIN_SEND_INTERVAL_SECONDS - elapsed) + 1}s before sending again.")
        except ValueError:
            pass

    token = token_urlsafe(32)
    now_dt = datetime.now(timezone.utc)
    created_at = now_dt.isoformat(timespec="seconds")
    expires_at = (now_dt + timedelta(minutes=15)).isoformat(timespec="seconds")
    with db() as con:
        cur = con.execute(
            """INSERT INTO location_requests
               (contact_id,token_hash,requester_name,purpose,status,created_at,expires_at)
               VALUES(?,?,?,?,?,?,?)""",
            (contact_id, _location_token_hash(token), requester, purpose, "pending", created_at, expires_at)
        )
        request_id = cur.lastrowid

    share_url = f"{PUBLIC_BASE_URL}/share/{token}"
    sms_text = (
        f"{requester} is requesting your location for: {purpose}. "
        f"Sharing is optional. Review and decide here (expires in 15 minutes): {share_url}"
    )
    body = {
        "textMessage": {"text": sms_text},
        "phoneNumbers": [contact["phone"]],
        "withDeliveryReport": True
    }
    try:
        response = gateway_request("POST", "messages", json=body)
        if response.status_code not in (200, 201, 202):
            raise response_error(response, "location-share SMS")
        result = response_json(response)
    except Exception:
        with db() as con:
            con.execute(
                "UPDATE location_requests SET status='send_failed', responded_at=? WHERE id=? AND status='pending'",
                (utc_now(), request_id)
            )
        raise

    provider_id = str(result.get("id") or "") or None
    state = str(result.get("state") or "Pending")
    with db() as con:
        con.execute(
            """INSERT INTO messages
               (provider_message_id,direction,contact_id,phone,message,state,occurred_at,raw_json)
               VALUES(?,?,?,?,?,?,?,?)""",
            (provider_id, "outgoing", contact_id, contact["phone"], sms_text, state, utc_now(), json.dumps(result))
        )
        con.execute(
            "INSERT INTO location_request_audit(request_id,action,occurred_at) VALUES(?,?,?)",
            (request_id, "requested", utc_now())
        )
    return {
        "status": "accepted",
        "request_id": request_id,
        "expires_at": expires_at,
        "provider_message_id": provider_id,
        "note": "The SMS was accepted by SMSGate. The recipient must independently approve sharing."
    }


@app.get("/share/{token}", response_class=HTMLResponse, include_in_schema=False)
def recipient_location_page(token: str):
    item = _get_valid_location_request(token)
    if not item:
        return HTMLResponse(
            "<!doctype html><html><meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>Request unavailable</title><body><h2>This request is unavailable</h2>"
            "<p>It may have expired, already been used, or been cancelled.</p></body></html>",
            status_code=410,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
        )

    requester = html.escape(item["requester_name"])
    purpose = html.escape(item["purpose"])
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>Location sharing request</title>
<style>
body{{font:16px system-ui,sans-serif;max-width:560px;margin:40px auto;padding:0 18px;color:#202124}}
main{{border:1px solid #ddd;border-radius:14px;padding:24px}}
button{{padding:12px 18px;border:0;border-radius:8px;margin:8px 8px 8px 0;font-size:16px;cursor:pointer}}
#share{{background:#1457c5;color:white}} #decline{{background:#eee}}
#status{{margin-top:16px;white-space:pre-wrap}}
</style></head><body><main>
<h2>Location sharing request</h2>
<p><strong>{requester}</strong> is asking you to share your current location.</p>
<p><strong>Purpose:</strong> {purpose}</p>
<p>Sharing is optional. Nothing is collected unless you choose to share and allow your browser to access your location. This link can be used once and expires after 15 minutes.</p>
<button id="share">I agree — share my location</button>
<button id="decline">Decline</button>
<p id="status" role="status"></p>
</main>
<script>
const statusEl=document.getElementById('status');
const share=document.getElementById('share');
const decline=document.getElementById('decline');
async function post(path,data={{}}){{
  const r=await fetch(path,{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify(data)}});
  let j={{}};try{{j=await r.json()}}catch{{}}
  if(!r.ok)throw new Error(j.detail||'Request unavailable or expired.');
  return j;
}}
share.addEventListener('click',()=>{{
  if(!navigator.geolocation){{statusEl.textContent='This browser does not support location sharing.';return;}}
  share.disabled=true;decline.disabled=true;
  statusEl.textContent='Waiting for your browser location permission…';
  navigator.geolocation.getCurrentPosition(async pos=>{{
    try{{
      await post('/api/location-share/{token}/submit',{{consent:true,
        latitude:pos.coords.latitude,longitude:pos.coords.longitude,accuracy:pos.coords.accuracy}});
      statusEl.textContent='Your location was shared successfully. This link is now used.';
    }}catch(e){{statusEl.textContent=e.message;share.disabled=false;decline.disabled=false;}}
  }},err=>{{
    statusEl.textContent=err.code===1?'Location permission was denied. Nothing was shared.':'Could not get your location. Nothing was shared.';
    share.disabled=false;decline.disabled=false;
  }},{{enableHighAccuracy:true,timeout:20000,maximumAge:0}});
}});
decline.addEventListener('click',async()=>{{
  share.disabled=true;decline.disabled=true;
  try{{await post('/api/location-share/{token}/decline');statusEl.textContent='You declined. No location was shared.';}}
  catch(e){{statusEl.textContent=e.message;}}
}});
</script></body></html>"""
    return HTMLResponse(
        page,
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'"
        }
    )


@app.post("/api/location-share/{token}/decline")
def decline_location_share(token: str):
    item = _get_valid_location_request(token)
    if not item:
        raise HTTPException(410, "This request is unavailable or expired.")
    now = utc_now()
    with db() as con:
        cur = con.execute(
            """UPDATE location_requests SET status='declined',responded_at=?
               WHERE id=? AND status='pending' AND expires_at>?""",
            (now, item["id"], now)
        )
        if cur.rowcount != 1:
            raise HTTPException(410, "This request is no longer available.")
        con.execute(
            "INSERT INTO location_request_audit(request_id,action,occurred_at) VALUES(?,?,?)",
            (item["id"], "declined", now)
        )
    return {"status": "declined"}


@app.post("/api/location-share/{token}/submit")
def submit_location_share(token: str, payload: LocationSubmission):
    if payload.consent is not True:
        raise HTTPException(400, "Explicit recipient approval is required.")
    item = _get_valid_location_request(token)
    if not item:
        raise HTTPException(410, "This request is unavailable or expired.")
    now = utc_now()
    with db() as con:
        cur = con.execute(
            """UPDATE location_requests
               SET status='shared',responded_at=?,latitude=?,longitude=?,accuracy=?
               WHERE id=? AND status='pending' AND expires_at>?""",
            (now, payload.latitude, payload.longitude, payload.accuracy, item["id"], now)
        )
        if cur.rowcount != 1:
            raise HTTPException(410, "This request is no longer available.")
        con.execute(
            "INSERT INTO location_request_audit(request_id,action,occurred_at) VALUES(?,?,?)",
            (item["id"], "shared", now)
        )
    return {"status": "shared"}


@app.get("/api/location-requests")
def list_location_requests(_: str = Depends(require_dashboard_auth)):
    now = utc_now()
    with db() as con:
        con.execute(
            """UPDATE location_requests SET status='expired'
               WHERE status='pending' AND expires_at<=?""",
            (now,)
        )
        rows = con.execute(
            """SELECT lr.id,lr.contact_id,c.name AS contact_name,c.phone,
                      lr.requester_name,lr.purpose,lr.status,lr.created_at,
                      lr.expires_at,lr.responded_at,lr.latitude,lr.longitude,lr.accuracy
               FROM location_requests lr JOIN contacts c ON c.id=lr.contact_id
               ORDER BY lr.id DESC LIMIT 200"""
        ).fetchall()
    return [dict(row) for row in rows]


@app.post("/api/location-requests/{request_id}/revoke")
def revoke_location_request(
    request_id: int,
    request: Request,
    _: str = Depends(require_dashboard_auth)
):
    check_same_origin(request)
    now = utc_now()
    with db() as con:
        cur = con.execute(
            """UPDATE location_requests SET status='revoked',responded_at=?
               WHERE id=? AND status='pending'""",
            (now, request_id)
        )
        if cur.rowcount != 1:
            raise HTTPException(404, "Pending location request not found.")
        con.execute(
            "INSERT INTO location_request_audit(request_id,action,occurred_at) VALUES(?,?,?)",
            (request_id, "revoked", now)
        )
    return {"status": "revoked"}


def verify_webhook_signature(raw_body: bytes, timestamp: str, signature: str) -> bool:
    if not WEBHOOK_SIGNING_KEY or not timestamp or not signature:
        return False
    try:
        stamp = int(timestamp)
    except ValueError:
        return False
    if abs(time.time() - stamp) > WEBHOOK_MAX_AGE_SECONDS:
        return False
    message = raw_body + timestamp.encode("utf-8")
    expected = hmac.new(WEBHOOK_SIGNING_KEY.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return compare_digest(expected, signature.strip().lower())


def process_webhook(envelope: dict[str, Any], raw: bytes) -> None:
    event = str(envelope.get("event") or "")
    payload = envelope.get("payload") if isinstance(envelope.get("payload"), dict) else {}
    event_id = str(envelope.get("id") or "")
    if event == "sms:received":
        phone = str(payload.get("sender") or payload.get("phoneNumber") or "Unknown")
        try:
            phone = normalize_indian_mobile(phone)
        except HTTPException:
            pass  # Keep short codes / non-Indian sender identifiers as supplied.
        message = str(payload.get("message") or "")
        if not message:
            message = "[Empty SMS body]"
        key = event_id or hashlib.sha256(raw).hexdigest()
        inserted = False
        with db() as con:
            contact = con.execute("SELECT id FROM contacts WHERE phone=?", (phone,)).fetchone()
            try:
                con.execute(
                    "INSERT INTO messages(provider_message_id,direction,contact_id,phone,message,state,occurred_at,raw_json) VALUES(?,?,?,?,?,?,?,?)",
                    ("in:" + key, "incoming", contact["id"] if contact else None, phone, message,
                     "received", str(payload.get("receivedAt") or utc_now()), raw.decode("utf-8", "replace"))
                )
                inserted = True
            except sqlite3.IntegrityError:
                pass  # Duplicate webhook retry.
        if inserted:
            record_operator_reply(phone, message, str(payload.get("receivedAt") or utc_now()))
    elif event in {"sms:sent", "sms:delivered", "sms:failed", "sms:cancelled"}:
        provider_id = str(payload.get("messageId") or "")
        if provider_id:
            next_state = event.split(":", 1)[1]
            transitions = {
                "pending": {"cancelling", "cancelled", "processed", "sent", "delivered", "failed"},
                "cancelling": {"cancelled", "sent", "delivered", "failed"},
                "processed": {"sent", "delivered", "failed"},
                "sent": {"delivered", "failed"},
                "delivered": {"failed"},
                "failed": set(),
                "cancelled": set(),
            }

            with db() as con:
                row = con.execute(
                    "SELECT state FROM messages WHERE provider_message_id=? AND direction='outgoing'",
                    (provider_id,)
                ).fetchone()

                if row:
                    current_state = str(row["state"] or "").strip().lower()

                    # Ignore stale events that would regress a newer status.
                    if (
                        next_state == current_state
                        or next_state in transitions.get(current_state, set())
                    ):
                        con.execute(
                            "UPDATE messages SET state=?, raw_json=? "
                            "WHERE provider_message_id=? AND direction='outgoing'",
                            (next_state, raw.decode("utf-8", "replace"), provider_id)
                        )


@app.post("/webhook")
async def receive_webhook(request: Request):
    raw = await request.body()
    timestamp = request.headers.get("X-Timestamp", "")
    signature = request.headers.get("X-Signature", "")
    if not verify_webhook_signature(raw, timestamp, signature):
        raise HTTPException(401, "Invalid or missing SMSGate webhook signature.")
    try:
        envelope = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(400, "Webhook body must be valid JSON.")
    if not isinstance(envelope, dict):
        raise HTTPException(400, "Webhook JSON must be an object.")
    process_webhook(envelope, raw)
    return {"status": "received"}


@app.get("/api/messages")
def get_messages(_: str = Depends(require_dashboard_auth)):
    import re

    phone_pattern = re.compile(
        r"(?<!\d)(?:\+?91[\s().-]?)?(?:0[\s().-]?)?[6-9](?:[\s().-]?\d){9}(?!\d)"
    )

    def phone_key(value):
        digits = re.sub(r"\D", "", str(value or ""))
        if len(digits) == 12 and digits.startswith("91"):
            return digits[2:]
        if len(digits) == 11 and digits.startswith("0"):
            return digits[1:]
        return digits

    with db() as con:
        rows = con.execute("""
            SELECT m.*, c.operator AS operator
            FROM messages m
            LEFT JOIN contacts c ON c.id = m.contact_id
            ORDER BY m.id DESC LIMIT 250
        """).fetchall()

        contacts = con.execute("""
            SELECT id, phone, consent, operator
            FROM contacts
        """).fetchall()

    # Match message-body numbers only against contacts with recorded consent.
    contacts_by_phone = {}
    for contact in contacts:
        key = phone_key(contact["phone"])
        if not key:
            continue
        current = contacts_by_phone.get(key)
        if current is None or (
            bool(contact["consent"]) and not bool(current["consent"])
        ):
            contacts_by_phone[key] = dict(contact)

    result = []
    for row in rows:
        item = dict(row)
        body_numbers = []
        seen = set()

        for raw_number in phone_pattern.findall(item.get("message") or ""):
            key = phone_key(raw_number)
            if not key or key in seen:
                continue
            seen.add(key)

            contact = contacts_by_phone.get(key)

            if contact is None:
                body_numbers.append({
                    "number": raw_number,
                    "operator": None,
                    "status": "Not in directory — consent required",
                    "contact_id": None,
                    "consent": False,
                })
            elif not bool(contact["consent"]):
                body_numbers.append({
                    "number": raw_number,
                    "operator": None,
                    "status": "Consent revoked",
                    "contact_id": None,
                    "consent": False,
                })
            else:
                body_numbers.append({
                    "number": raw_number,
                    "operator": contact["operator"],
                    "status": "Not checked" if not contact["operator"] else None,
                    "contact_id": contact["id"],
                    "consent": True,
                })

        item["body_numbers"] = body_numbers
        result.append(item)

    return result


@app.get("/api/webhooks")
def get_webhooks(_: str = Depends(require_dashboard_auth)):
    response = gateway_request("GET", "webhooks")
    if response.status_code >= 400:
        raise response_error(response, "list webhooks")
    try:
        return response.json()
    except ValueError:
        return []


@app.post("/api/webhooks/setup")
def setup_webhooks(payload: WebhookSetupRequest, request: Request, _: str = Depends(require_dashboard_auth)):
    check_same_origin(request)
    if not payload.confirm:
        raise HTTPException(400, "Confirm webhook setup.")
    if not SMSGATE_PUBLIC_WEBHOOK_URL.startswith("https://"):
        raise HTTPException(400, "Set SMSGATE_PUBLIC_WEBHOOK_URL to your public HTTPS base URL in .env.")
    if not WEBHOOK_SIGNING_KEY:
        raise HTTPException(400, "Set SMSGATE_WEBHOOK_SIGNING_KEY to the signing key shown in SMSGate app Settings > Webhooks.")
    target = SMSGATE_PUBLIC_WEBHOOK_URL + "/webhook"
    events = ["sms:received", "sms:sent", "sms:delivered", "sms:failed", "sms:cancelled"]
    list_response = gateway_request("GET", "webhooks")
    if list_response.status_code >= 400:
        raise response_error(list_response, "read existing webhooks")
    try:
        existing = list_response.json()
    except ValueError:
        existing = []
    known = {(str(x.get("url") or "").rstrip("/"), str(x.get("event") or ""))
             for x in existing if isinstance(x, dict)}
    results = []
    for event in events:
        if (target, event) in known:
            results.append({"event": event, "status": "already_registered"})
            continue
        response = gateway_request("POST", "webhooks", json={"url": target, "event": event})
        if response.status_code not in (200, 201, 202):
            raise response_error(response, f"register {event} webhook")
        results.append({"event": event, "status": "registered", "result": response_json(response)})
    return {"status": "configured", "endpoint": target, "webhooks": results}


@app.post("/api/inbox/refresh")
def refresh_inbox(request: Request, _: str = Depends(require_dashboard_auth)):
    """Ask SMSGate to refresh device inbox and trigger registered webhooks for fresh messages."""
    check_same_origin(request)
    until = datetime.now(timezone.utc)
    since = until - timedelta(days=1)
    body = {
        "since": since.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "until": until.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "messageTypes": ["SMS"],
        "webhookDelivery": "Individual",
    }
    response = gateway_request("POST", "inbox/refresh", json=body)
    if response.status_code not in (200, 202, 204):
        raise response_error(response, "inbox refresh")
    return {"status": "refresh_requested", "note": "SMSGate will refresh the phone inbox and send matching webhook events."}


SETTING_ENV = {
    "supabase_url": "SUPABASE_URL",
    "supabase_service_key": "SUPABASE_SERVICE_KEY",
    "whatsapp_sidecar_url": "WHATSAPP_SIDECAR_URL",
    "whatsapp_webhook_token": "WHATSAPP_WEBHOOK_TOKEN",
}
SECRET_SETTINGS = {"supabase_service_key", "whatsapp_webhook_token"}


def get_setting(key: str, default: str | None = None) -> str | None:
    with db() as con:
        row = con.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
    if row and row[0]:
        return row[0]
    env_name = SETTING_ENV.get(key)
    return os.getenv(env_name, default) if env_name else default


def set_setting(key: str, value: str) -> None:
    with db() as con:
        con.execute(
            "INSERT INTO app_settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def supabase_enabled() -> bool:
    return bool(get_setting("supabase_url") and get_setting("supabase_service_key"))


def supabase_insert(table: str, row: dict[str, Any]) -> None:
    """Mirror a row into Supabase. Best-effort: SQLite stays the source of truth."""
    if not supabase_enabled():
        return
    key = get_setting("supabase_service_key")
    url = get_setting("supabase_url").rstrip("/") + f"/rest/v1/{table}"
    try:
        requests.post(url, json=row, timeout=10, headers={
            "apikey": key, "Authorization": f"Bearer {key}",
            "Content-Type": "application/json", "Prefer": "return=minimal",
        })
    except requests.RequestException:
        pass


def wa_sidecar() -> str:
    return (get_setting("whatsapp_sidecar_url", "http://127.0.0.1:8790") or "").rstrip("/")


def wa_send(to: str, text: str) -> None:
    """Send a WhatsApp reply through the sidecar. Best-effort."""
    base = wa_sidecar()
    if not base:
        return
    try:
        requests.post(f"{base}/send", json={"to": to, "text": text}, timeout=10,
                      headers={"X-Token": get_setting("whatsapp_webhook_token", "") or ""})
    except requests.RequestException:
        pass


@app.get("/api/settings")
def get_settings(_: str = Depends(require_dashboard_auth)):
    def shown(key: str) -> str:
        val = get_setting(key)
        if not val:
            return ""
        return "set" if key in SECRET_SETTINGS else val
    return {
        "supabase_url": shown("supabase_url"),
        "supabase_service_key": shown("supabase_service_key"),
        "whatsapp_sidecar_url": shown("whatsapp_sidecar_url"),
        "whatsapp_webhook_token": shown("whatsapp_webhook_token"),
        "supabase_enabled": supabase_enabled(),
    }


@app.post("/api/settings")
def update_settings(payload: SettingsUpdate, request: Request, _: str = Depends(require_dashboard_auth)):
    check_same_origin(request)
    for key, value in payload.model_dump(exclude_unset=True).items():
        if value is not None:
            set_setting(key, value.strip())
    return {"status": "saved"}


@app.get("/api/whatsapp/status")
def whatsapp_status(_: str = Depends(require_dashboard_auth)):
    base = wa_sidecar()
    if not base:
        return {"connected": False, "configured": False, "qr": None}
    try:
        r = requests.get(f"{base}/status", timeout=10,
                         headers={"X-Token": get_setting("whatsapp_webhook_token", "") or ""})
        data = r.json() if r.status_code == 200 else {}
    except (requests.RequestException, ValueError):
        return {"connected": False, "configured": True, "qr": None,
                "error": "WhatsApp service unreachable."}
    return {"connected": bool(data.get("connected")), "configured": True, "qr": data.get("qr")}


@app.post("/api/whatsapp/inbound")
async def whatsapp_inbound(payload: WhatsAppInbound, request: Request):
    """Called by the WhatsApp sidecar for each inbound message. A valid 10-digit
    Indian mobile is stored (consent defaults to OFF) and its carrier looked up;
    the sender gets an acknowledgement. No location request is sent here."""
    expected = get_setting("whatsapp_webhook_token")
    if not expected:
        raise HTTPException(503, "WhatsApp webhook token is not configured.")
    if not compare_digest(request.headers.get("X-Token", ""), expected):
        raise HTTPException(401, "Invalid WhatsApp webhook token.")

    phone, valid, reason = None, False, None
    try:
        phone = normalize_indian_mobile(payload.text)
        valid = True
    except HTTPException as exc:
        reason = str(exc.detail)

    contact_id, operator, new_contact = None, None, False
    if valid:
        with db() as con:
            existing = con.execute("SELECT * FROM contacts WHERE phone=?", (phone,)).fetchone()
            if existing:
                contact_id, operator = existing["id"], existing["operator"]
            else:
                cur = con.execute(
                    "INSERT INTO contacts(name, phone, consent, consent_source, source, created_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (f"WhatsApp {phone[-4:]}", phone, 0, "Submitted via WhatsApp", "whatsapp", utc_now())
                )
                contact_id = cur.lastrowid
                new_contact = True
        if operator is None:
            operator = run_operator_lookup(contact_id, phone).get("operator")

    with db() as con:
        con.execute(
            "INSERT INTO whatsapp_inbound(from_wa, raw_text, parsed_phone, valid, reason, contact_id, received_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (payload.from_wa, payload.text, phone, 1 if valid else 0, reason, contact_id, utc_now())
        )
    supabase_insert("whatsapp_inbound", {
        "from_wa": payload.from_wa, "raw_text": payload.text, "parsed_phone": phone,
        "valid": valid, "reason": reason, "received_at": utc_now(),
    })
    if new_contact:
        supabase_insert("contacts", {
            "name": f"WhatsApp {phone[-4:]}", "phone": phone, "consent": False,
            "consent_source": "Submitted via WhatsApp", "operator": operator,
            "source": "whatsapp", "created_at": utc_now(),
        })

    if valid:
        ack = (f"Received {phone}. Carrier: {operator or 'unknown'}. Stored for review. "
               "A location request is only sent after an authorised user records consent "
               "on the dashboard — it is not automatic.")
    else:
        ack = f"That is not a valid 10-digit Indian mobile number ({reason}). Please resend just the number."
    wa_send(payload.from_wa, ack)
    return {"valid": valid, "phone": phone, "operator": operator,
            "contact_id": contact_id, "reason": reason, "replied": True}


@app.get("/api/whatsapp/inbound")
def list_whatsapp_inbound(_: str = Depends(require_dashboard_auth)):
    with db() as con:
        rows = con.execute("SELECT * FROM whatsapp_inbound ORDER BY id DESC LIMIT 200").fetchall()
    return [dict(r) for r in rows]



# ================= unified SMS + WhatsApp message intake workflow =================
SMS_WORKFLOW_PATCH_VERSION = "1.1.0"

class SmsIntakeCreate(BaseModel):
    message_id: int | None = None
    whatsapp_inbound_id: int | None = None
    target_mobile: str = Field(min_length=3, max_length=30)

class SmsIntakeReview(BaseModel):
    decision: str = Field(pattern="^(approved|rejected)$")
    notes: str = Field(default="", max_length=500)

class SmsCaseCreate(BaseModel):
    operator: str = Field(min_length=2, max_length=40)
    case_reference: str = Field(min_length=2, max_length=100)
    authorization_reference: str = Field(min_length=2, max_length=150)
    requester_name: str = Field(min_length=2, max_length=100)
    purpose: str = Field(min_length=10, max_length=500)
    confirm_authorized: bool


def ensure_sms_workflow_schema() -> None:
    """Additive migration only. Existing rows/tables are never dropped or rewritten."""
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS sms_intake (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_message_id INTEGER UNIQUE,
                whatsapp_inbound_id INTEGER,
                source_channel TEXT NOT NULL DEFAULT 'sms',
                sender TEXT NOT NULL,
                body TEXT NOT NULL,
                target_mobile TEXT NOT NULL,
                intake_code TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'Pending review',
                created_by TEXT NOT NULL,
                created_at TEXT NOT NULL,
                reviewed_by TEXT,
                reviewed_at TEXT,
                review_notes TEXT,
                is_simulation INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY(source_message_id) REFERENCES messages(id)
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS sms_intake_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                intake_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '',
                actor TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                FOREIGN KEY(intake_id) REFERENCES sms_intake(id)
            )
        """)
        cols = {row[1] for row in con.execute("PRAGMA table_info(telecom_requests)").fetchall()}
        if "sms_intake_id" not in cols:
            con.execute("ALTER TABLE telecom_requests ADD COLUMN sms_intake_id INTEGER")
        # Carrier lookup metadata is additive; existing intake rows are preserved.
        sms_intake_columns = {row[1] for row in con.execute("PRAGMA table_info(sms_intake)").fetchall()}
        for column, declaration in (
            ("operator", "TEXT"),
            ("operator_source_brand", "TEXT"),
            ("operator_lookup_at", "TEXT"),
            ("operator_lookup_error", "TEXT"),
            ("whatsapp_inbound_id", "INTEGER"),
            ("source_channel", "TEXT NOT NULL DEFAULT 'sms'"),
        ):
            if column not in sms_intake_columns:
                con.execute(f"ALTER TABLE sms_intake ADD COLUMN {column} {declaration}")

        con.execute("CREATE INDEX IF NOT EXISTS idx_sms_intake_status ON sms_intake(status, created_at DESC)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_sms_intake_mobile ON sms_intake(target_mobile, created_at DESC)")
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_sms_intake_whatsapp_source ON sms_intake(whatsapp_inbound_id) WHERE whatsapp_inbound_id IS NOT NULL")
        con.execute("CREATE INDEX IF NOT EXISTS idx_telecom_requests_sms_intake ON telecom_requests(sms_intake_id)")


def sms_mobile_candidates(text: str) -> list[str]:
    """Extract Indian mobile numbers, including common spaced forms like +91 88218 09999."""
    import re
    found: list[str] = []
    pattern = re.compile(r"(?<!\d)(?:\+?91[\s().-]*)?([6-9](?:[\s().-]*\d){9})(?!\d)")
    for match in pattern.finditer(text or ""):
        local = re.sub(r"\D", "", match.group(1))
        if len(local) == 10 and local[0] in "6789":
            normalized = "+91" + local
            if normalized not in found:
                found.append(normalized)
    return found


def sms_intake_audit(con, intake_id: int, action: str, details: str, actor: str) -> None:
    now = utc_now()
    con.execute(
        "INSERT INTO sms_intake_audit(intake_id,action,details,actor,occurred_at) VALUES(?,?,?,?,?)",
        (intake_id, action, details[:1000], actor[:100], now),
    )


@app.get("/sms-workflow", include_in_schema=False)
def sms_workflow_page(_: str = Depends(require_dashboard_auth)):
    ensure_sms_workflow_schema()
    html_path = os.path.join(os.path.dirname(__file__), "static", "sms-workflow.html")
    with open(html_path, "r", encoding="utf-8") as handle:
        return HTMLResponse(handle.read())


@app.get("/api/sms-intake/candidates")
def list_sms_intake_candidates(_: str = Depends(require_dashboard_auth)):
    ensure_sms_workflow_schema()
    with db() as con:
        sms_rows = con.execute("""
            SELECT m.id, m.phone, m.message, m.occurred_at
            FROM messages m
            LEFT JOIN sms_intake si ON si.source_message_id=m.id
            WHERE m.direction='incoming' AND si.id IS NULL
            ORDER BY m.id DESC LIMIT 200
        """).fetchall()
        whatsapp_rows = con.execute("""
            SELECT w.id, w.from_wa, w.raw_text, w.parsed_phone, w.received_at
            FROM whatsapp_inbound w
            LEFT JOIN sms_intake si ON si.whatsapp_inbound_id=w.id
            WHERE w.valid=1 AND w.parsed_phone IS NOT NULL AND si.id IS NULL
            ORDER BY w.id DESC LIMIT 200
        """).fetchall()
    result = []
    for row in sms_rows:
        numbers = sms_mobile_candidates(row["message"] or "")
        if numbers:
            result.append({
                "source_channel": "sms",
                "message_id": row["id"], "sender": row["phone"],
                "message": row["message"], "occurred_at": row["occurred_at"],
                "candidate_numbers": numbers,
            })
    for row in whatsapp_rows:
        try:
            target = normalize_indian_mobile(row["parsed_phone"] or row["raw_text"])
        except HTTPException:
            continue
        result.append({
            "source_channel": "whatsapp",
            "whatsapp_inbound_id": row["id"],
            "message_id": None,
            "sender": row["from_wa"],
            "message": row["raw_text"],
            "occurred_at": row["received_at"],
            "candidate_numbers": [target],
        })
    result.sort(key=lambda item: str(item.get("occurred_at") or ""), reverse=True)
    return result[:100]


@app.get("/api/sms-intake")
def list_sms_intake(_: str = Depends(require_dashboard_auth)):
    ensure_sms_workflow_schema()
    with db() as con:
        rows = con.execute("""
            SELECT si.*,
                   tr.id AS telecom_request_id,
                   tr.case_reference AS linked_case_reference,
                   tr.status AS case_status,
                   tr.operator AS case_operator
            FROM sms_intake si
            LEFT JOIN telecom_requests tr ON tr.sms_intake_id=si.id
            ORDER BY si.id DESC LIMIT 300
        """).fetchall()
    return [dict(row) for row in rows]


@app.post("/api/sms-intake")
def create_sms_intake(payload: SmsIntakeCreate, request: Request,
                      actor: str = Depends(require_dashboard_auth)):
    check_same_origin(request)
    ensure_sms_workflow_schema()
    target = normalize_indian_mobile(payload.target_mobile)
    if (payload.message_id is None) == (payload.whatsapp_inbound_id is None):
        raise HTTPException(400, "Provide exactly one source: message_id or whatsapp_inbound_id.")
    with db() as con:
        if payload.message_id is not None:
            message = con.execute(
                "SELECT id,phone,message,occurred_at FROM messages WHERE id=? AND direction='incoming'",
                (payload.message_id,),
            ).fetchone()
            if not message:
                raise HTTPException(404, "Incoming SMS message not found.")
            candidates = sms_mobile_candidates(message["message"] or "")
            if target not in candidates:
                raise HTTPException(400, "Selected number was not found in the incoming SMS body.")
            prior = con.execute("SELECT id FROM sms_intake WHERE source_message_id=?", (payload.message_id,)).fetchone()
            if prior:
                raise HTTPException(409, "This SMS is already in the intake queue.")
            source_channel = "sms"
            source_message_id = message["id"]
            whatsapp_inbound_id = None
            sender = message["phone"]
            body = message["message"]
        else:
            wa = con.execute(
                "SELECT id,from_wa,raw_text,parsed_phone,valid FROM whatsapp_inbound WHERE id=?",
                (payload.whatsapp_inbound_id,),
            ).fetchone()
            if not wa:
                raise HTTPException(404, "Incoming WhatsApp message not found.")
            if not wa["valid"] or not wa["parsed_phone"]:
                raise HTTPException(400, "This WhatsApp message does not contain a validated mobile number.")
            if normalize_indian_mobile(wa["parsed_phone"]) != target:
                raise HTTPException(400, "Selected number does not match the validated WhatsApp number.")
            prior = con.execute("SELECT id FROM sms_intake WHERE whatsapp_inbound_id=?", (payload.whatsapp_inbound_id,)).fetchone()
            if prior:
                raise HTTPException(409, "This WhatsApp message is already in the intake queue.")
            source_channel = "whatsapp"
            source_message_id = None
            whatsapp_inbound_id = wa["id"]
            sender = wa["from_wa"]
            body = wa["raw_text"]
        import secrets
        now = utc_now()
        intake_code = ("WA-" if source_channel == "whatsapp" else "SMS-") + secrets.token_hex(4).upper()
        cur = con.execute(
            "INSERT INTO sms_intake(source_message_id,whatsapp_inbound_id,source_channel,sender,body,target_mobile,intake_code,status,created_by,created_at,is_simulation) "
            "VALUES(?,?,?,?,?,?,?,'Pending review',?,?,0)",
            (source_message_id, whatsapp_inbound_id, source_channel, sender, body, target, intake_code, actor, now),
        )
        intake_id = cur.lastrowid
        sms_intake_audit(con, intake_id, "Intake created", f"Selected from an incoming {source_channel.upper()} message; not a telecom request.", actor)
        row = dict(con.execute("SELECT * FROM sms_intake WHERE id=?", (intake_id,)).fetchone())
    supabase_insert("sms_intake", {
        "sqlite_id": row["id"], "source_message_sqlite_id": source_message_id,
        "whatsapp_inbound_sqlite_id": whatsapp_inbound_id,
        "source_channel": source_channel, "sender": row["sender"], "body": row["body"],
        "target_mobile": target, "intake_code": intake_code, "status": row["status"],
        "created_by": actor, "created_at": now, "is_simulation": False,
    })
    return row


@app.post("/api/sms-intake/{intake_id}/review")
def review_sms_intake(intake_id: int, payload: SmsIntakeReview, request: Request,
                      actor: str = Depends(require_dashboard_auth)):
    check_same_origin(request)
    ensure_sms_workflow_schema()
    now = utc_now()
    new_status = "Approved" if payload.decision == "approved" else "Rejected"
    with db() as con:
        row = con.execute("SELECT * FROM sms_intake WHERE id=?", (intake_id,)).fetchone()
        if not row:
            raise HTTPException(404, "SMS intake not found.")
        if row["status"] == "Case created":
            raise HTTPException(409, "This intake already has a case and cannot be re-reviewed.")
        con.execute(
            "UPDATE sms_intake SET status=?,reviewed_by=?,reviewed_at=?,review_notes=? WHERE id=?",
            (new_status, actor, now, payload.notes.strip(), intake_id),
        )
        sms_intake_audit(con, intake_id, "Intake " + new_status.lower(), payload.notes.strip() or "No notes supplied.", actor)
        updated = dict(con.execute("SELECT * FROM sms_intake WHERE id=?", (intake_id,)).fetchone())
    return updated


# ================= SMS intake automatic carrier detection =================
SMS_OPERATOR_AUTODETECT_PATCH_VERSION = "1.0.0"


@app.post("/api/sms-intake/{intake_id}/detect-operator")
def detect_sms_intake_operator(intake_id: int, request: Request,
                              actor: str = Depends(require_dashboard_auth)):
    """Best-effort current-carrier lookup for an approved SMS intake number.

    This identifies the carrier only. It does not contact a telecom operator,
    send an SMS, submit a location request, or create a case.
    """
    check_same_origin(request)
    ensure_sms_workflow_schema()
    with db() as con:
        intake = con.execute("SELECT * FROM sms_intake WHERE id=?", (intake_id,)).fetchone()
    if not intake:
        raise HTTPException(404, "SMS intake not found.")
    if intake["status"] == "Rejected":
        raise HTTPException(409, "This SMS intake was rejected; carrier detection is disabled.")

    try:
        lookup_result = lookup_operator(intake["target_mobile"]) or {}
    except Exception as exc:
        lookup_result = {"operator": None, "error": str(exc)}

    source_brand = lookup_result.get("operator")
    operator = (canonical_carrier(source_brand) or str(source_brand).strip()) if source_brand else None
    lookup_error = None if operator else str(
        lookup_result.get("error") or "The carrier lookup returned no operator."
    )[:500]
    checked_at = utc_now()

    with db() as con:
        con.execute(
            "UPDATE sms_intake SET operator=?, operator_source_brand=?, operator_lookup_at=?, operator_lookup_error=? WHERE id=?",
            (operator, str(source_brand)[:100] if source_brand else None, checked_at, lookup_error, intake_id),
        )
        if operator:
            details = f"Best-effort current-carrier lookup identified {operator} (source brand: {source_brand}). No operator was contacted."
            action = "Carrier auto-detected"
        else:
            details = f"Carrier auto-detection did not return a result: {lookup_error}. No operator was contacted."
            action = "Carrier auto-detection inconclusive"
        sms_intake_audit(con, intake_id, action, details, actor)

    return {
        "status": "detected" if operator else "unknown",
        "intake_id": intake_id,
        "mobile": intake["target_mobile"],
        "operator": operator,
        "source_brand": source_brand,
        "checked_at": checked_at,
        "error": lookup_error,
        "note": "Best-effort current-carrier lookup via the existing Recharge.com integration. Its endpoint is undocumented; verify the result before relying on it.",
    }


# ================= end SMS intake automatic carrier detection =================


@app.post("/api/sms-intake/{intake_id}/create-case")
def create_case_from_sms_intake(intake_id: int, payload: SmsCaseCreate, request: Request,
                                actor: str = Depends(require_dashboard_auth)):
    """Create an authorised case draft. This does not transmit an operator command or SMS."""
    check_same_origin(request)
    ensure_sms_workflow_schema()
    if not payload.confirm_authorized:
        raise HTTPException(400, "Confirm that you are authorised to record this case.")
    operator = canonical_carrier(payload.operator) or payload.operator.strip()
    now = utc_now()
    with db() as con:
        intake = con.execute("SELECT * FROM sms_intake WHERE id=?", (intake_id,)).fetchone()
        if not intake:
            raise HTTPException(404, "SMS intake not found.")
        if intake["status"] != "Approved":
            raise HTTPException(409, "Review and approve the SMS intake before creating a case.")
        operator = canonical_carrier(intake["operator"]) if intake["operator"] else None
        if not operator:
            raise HTTPException(409, "Current operator has not been detected for this approved intake. Select the intake and run carrier lookup first.")
        existing = con.execute("SELECT id FROM telecom_requests WHERE sms_intake_id=?", (intake_id,)).fetchone()
        if existing:
            raise HTTPException(409, f"A case is already linked to this intake (#{existing['id']}).")
        protocol = con.execute("SELECT * FROM operator_protocols WHERE operator=?", (operator,)).fetchone()
        if protocol:
            preview = operator_request_preview(
                protocol["request_template"], intake["target_mobile"], payload.case_reference.strip()
            )
            protocol_note = "Configured operator protocol: " + str(protocol["protocol_reference"])
        else:
            preview = (
                "[MANUAL REVIEW REQUIRED - NO VERIFIED OPERATOR PROTOCOL CONFIGURED]\\n"
                f"Operator: {operator}\\n"
                f"Target mobile: {intake['target_mobile']}\\n"
                f"Case reference: {payload.case_reference.strip()}\\n"
                "This is an internal draft only. Insert an authorized, verified operator "
                "procedure before using this request externally."
            )
            protocol_note = "No verified operator protocol; manual review placeholder used."
        cur = con.execute(
            "INSERT INTO telecom_requests(mobile,operator,case_reference,authorization_reference,requester_name,purpose,request_text,status,created_by,created_at,updated_at,whatsapp_inbound_id,is_simulation,sms_intake_id) "
            "VALUES(?,?,?,?,?,?,?,'Draft',?,?,?,?,0,?)",
            (intake["target_mobile"], operator, payload.case_reference.strip(),
             payload.authorization_reference.strip(), payload.requester_name.strip(),
             payload.purpose.strip(), preview, actor, now, now, intake["whatsapp_inbound_id"], intake_id),
        )
        request_id = cur.lastrowid
        con.execute(
            "INSERT INTO telecom_request_audit(request_id,action,details,actor,occurred_at) VALUES(?,?,?,?,?)",
            (request_id, "Draft created from message intake", f"{(intake['source_channel'] or 'sms').upper()} intake #{intake_id}; internal code {intake['intake_code']}. {protocol_note} No request transmitted.", actor, now),
        )
        con.execute("UPDATE sms_intake SET status='Case created' WHERE id=?", (intake_id,))
        sms_intake_audit(con, intake_id, "Case draft created", f"Linked telecom request #{request_id}; no operator contacted.", actor)
        result = dict(con.execute("SELECT * FROM telecom_requests WHERE id=?", (request_id,)).fetchone())
    supabase_insert("telecom_requests", {
        "sqlite_id": result["id"], "sms_intake_sqlite_id": intake_id,
        "mobile": result["mobile"], "operator": operator, "case_reference": result["case_reference"],
        "authorization_reference": result["authorization_reference"], "requester_name": result["requester_name"],
        "purpose": result["purpose"], "request_text": result["request_text"], "status": "Draft",
        "created_by": actor, "created_at": now, "updated_at": now, "sms_intake_id": intake_id,
        "whatsapp_inbound_id": intake["whatsapp_inbound_id"], "is_simulation": False,
    })
    return result


@app.get("/api/sms-intake/{intake_id}/audit")
def get_sms_intake_audit(intake_id: int, _: str = Depends(require_dashboard_auth)):
    ensure_sms_workflow_schema()
    with db() as con:
        exists = con.execute("SELECT 1 FROM sms_intake WHERE id=?", (intake_id,)).fetchone()
        if not exists:
            raise HTTPException(404, "SMS intake not found.")
        rows = con.execute("SELECT * FROM sms_intake_audit WHERE intake_id=? ORDER BY id", (intake_id,)).fetchall()
    return [dict(row) for row in rows]


@app.post("/api/demo/run-sms-incident")
def run_sms_incident_simulation(request: Request, actor: str = Depends(require_dashboard_auth)):
    """Synthetic SMS-only end-to-end test. No real number, SMS, carrier or operator is contacted."""
    check_same_origin(request)
    ensure_sms_workflow_schema()
    import secrets
    now = utc_now()
    demo_mobile = "SIM-MOBILE-0001"  # Deliberately non-dialable fixture.
    case_reference = "SMS-DEMO-" + secrets.token_hex(4).upper()
    intake_code = "SMS-" + secrets.token_hex(4).upper()
    fake_sender = "SIM-SMS-SENDER"
    fake_body = "SIMULATION ONLY — sample target SIM-MOBILE-0001; no real subscriber data."
    fake_reply = "SIMULATED OPERATOR RESPONSE ONLY | CASE " + case_reference + " | Lat: 0.000000 Long: 0.000000 | NOT REAL DEVICE DATA"
    with db() as con:
        cur_msg = con.execute(
            "INSERT INTO messages(provider_message_id,direction,contact_id,phone,message,state,occurred_at,raw_json) VALUES(?, 'incoming', NULL, ?, ?, 'received', ?, ?) ",
            ("sim-sms-" + secrets.token_hex(8), fake_sender, fake_body, now, '{"simulation":true}'),
        )
        message_id = cur_msg.lastrowid
        cur_intake = con.execute(
            "INSERT INTO sms_intake(source_message_id,sender,body,target_mobile,intake_code,status,created_by,created_at,reviewed_by,reviewed_at,review_notes,is_simulation) "
            "VALUES(?,?,?,?,?,'Case created',?,?,?,?,?,1)",
            (message_id, fake_sender, fake_body, demo_mobile, intake_code, actor, now,
             actor, now, "Automatically approved inside the isolated simulator only."),
        )
        intake_id = cur_intake.lastrowid
        cur_case = con.execute(
            "INSERT INTO telecom_requests(mobile,operator,case_reference,authorization_reference,requester_name,purpose,request_text,status,external_submission_reference,created_by,submitted_by,submitted_at,response_sender,response_text,response_received_at,latitude,longitude,maps_link,created_at,updated_at,whatsapp_inbound_id,is_simulation,sms_intake_id) "
            "VALUES(?,?,?,?,?,?,?,'Response received','SIMULATION-NOT-SENT',?,?,?,?,?,?,?,?,?,?,?,NULL,1,?)",
            (demo_mobile, "SIMULATED-OPERATOR", case_reference, "SIMULATION-ONLY", "SMS Workflow Simulator",
             "Synthetic software test only; no person or device was contacted.",
             "SIMULATED REQUEST — DO NOT SUBMIT", actor, actor, now, "SIM-OPERATOR",
             fake_reply, now, 0.0, 0.0,
             "https://www.openstreetmap.org/?mlat=0&mlon=0#map=2/0/0", now, now, intake_id),
        )
        case_id = cur_case.lastrowid
        for action, details in [
            ("SMS intake simulated", "Synthetic SMS row; no SMS gateway used."),
            ("Case draft simulated", "Non-dialable fixture; no operator protocol or real request used."),
            ("Mock submission recorded", "SIMULATION-NOT-SENT; no external system contacted."),
            ("Mock reply parsed", "Synthetic sender and fictional coordinates 0,0."),
        ]:
            con.execute(
                "INSERT INTO telecom_request_audit(request_id,action,details,actor,occurred_at) VALUES(?,?,?,?,?)",
                (case_id, action, details, actor, now),
            )
        sms_intake_audit(con, intake_id, "Full SMS-only simulation completed", f"Synthetic case #{case_id}; no external systems contacted.", actor)
        intake = dict(con.execute("SELECT * FROM sms_intake WHERE id=?", (intake_id,)).fetchone())
        case = dict(con.execute("SELECT * FROM telecom_requests WHERE id=?", (case_id,)).fetchone())
    return {
        "simulation": True,
        "warning": "SIMULATION ONLY — no real number, SMS gateway, WhatsApp, carrier, operator or location system was contacted. SIM-MOBILE-0001 and coordinates 0,0 are fictional test fixtures.",
        "sms_intake": intake,
        "telecom_request": case,
        "steps": [
            "Synthetic inbound SMS record created in the SMS-only path.",
            "SMS intake row created and assigned an internal tracking code.",
            "Human-review stage represented by a simulator-only approval.",
            "Telecom case row created and linked by sms_intake_id.",
            "Mock submission and mock operator response recorded.",
            "Fictional coordinates parsed and labelled as simulation data.",
        ],
    }
# ================= end SMS-only intake workflow =================

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8789")), reload=False)
