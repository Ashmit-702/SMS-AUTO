from datetime import datetime, timezone, timedelta
from urllib.parse import quote
import app

BATCH_LIMIT = 20
PENDING_INTERVAL = timedelta(minutes=5)
PROCESSED_INTERVAL = timedelta(minutes=30)

VALID_STATES = {
    "pending", "processed", "sent",
    "delivered", "failed", "cancelled", "cancelling"
}

def now_utc():
    return datetime.now(timezone.utc)

def parse_time(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None

now = now_utc()
now_text = now.isoformat(timespec="seconds")

# Create tracking table and retrieve unresolved outgoing messages.
with app.db() as con:
    con.execute("""
        CREATE TABLE IF NOT EXISTS sms_status_reconciliation (
            provider_message_id TEXT PRIMARY KEY,
            last_checked_at TEXT,
            last_provider_state TEXT,
            last_http_status INTEGER,
            last_error TEXT,
            checks INTEGER NOT NULL DEFAULT 0
        )
    """)

    rows = con.execute("""
        SELECT m.id, m.provider_message_id, m.state,
               r.last_checked_at
        FROM messages m
        LEFT JOIN sms_status_reconciliation r
          ON r.provider_message_id = m.provider_message_id
        WHERE m.direction = 'outgoing'
          AND m.provider_message_id IS NOT NULL
          AND LOWER(m.state) IN
              ('pending', 'processed', 'sent', 'cancelling')
        ORDER BY m.id DESC
    """).fetchall()

due = []

for row in rows:
    state = str(row["state"]).lower()
    last_checked = parse_time(row["last_checked_at"])

    interval = (
        PROCESSED_INTERVAL
        if state == "processed"
        else PENDING_INTERVAL
    )

    if last_checked is None or now - last_checked >= interval:
        due.append(row)

due = due[:BATCH_LIMIT]

print("Time:", now_text)
print("Unresolved messages:", len(rows))
print("Due for checking:", len(due))

updated = 0
unchanged = 0
errors = 0

for row in due:
    message_id = str(row["provider_message_id"])
    previous = str(row["state"]).lower()
    http_status = None
    provider_state = None
    error = None

    try:
        response = app.gateway_request(
            "GET", "messages/" + quote(message_id, safe="")
        )
        http_status = response.status_code

        if http_status != 200:
            error = response.text[:500]
        else:
            result = response.json()
            provider_state = str(result.get("state") or "").strip().lower()

            if provider_state not in VALID_STATES:
                error = "Unrecognized provider state: " + provider_state
            else:
                # Optimistic update: don't overwrite a newer webhook update.
                with app.db() as con:
                    cur = con.execute("""
                        UPDATE messages
                        SET state = ?
                        WHERE id = ?
                          AND LOWER(state) = ?
                          AND direction = 'outgoing'
                    """, (provider_state, row["id"], previous))

                if cur.rowcount:
                    if provider_state != previous:
                        updated += 1
                        print(
                            f"Message {row['id']}: "
                            f"{previous} -> {provider_state}"
                        )
                    else:
                        unchanged += 1
                else:
                    print(
                        f"Message {row['id']}: skipped; "
                        "state changed concurrently"
                    )

    except Exception as exc:
        error = str(exc)[:500]

    if error:
        errors += 1
        print(f"Message {row['id']}: CHECK ERROR: {error}")

    with app.db() as con:
        con.execute("""
            INSERT INTO sms_status_reconciliation (
                provider_message_id, last_checked_at,
                last_provider_state, last_http_status,
                last_error, checks
            )
            VALUES (?, ?, ?, ?, ?, 1)
            ON CONFLICT(provider_message_id) DO UPDATE SET
                last_checked_at = excluded.last_checked_at,
                last_provider_state = excluded.last_provider_state,
                last_http_status = excluded.last_http_status,
                last_error = excluded.last_error,
                checks = sms_status_reconciliation.checks + 1
        """, (
            message_id, now_text, provider_state,
            http_status, error
        ))

print("\nReconciliation complete.")
print("Updated:", updated)
print("Unchanged:", unchanged)
print("Errors:", errors)
