# WhatsApp Web compatibility fix

The production VPS required upstream `whatsapp-web.js` commit `38eb45b` because
its bundled `WAWebSocketModel.Socket` lookup no longer matched the current
WhatsApp Web page. The sidecar dependency remains pinned by `package-lock.json`;
this script applies the upstream `Client.js` implementation used by the working
VPS without changing the rest of the dependency tree.

After `npm ci`, apply it to the local sidecar dependency tree:

```bash
cd whatsapp
npm ci
bash apply-upstream-fix.sh
```

On the production VPS, the systemd unit uses a separate runtime module directory.
Apply the same fix there explicitly:

```bash
WWEBJS_NODE_MODULES=/var/lib/smsgate-whatsapp/runtime/node_modules \
  bash /opt/smsgate-consent-dashboard/whatsapp/apply-upstream-fix.sh
```

The script backs up the prior `Client.js` before replacing it. It does not touch
the WhatsApp session or dashboard database. The source is pinned to commit
`38eb45b`; do not replace it with an unpinned `main` branch URL.
