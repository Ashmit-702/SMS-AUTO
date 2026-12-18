#!/usr/bin/env python3
"""
operator_lookup.py — find the CURRENT mobile operator (carrier) of a phone number.

Uses recharge.com's public-facing GraphQL endpoint (the same check its website
runs when you type a number to recharge). It is MNP-aware: a ported number
returns the operator it is on now, not the one it was first issued by.

The endpoint is undocumented and may change or rate-limit without notice, so
callers must treat a failed lookup as "unknown", never as an error that blocks
other work. Only the standard library is used (no extra dependencies).

Usage:
    python operator_lookup.py 9876543210
    python operator_lookup.py +919876543210 9123456789     # several at once
"""

from __future__ import annotations

import json
import ssl
import sys
import urllib.error
import urllib.request

ENDPOINT = "https://www.recharge.com/v2/graphql"
DEFAULT_DIAL_CODE = "91"   # India
LOCALE = "en"
TIMEOUT_SECONDS = 15

QUERY = (
    "query op($phoneNumber:String!,$localeSlug:LocaleSlug!){"
    "productByAttributes(phoneNumber:$phoneNumber,localeSlug:$localeSlug){"
    "id brandName slug}}"
)


def to_e164(raw: str) -> str:
    """Normalise user input to E.164 (+<country><number>)."""
    raw = (raw or "").strip()
    digits = "".join(ch for ch in raw if ch.isdigit())
    if raw.startswith("+"):
        return "+" + digits
    if len(digits) == 10:                        # bare 10-digit Indian number
        return "+" + DEFAULT_DIAL_CODE + digits
    return "+" + digits


def lookup(raw_number: str) -> dict:
    """Return {"number", "operator", "slug", "id", "error"}.

    `operator` is the brand name (e.g. "Jio", "Airtel", "Vi", "BSNL") or None
    when the lookup failed; `error` then says why. Never raises on network errors.
    """
    phone = to_e164(raw_number)
    body = json.dumps({
        "query": QUERY,
        "variables": {"phoneNumber": phone, "localeSlug": LOCALE},
    }).encode()
    req = urllib.request.Request(
        ENDPOINT,
        data=body,
        headers={
            "Content-Type": "application/json",
            "recharge-label": "recharge.com",
            "Origin": "https://www.recharge.com",
            "User-Agent": "Mozilla/5.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, context=ssl.create_default_context(),
                                    timeout=TIMEOUT_SECONDS) as resp:
            data = json.loads(resp.read().decode())
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        return {"number": phone, "operator": None, "error": str(e)}

    if data.get("errors"):
        return {"number": phone, "operator": None,
                "error": data["errors"][0].get("message") or "Lookup error"}

    prod = (data.get("data") or {}).get("productByAttributes")
    if not prod or not prod.get("brandName"):
        return {"number": phone, "operator": None,
                "error": "No operator found (invalid number or not supported)"}

    return {"number": phone, "operator": prod["brandName"],
            "slug": prod.get("slug"), "id": prod.get("id"), "error": None}


def main() -> None:
    nums = sys.argv[1:] or [input("Enter phone number: ").strip()]
    for n in nums:
        r = lookup(n)
        if r["operator"]:
            print(f"{r['number']}  ->  {r['operator']}")
        else:
            print(f"{r['number']}  ->  (unknown)  [{r['error']}]")


if __name__ == "__main__":
    main()
