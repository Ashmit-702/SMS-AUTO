# WhatsApp sidecar

A small Node service that links a WhatsApp number (via QR) and bridges it to the
Python dashboard. It relays messages only; it never decides to locate anyone.

## Why a separate service

WhatsApp "Linked devices" (the QR flow) needs a WhatsApp Web client, which runs
on Node. The Python backend talks to this sidecar over HTTP.

## Run

```bash
cd whatsapp
npm install
# Install the Chromium that whatsapp-web.js drives (first run only):
npx puppeteer browsers install chrome
BACKEND_URL=http://127.0.0.1:8789 \
WHATSAPP_WEBHOOK_TOKEN=<same token you set in the dashboard> \
npm start
```

### Chrome / Chromium

By default the sidecar uses the Chromium that **Puppeteer manages itself**, which
is version-matched to `whatsapp-web.js` and keeps working across Chrome updates.
Do **not** hardcode a specific Chrome build path — pinning an exact version (e.g.
`.../chrome/linux-146.0.7680.31/...`) breaks WhatsApp the moment Chrome updates,
which shows up as "QR never appears / never connects".

If you must use a specific system Chrome, set `CHROME_PATH` (or
`PUPPETEER_EXECUTABLE_PATH`):

```bash
CHROME_PATH=/usr/bin/chromium-browser npm start
```

If the browser fails to launch, the sidecar now logs the reason on startup.

Then in the dashboard → **Integrations & settings**, set **WhatsApp service URL**
(`http://127.0.0.1:8790`) and the **WhatsApp webhook token** to the same value.
Open the **WhatsApp integration** card and scan the QR
(WhatsApp → Settings → Linked devices → Link a device).

## Flow

1. Someone sends a mobile number to the linked WhatsApp.
2. The sidecar POSTs it to the backend `/api/whatsapp/inbound` (with the token).
3. The backend validates it, stores it (consent OFF), looks up the carrier, and
   sends an acknowledgement back through this sidecar's `/send`.
4. Locating that number stays a manual, consent-gated action on the dashboard.

## Endpoints (token-protected)

- `GET /status` → `{ connected, qr }` (qr is a data URL while unlinked)
- `POST /send` → `{ to, text }`

Keep the token secret and run the sidecar on the same trusted host/network as the
backend; `/send` can send WhatsApp messages from the linked account.
