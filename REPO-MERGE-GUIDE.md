# GitHub merge guide

This archive is the complete application source tree with the WhatsApp-to-SMS-workflow
integration included. It is intended to replace/merge the corresponding source files
in the existing SMSGate repository, not to be extracted over a live VPS installation.

## Included integration

- Shared SMS + WhatsApp inbound candidate workflow.
- WhatsApp candidates enter the same intake, carrier lookup, review, audit, and case-draft
  path as SMS candidates.
- Explicit simulation action sends a fictional `SIMULATION ONLY` reply back to the
  original WhatsApp sender through the sidecar `/send` endpoint.
- It does not send to the target number contained in a message, use the SMS gateway for
  WhatsApp replies, contact telecom operators, or retrieve real location.
- WhatsApp sidecar Chrome configuration fix from the working source ZIP.
- Pinned upstream `whatsapp-web.js` compatibility patch installer (commit `38eb45b`).

## Local validation

From the project root:

```bash
python -m pip install -r requirements-dev.txt
python -m py_compile app.py tests/test_app.py tests/test_whatsapp_sms_workflow.py
python -m pytest -q
node --check whatsapp/index.js
```

Expected test result for this archive: **13 passed**.

## WhatsApp dependency compatibility

After installing sidecar dependencies, follow `whatsapp/UPSTREAM-COMPATIBILITY.md`.
The production VPS uses a separate Node runtime module directory; apply the pinned fix
there as documented. The example systemd unit is in `whatsapp/systemd/`.

## Production safety

Do not commit `.env`, `.env.*` secrets, database files, WhatsApp auth/session folders,
logs, Python virtual environments, or `node_modules`. `.env.example` is safe to commit.
The archive intentionally excludes all live credentials, database data, and linked-device
session data. Preserve the existing VPS `/etc/smsgate-whatsapp.env` and WhatsApp session.

The currently working production layout uses:

- Python dashboard: `127.0.0.1:8789`
- WhatsApp sidecar: `127.0.0.1:8791`
- WhatsApp sidecar URL configured in the dashboard: `http://127.0.0.1:8791`

Do not commit the VPS-only `TimeoutStopSec` override as an unreviewed replacement for
other service settings; the example unit is provided as a reference.
