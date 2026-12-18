from __future__ import annotations

import csv
from contextlib import asynccontextmanager, contextmanager
import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from secrets import compare_digest
from typing import Any
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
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
WEBHOOK_SIGNING_KEY = os.getenv("SMSGATE_WEBHOOK_SIGNING_KEY", "")
DASHBOARD_USER = os.getenv("DASHBOARD_USER", "admin")
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
DAILY_SEND_LIMIT = max(1, int(os.getenv("DAILY_SEND_LIMIT", "50")))
MIN_SEND_INTERVAL_SECONDS = max(0, int(os.getenv("MIN_SEND_INTERVAL_SECONDS", "5")))
WEBHOOK_MAX_AGE_SECONDS = max(30, int(os.getenv("WEBHOOK_MAX_AGE_SECONDS", "300")))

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
            """
        )
        # Gentle forward migrations for databases created by the initial safe build.
        cols = {row[1] for row in con.execute("PRAGMA table_info(contacts)").fetchall()}
        for name, declaration in (
            ("consent_source", "TEXT"),
            ("consent_revoked_at", "TEXT"),
        ):
            if name not in cols:
                con.execute(f"ALTER TABLE contacts ADD COLUMN {name} {declaration}")


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(title="SMSGate Consent Dashboard", version="1.2.0", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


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


class WebhookSetupRequest(BaseModel):
    confirm: bool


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


ASSIGNMENT_STATUSES = {"Pending", "Assigned", "In Progress", "Completed", "Rejected"}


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
        row = con.execute("SELECT * FROM contacts WHERE id=?", (cur.lastrowid,)).fetchone()
    return dict(row)


@app.post("/api/contacts/{contact_id}/revoke")
def revoke_consent(contact_id: int, request: Request, _: str = Depends(require_dashboard_auth)):
    check_same_origin(request)
    with db() as con:
        cur = con.execute("UPDATE contacts SET consent=0, consent_revoked_at=? WHERE id=?", (utc_now(), contact_id))
        if cur.rowcount == 0:
            raise HTTPException(404, "Contact not found.")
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
    result = lookup_operator(contact["phone"])
    if not result.get("operator"):
        raise HTTPException(502, f"Carrier lookup failed: {result.get('error') or 'No carrier returned'}")
    canonical = canonical_carrier(result["operator"])
    with db() as con:
        con.execute("UPDATE contacts SET operator=?, operator_lookup_at=? WHERE id=?",
                    (canonical, utc_now(), contact_id))
    return {"operator": canonical, "source_brand": result["operator"],
            "note": "Best-effort carrier check; Recharge's endpoint is undocumented and may change."}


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
    event_id = str(envelope.get("id") or payload.get("messageId") or "")
    if event == "sms:received":
        phone = str(payload.get("sender") or "Unknown")
        try:
            phone = normalize_indian_mobile(phone)
        except HTTPException:
            pass  # Keep short codes / non-Indian sender identifiers as supplied.
        message = str(payload.get("message") or "")
        if not message:
            message = "[Empty SMS body]"
        key = event_id or hashlib.sha256(raw).hexdigest()
        with db() as con:
            contact = con.execute("SELECT id FROM contacts WHERE phone=?", (phone,)).fetchone()
            try:
                con.execute(
                    "INSERT INTO messages(provider_message_id,direction,contact_id,phone,message,state,occurred_at,raw_json) VALUES(?,?,?,?,?,?,?,?)",
                    ("in:" + key, "incoming", contact["id"] if contact else None, phone, message,
                     "received", str(payload.get("receivedAt") or utc_now()), raw.decode("utf-8", "replace"))
                )
            except sqlite3.IntegrityError:
                pass  # SMSGate may retry an event. Keep it idempotent.
    elif event in {"sms:sent", "sms:delivered", "sms:failed", "sms:cancelled"}:
        provider_id = str(payload.get("messageId") or "")
        if provider_id:
            state = event.split(":", 1)[1]
            with db() as con:
                con.execute("UPDATE messages SET state=?, raw_json=? WHERE provider_message_id=? AND direction='outgoing'",
                            (state, raw.decode("utf-8", "replace"), provider_id))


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
    with db() as con:
        rows = con.execute("SELECT * FROM messages ORDER BY id DESC LIMIT 250").fetchall()
    return [dict(r) for r in rows]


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
        "triggerWebhooks": True,
    }
    response = gateway_request("POST", "inbox/refresh", json=body)
    if response.status_code not in (200, 202, 204):
        raise response_error(response, "inbox refresh")
    return {"status": "refresh_requested", "note": "SMSGate will refresh the phone inbox and send matching webhook events."}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8789")), reload=False)
