# SMSGate Consent Dashboard

A lightweight FastAPI web dashboard based on the user's uploaded project. It retains
carrier-name lookup and an operator alias directory, but removes the old operator
service-number / command-template routing and all location-query and GPS-extraction
logic. The system only sends an ordinary SMS to one saved recipient at a time after
recorded consent.

## Included

- Add contact with explicit consent record.
- Best-effort current-carrier lookup using the existing Recharge.com GraphQL query.
- Operator alias directory (`operator_directory.csv`): Jio, Airtel, Vi and BSNL.
- One-recipient normal SMS send through SMSGate Cloud.
- Incoming SMS dashboard inbox using signed SMSGate webhooks.
- Outbound sent/delivered/failed/cancelled status updates via webhooks.
- Contact consent revocation, after which sending and carrier lookup are blocked.
- Dashboard authentication, basic rate limits, HTTPS webhook signature verification and SQLite storage.

## Important limitations

1. This project cannot make an SMSGate account authorize itself. SMSGate API access must
   work for your account. Previously observed HTTP 403 responses are an external account /
   service access issue, not something code should bypass.
2. The Recharge.com GraphQL endpoint is the website's internal, undocumented endpoint.
   Carrier lookup is best-effort and can stop working if Recharge changes it. It is only
   called for a contact whose consent is recorded in this dashboard.
3. A successful SMSGate `202` means queued/accepted, not delivered. The Android phone,
   SIM, mobile permissions, balance/plan, carrier and network determine final delivery.
4. Incoming webhooks require a publicly reachable HTTPS URL. Running this dashboard only
   on `127.0.0.1` is not enough until HTTPS reverse proxy/tunnel is configured.
5. Carrier identification is informational only. It is not used to route messages to
   telecom service numbers. No HLR location requests, GPS extraction, operator service
   templates or arbitrary-number tracking code is included.

## Run locally on Windows or Linux

Python 3.10+ is required.

```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# Linux:
# source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env        # Windows PowerShell
# cp .env.example .env        # Linux
```

Edit `.env` and set:

- `SMSGATE_USERNAME` and `SMSGATE_PASSWORD` from the SMSGate Cloud account shown by the
  SMSGate app; or set a JWT token in `SMSGATE_ACCESS_TOKEN`. For this build the token needs
  `devices:list`, `messages:send`, `inbox:refresh`, `webhooks:list` and `webhooks:write`.
- `DASHBOARD_PASSWORD` to a unique strong password. This is the dashboard login, not your
  SMSGate password.
- `SMSGATE_PUBLIC_WEBHOOK_URL` and `SMSGATE_WEBHOOK_SIGNING_KEY` when webhook ingress is
  configured. The signing key is in SMSGate Android app → Settings → Webhooks. The configured
webhook route must be reachable on HTTPS from the phone/SMSGate service.

Start the server:

```bash
uvicorn app:app --host 127.0.0.1 --port 8789
```

Open `http://127.0.0.1:8789`. Browser Basic Auth will request `DASHBOARD_USER` and
`DASHBOARD_PASSWORD`.

## Ubuntu VPS install

Extract the ZIP on the VPS and run from the extracted project directory:

```bash
sudo bash scripts/install_ubuntu.sh
sudo nano /opt/smsgate-consent-dashboard/.env
sudo systemctl start smsgate-consent-dashboard
sudo systemctl status smsgate-consent-dashboard --no-pager
```

The service listens on `127.0.0.1:8789`, so it does not expose a new public port or
replace any existing application. For temporary private access from your PC, create an
SSH tunnel from Windows PowerShell:

```powershell
ssh -L 8789:127.0.0.1:8789 -p YOUR_SSH_PORT root@YOUR_VPS_IP
```

Then open `http://127.0.0.1:8789` on your PC.

For production webhooks, use a domain with valid HTTPS and an Nginx reverse proxy to
`http://127.0.0.1:8789`. Set `SMSGATE_PUBLIC_WEBHOOK_URL=https://your-domain` in `.env`.
The HTTPS proxy must forward `/webhook` to this app. Secure the rest of the dashboard
with a firewall or additional access controls; do not expose the app's raw HTTP port.

## First verification sequence

1. Log into the dashboard, click **Test SMSGate**. It calls `GET /3rdparty/v1/devices`.
   A success proves API authentication and account reachability.
2. Add a number whose owner has explicitly opted in. Do not use an arbitrary number.
3. Click **Check carrier**. The result comes from the best-effort Recharge lookup.
4. Send one ordinary test message to a device you control. A queued response from SMSGate
   is not proof of delivery; confirm the message on the destination phone.
5. For receiving, configure a public HTTPS URL and signing key, click **Register / verify
   SMSGate webhooks**, and send an SMS from a second phone to the SMSGate SIM.
6. Confirm the incoming message appears after the signed `sms:received` webhook reaches
   `/webhook`. The dashboard auto-refreshes the message list every 15 seconds.

## Automated tests

```bash
pip install -r requirements-dev.txt
pytest -q
```

The included tests use mocked SMSGate responses; they do not send a real SMS.

## API / webhook details

- Cloud API base URL: `https://api.sms-gate.app/3rdparty/v1`
- Send: `POST /messages` with `textMessage.text` and a single `phoneNumbers` item.
- Device connection check: `GET /devices`.
- Webhook registration: `POST /webhooks` once per event. This registers `sms:received`,
  `sms:sent`, `sms:delivered`, `sms:failed` and `sms:cancelled`.
- Receiver: `POST /webhook`. It verifies HMAC-SHA256 over the raw request body plus
  `X-Timestamp`, then stores idempotently in SQLite.

Official docs used for endpoint and payload formats:
- API: https://docs.sms-gate.app/integration/api/
- Public Cloud: https://docs.sms-gate.app/getting-started/public-cloud-server/
- Webhooks: https://docs.sms-gate.app/features/webhooks/
- OpenAPI: https://api.sms-gate.app/docs/index.html


## WhatsApp messages in the shared SMS workflow

WhatsApp inbound messages are now included in the same intake/review workflow as SMS.
Valid mobile-number messages appear in the incoming-candidate list; processing, carrier
lookup, review, audit, and case-draft operations use the shared workflow. For WhatsApp
intakes, the explicit **Run simulation + mock WhatsApp reply** action sends a clearly
labelled fictional response back to the original WhatsApp sender through the sidecar.
It does not send to the number contained in the message, use the SMS gateway, contact a
telecom operator, or retrieve a real location. The mock response is explicitly marked
`SIMULATION ONLY / NOT AN OPERATOR RESPONSE` and uses the fixed test coordinate `0,0`.

The WhatsApp sidecar listens on `127.0.0.1:8791` in the production deployment. Ensure
the dashboard's configured sidecar URL points to `http://127.0.0.1:8791` and that the
shared webhook token matches the sidecar environment. Do not commit `.env`, live tokens,
WhatsApp session data, database files, or runtime `node_modules`.

See `whatsapp/UPSTREAM-COMPATIBILITY.md` for the pinned upstream compatibility fix
required by the current WhatsApp Web page.
