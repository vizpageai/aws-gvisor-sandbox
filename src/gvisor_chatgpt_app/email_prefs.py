"""Marketing email opt-outs and signed unsubscribe links.

Links never contain the email address. Each address maps to an opaque
subscriber ID (an HMAC of the address), and each link carries a signature of
that ID, so links cannot be guessed or forged to unsubscribe someone else.
Opt-outs are stored by subscriber ID only.

Transactional mail (sign-in codes, receipts) is not affected by an opt-out.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import time
from typing import Any
from urllib.parse import urlencode

SECRET_ENV = "GVISOR_APP_EMAIL_LINK_SECRET"
_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SIG_RE = re.compile(r"^[0-9a-f]{32}$")


def _secret() -> bytes:
    value = os.environ.get(SECRET_ENV, "")
    if len(value) < 32:
        raise RuntimeError(f"{SECRET_ENV} must be set to at least 32 characters")
    return value.encode()


def normalize_email(email: str) -> str:
    return email.strip().lower()


def subscriber_id(email: str) -> str:
    return hmac.new(_secret(), b"subscriber:" + normalize_email(email).encode(), hashlib.sha256).hexdigest()[:32]


def _signature(sid: str) -> str:
    return hmac.new(_secret(), b"unsubscribe:" + sid.encode(), hashlib.sha256).hexdigest()[:32]


def unsubscribe_url(base_url: str, email: str) -> str:
    sid = subscriber_id(email)
    return f"{base_url.rstrip('/')}/email/unsubscribe?{urlencode({'u': sid, 't': _signature(sid)})}"


def verify(sid: str, signature: str) -> bool:
    if not isinstance(sid, str) or not isinstance(signature, str):
        return False
    if not _ID_RE.match(sid) or not _SIG_RE.match(signature):
        return False
    return hmac.compare_digest(_signature(sid), signature)


def _key(sid: str) -> dict[str, str]:
    return {"identity_hash": f"email_optout#{sid}"}


def record_opt_out(table: Any, sid: str) -> None:
    table.put_item(
        Item={
            **_key(sid),
            "record_type": "email_optout",
            "opted_out_at": int(time.time()),
        }
    )


def is_opted_out(table: Any, email: str) -> bool:
    return "Item" in table.get_item(Key=_key(subscriber_id(email)), ConsistentRead=True)
