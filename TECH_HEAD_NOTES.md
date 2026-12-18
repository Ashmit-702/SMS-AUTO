# Integration handoff for the tech lead

## Purpose

This is the clean base for an ordinary, consent-based SMS workflow with carrier
identification. The original Electron / Python location-request pipeline is not
included in this package.

## Project modules

- `app.py` — FastAPI app, dashboard APIs, SQLite contacts/messages store, SMSGate
  send endpoint, webhook registration and signed webhook receiver.
- `operator_lookup.py` — best-effort MNP-aware carrier lookup copied from the
  submitted source project and tightened for phone validation/timeouts.
- `operator_directory.csv` — canonical carrier names and aliases only.
- `static/index.html` — contact, carrier lookup, send and inbox dashboard.

## Carrier directory contract

`operator_directory.csv` uses two columns:

```csv
carrier,aliases
Jio,Reliance Jio|JIO
Airtel,Bharti Airtel|Airtel India
Vi,Vodafone|Vodafone Idea|Idea|Vi India
BSNL,Bharat Sanchar Nigam Limited|Bharat Sanchar Nigam|BSNL India
```

Do not restore the previous `format,target_num` columns. Those values were used
for telecom service-number location requests and are intentionally excluded.

## Safe integration points

1. **Carrier-aware app logic:** read `contacts.operator` after a successful lookup.
   For example, a customer-support flow may display carrier-specific troubleshooting
   guidance or choose a compliant message variant. Keep sending to the saved contact's
   own phone number; do not replace the recipient with a carrier service number.
2. **Outbound SMS:** call `POST /api/send` with `{contact_id, message, confirm:true}`.
   The API verifies active consent and sends one recipient per request.
3. **Incoming SMS:** SMSGate sends `sms:received` to `/webhook`. The endpoint verifies
   HMAC and stores the message. Read the dashboard list from `GET /api/messages`.
4. **Delivery reports:** `sms:sent`, `sms:delivered`, `sms:failed` and `sms:cancelled`
   events update the outbound message state by provider message ID.

## Important

Recharge's GraphQL endpoint is undocumented and is not guaranteed stable. Carrier
lookup can fail independently of SMSGate send/receive. The dashboard surfaces lookup
errors rather than guessing a carrier. The SMSGate credentials and public HTTPS webhook
must be verified in the deployment environment before end-to-end production sign-off.
