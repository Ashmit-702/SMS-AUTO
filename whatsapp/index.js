// WhatsApp sidecar for the SMSGate dashboard.
//
// - Links a WhatsApp number via QR (WhatsApp -> Linked devices).
// - Forwards each inbound message to the Python backend's /api/whatsapp/inbound.
// - Exposes /status (connection + current QR as a data URL) and /send.
//
// It never decides to locate anyone; it only relays messages. The backend
// validates/stores numbers and keeps locating behind a consent-gated step.
//
// Config via environment:
//   PORT                    port to listen on            (default 8790)
//   BACKEND_URL             Python backend base URL      (default http://127.0.0.1:8789)
//   WHATSAPP_WEBHOOK_TOKEN  shared secret with backend   (recommended)
//   WWEBJS_AUTH             session folder               (default ./.wwebjs_auth)
//   CHROME_PATH             Chrome/Chromium binary       (optional; see below)
//   PUPPETEER_EXECUTABLE_PATH  alias for CHROME_PATH      (optional)
//
// Chrome: leave CHROME_PATH unset to use the Chromium that Puppeteer manages
// (recommended — it is version-matched and survives Chrome updates). Set it
// only to force a specific system binary. Never hardcode an exact-version path.

const express = require('express');
const QRCode = require('qrcode');
const { Client, LocalAuth } = require('whatsapp-web.js');

const PORT = process.env.PORT || 8790;
const BACKEND_URL = (process.env.BACKEND_URL || 'http://127.0.0.1:8789').replace(/\/+$/, '');
const TOKEN = process.env.WHATSAPP_WEBHOOK_TOKEN || '';
// Optional: path to a Chrome/Chromium binary. Leave unset to use the Chromium
// that Puppeteer manages itself (version-matched to whatsapp-web.js). Only set
// this when you must use a specific system Chrome; do NOT pin an exact version
// path, because it breaks the moment Chrome updates.
const CHROME_PATH =
  process.env.PUPPETEER_EXECUTABLE_PATH || process.env.CHROME_PATH || '';

let currentQr = null;   // data URL while waiting to be scanned
let connected = false;

const client = new Client({
  authStrategy: new LocalAuth({ dataPath: process.env.WWEBJS_AUTH || './.wwebjs_auth' }),
  puppeteer: {
    // Use a specific binary only if explicitly configured; otherwise let
    // Puppeteer pick the Chromium it manages (portable, auto-updated).
    ...(CHROME_PATH ? { executablePath: CHROME_PATH } : {}),
    headless: true,
    args: [
      '--no-sandbox',
      '--disable-setuid-sandbox',
      '--disable-crash-reporter',
      '--disable-breakpad',
      '--disable-features=Crashpad',
      '--disable-dev-shm-usage'
    ],
  },
});

client.on('qr', async (qr) => {
  connected = false;
  try { currentQr = await QRCode.toDataURL(qr); } catch { currentQr = null; }
});
client.on('authenticated', () => { currentQr = null; });
client.on('ready', () => { connected = true; currentQr = null; console.log('WhatsApp ready'); });
client.on('disconnected', (r) => { connected = false; console.log('WhatsApp disconnected:', r); });

client.on('message', async (msg) => {
  if (!msg || typeof msg.body !== 'string') return;
  if (msg.from && msg.from.endsWith('@g.us')) return; // ignore group chats
  try {
    await fetch(`${BACKEND_URL}/api/whatsapp/inbound`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Token': TOKEN },
      body: JSON.stringify({ from_wa: msg.from, text: msg.body }),
    });
  } catch (e) { console.error('forward to backend failed:', e.message); }
});

client.initialize().catch((e) => {
  // Most commonly a browser-launch failure (missing/incompatible Chrome).
  const msg = e && e.message ? e.message : String(e);
  console.error('WhatsApp failed to initialize:', msg);
  if (CHROME_PATH) {
    console.error(
      `CHROME_PATH is set to "${CHROME_PATH}". Check that this binary exists ` +
      'and is executable, or unset it to use Puppeteer\'s managed Chromium.'
    );
  } else {
    console.error(
      'Puppeteer could not launch its managed Chromium. Run ' +
      '"npx puppeteer browsers install chrome" in the whatsapp/ folder, ' +
      'or set CHROME_PATH to a working Chrome/Chromium binary.'
    );
  }
});

const app = express();
app.use(express.json({ limit: '32kb' }));

function tokenOk(req, res) {
  if (!TOKEN) {
    res.status(503).json({ error: 'WHATSAPP_WEBHOOK_TOKEN is not configured' });
    return false;
  }
  if (req.get('X-Token') !== TOKEN) {
    res.status(401).json({ error: 'bad token' });
    return false;
  }
  return true;
}

app.get('/status', (req, res) => {
  if (!tokenOk(req, res)) return;
  res.json({ connected, qr: currentQr });
});

app.post('/send', async (req, res) => {
  if (!tokenOk(req, res)) return;
  const { to, text } = req.body || {};
  if (!to || !text) return res.status(400).json({ error: 'to and text are required' });
  try { await client.sendMessage(to, text); res.json({ status: 'sent' }); }
  catch (e) { res.status(502).json({ error: e.message }); }
});

app.listen(PORT, '127.0.0.1', () => console.log(`WhatsApp sidecar listening on 127.0.0.1:${PORT}, backend ${BACKEND_URL}`));
