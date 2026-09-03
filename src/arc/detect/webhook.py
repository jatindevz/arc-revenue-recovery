"""Webhook authentication.

Razorpay signs each webhook with HMAC-SHA256 over the **raw request body**,
keyed by the webhook secret, and sends the hex digest in ``X-Razorpay-Signature``.

Two details that are easy to get wrong and both are security bugs:

1. The HMAC must be computed over the exact bytes received. Parsing the JSON and
   re-serialising it changes whitespace and key order, so the digest stops
   matching for legitimate requests — and the usual "fix" is to disable
   verification. The API layer therefore reads ``await request.body()`` and hands
   these bytes straight here, before any parsing.
2. Comparison must be constant-time. A plain ``==`` on a hex digest leaks timing
   information that lets an attacker recover a valid signature byte by byte.
"""

from __future__ import annotations

import hashlib
import hmac


class WebhookAuthError(Exception):
    """Raised on any signature failure. Callers must map this to HTTP 401 and
    must not fall through to processing the payload."""


def compute_signature(raw_body: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def verify_signature(raw_body: bytes, signature: str | None, secret: str | None) -> None:
    """Raise ``WebhookAuthError`` unless the signature is valid.

    An absent secret raises rather than skipping the check. "No secret
    configured, so accept everything" turns a public endpoint into an
    unauthenticated write path into the money pipeline, and it is exactly the
    kind of default that survives into production unnoticed.
    """
    if not secret:
        raise WebhookAuthError(
            "RAZORPAY_WEBHOOK_SECRET is not configured; refusing to accept "
            "unauthenticated webhooks. Set the secret or disable the endpoint."
        )
    if not signature:
        raise WebhookAuthError("missing X-Razorpay-Signature header")
    expected = compute_signature(raw_body, secret)
    if not hmac.compare_digest(expected, signature.strip()):
        raise WebhookAuthError("signature mismatch")


def verify_bearer(presented: str | None, expected: str | None) -> bool:
    """Constant-time bearer-token check for the admin API.

    Returns False when no token is configured, so an unset ``ARC_ADMIN_TOKEN``
    locks the admin surface shut instead of opening it. The API startup check
    refuses to bind at all in that state; this is the second line of defence.
    """
    if not expected or not presented:
        return False
    token = presented.removeprefix("Bearer ").strip()
    return hmac.compare_digest(token, expected)
