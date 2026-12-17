"""HMAC signing for Vyon → GMS Broadcast SSO integration (must match GMS contract)."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from typing import Final

GMS_VYON_BROADCAST_SSO_SIGNING_PATH: Final = "/api/integrations/vyon/sso/broadcast"
GMS_VYON_BROADCAST_ACCESS_PATH: Final = "/api/integrations/vyon/broadcast/access"


def generate_request_nonce() -> str:
    return secrets.token_urlsafe(24)


def current_unix_timestamp() -> str:
    return str(int(time.time()))


def build_canonical_request(
    *,
    method: str,
    path: str,
    timestamp: str,
    nonce: str,
    raw_body: bytes,
) -> bytes:
    body_hash = hashlib.sha256(raw_body).hexdigest()
    parts = (method.upper(), path, timestamp.strip(), nonce.strip(), body_hash)
    return "\n".join(parts).encode("utf-8")


def sign_canonical_request(canonical: bytes, *, secret: str) -> str:
    material = secret.strip()
    if not material:
        raise ValueError("GMS integration secret is not configured")
    return hmac.new(material.encode("utf-8"), canonical, hashlib.sha256).hexdigest()