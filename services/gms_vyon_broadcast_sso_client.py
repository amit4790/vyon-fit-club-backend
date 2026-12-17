"""Server-side client for GMS Vyon Broadcast SSO integration."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from core.config import settings
from core.gms_broadcast_sso_hmac import (
    GMS_VYON_BROADCAST_ACCESS_PATH,
    GMS_VYON_BROADCAST_SSO_SIGNING_PATH,
    build_canonical_request,
    current_unix_timestamp,
    generate_request_nonce,
    sign_canonical_request,
)
from schemas.broadcast_access import BroadcastAccessResponse
from schemas.broadcast_sso import BroadcastSsoHandoffResponse

logger = logging.getLogger(__name__)

HEADER_TIMESTAMP = "X-AsyncBiz-Vyon-Timestamp"
HEADER_NONCE = "X-AsyncBiz-Vyon-Nonce"
HEADER_SIGNATURE = "X-AsyncBiz-Vyon-Signature"


class GmsVyonBroadcastSsoConfigurationError(Exception):
    """Required GMS integration settings are missing."""


class GmsVyonBroadcastSsoUpstreamError(Exception):
    """GMS integration call failed (network, timeout, or non-success HTTP)."""


@dataclass(frozen=True)
class SignedGmsBroadcastRequest:
    raw_body: bytes
    timestamp: str
    nonce: str
    signature: str
    canonical: bytes


def build_signed_vyon_integration_request(
    *,
    signing_path: str,
    vyon_user_id: str,
    secret: str,
) -> SignedGmsBroadcastRequest:
    subject = str(vyon_user_id).strip()
    if not subject:
        raise ValueError("vyon_user_id is required")
    raw_body = json.dumps({"vyon_user_id": subject}, separators=(",", ":")).encode("utf-8")
    timestamp = current_unix_timestamp()
    nonce = generate_request_nonce()
    canonical = build_canonical_request(
        method="POST",
        path=signing_path,
        timestamp=timestamp,
        nonce=nonce,
        raw_body=raw_body,
    )
    signature = sign_canonical_request(canonical, secret=secret)
    return SignedGmsBroadcastRequest(
        raw_body=raw_body,
        timestamp=timestamp,
        nonce=nonce,
        signature=signature,
        canonical=canonical,
    )


def build_signed_broadcast_handoff_request(*, vyon_user_id: str, secret: str) -> SignedGmsBroadcastRequest:
    return build_signed_vyon_integration_request(
        signing_path=GMS_VYON_BROADCAST_SSO_SIGNING_PATH,
        vyon_user_id=vyon_user_id,
        secret=secret,
    )


def build_signed_broadcast_access_request(*, vyon_user_id: str, secret: str) -> SignedGmsBroadcastRequest:
    return build_signed_vyon_integration_request(
        signing_path=GMS_VYON_BROADCAST_ACCESS_PATH,
        vyon_user_id=vyon_user_id,
        secret=secret,
    )


def _validate_gms_integration_url(url: str) -> str:
    cleaned = url.strip()
    if not cleaned:
        raise GmsVyonBroadcastSsoConfigurationError()

    parsed = urlparse(cleaned)
    if parsed.scheme != "https":
        raise GmsVyonBroadcastSsoConfigurationError()
    if not parsed.hostname:
        raise GmsVyonBroadcastSsoConfigurationError()
    if parsed.username or parsed.password:
        raise GmsVyonBroadcastSsoConfigurationError()
    if parsed.path != GMS_VYON_BROADCAST_SSO_SIGNING_PATH:
        raise GmsVyonBroadcastSsoConfigurationError()
    if parsed.params or parsed.query or parsed.fragment:
        raise GmsVyonBroadcastSsoConfigurationError()

    _validate_gms_integration_url_port(parsed)

    return cleaned


def _gms_integration_url_for_path(*, configured_sso_url: str, signing_path: str) -> str:
    base = _validate_gms_integration_url(configured_sso_url)
    parsed = urlparse(base)
    rebuilt = parsed._replace(path=signing_path, params="", query="", fragment="")
    return rebuilt.geturl()


def _explicit_port_text(parsed) -> str | None:
    netloc = parsed.netloc
    if not netloc:
        return None
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[-1]
    if netloc.startswith("["):
        if "]:" not in netloc:
            return None
        return netloc.split("]:", 1)[1]
    if ":" not in netloc:
        return None
    return netloc.rsplit(":", 1)[-1]


def _validate_gms_integration_url_port(parsed) -> None:
    port_text = _explicit_port_text(parsed)
    if port_text is None:
        return
    if not port_text.isdigit():
        raise GmsVyonBroadcastSsoConfigurationError()
    port_num = int(port_text)
    if port_num < 1 or port_num > 65535:
        raise GmsVyonBroadcastSsoConfigurationError()


def _validate_settings() -> tuple[str, str, float]:
    url = _validate_gms_integration_url(settings.gms_vyon_broadcast_sso_url)
    secret = settings.gms_vyon_broadcast_sso_integration_secret.strip()
    if not secret:
        raise GmsVyonBroadcastSsoConfigurationError()
    timeout = settings.gms_vyon_broadcast_sso_request_timeout_seconds
    if timeout <= 0:
        raise GmsVyonBroadcastSsoConfigurationError()
    return url, secret, timeout


def _post_signed_vyon_integration(
    *,
    configured_sso_url: str,
    signing_path: str,
    signed: SignedGmsBroadcastRequest,
    secret: str,
    timeout: float,
) -> Any:
    _ = secret  # validated by caller
    url = _gms_integration_url_for_path(configured_sso_url=configured_sso_url, signing_path=signing_path)
    headers = {
        "Content-Type": "application/json",
        HEADER_TIMESTAMP: signed.timestamp,
        HEADER_NONCE: signed.nonce,
        HEADER_SIGNATURE: signed.signature,
    }
    try:
        with httpx.Client(timeout=timeout) as client:
            response = client.post(url, content=signed.raw_body, headers=headers)
    except httpx.TimeoutException as exc:
        logger.warning("GMS Vyon integration request timed out", extra={"path": signing_path})
        raise GmsVyonBroadcastSsoUpstreamError() from exc
    except httpx.HTTPError as exc:
        logger.warning(
            "GMS Vyon integration request failed",
            extra={"path": signing_path, "error_type": type(exc).__name__},
        )
        raise GmsVyonBroadcastSsoUpstreamError() from exc

    if response.status_code != 200:
        logger.warning(
            "GMS Vyon integration returned non-success status",
            extra={"status_code": response.status_code, "path": signing_path},
        )
        raise GmsVyonBroadcastSsoUpstreamError()

    try:
        return response.json()
    except ValueError as exc:
        logger.warning("GMS Vyon integration returned invalid JSON", extra={"path": signing_path})
        raise GmsVyonBroadcastSsoUpstreamError() from exc


def request_broadcast_handoff(*, vyon_user_id: str) -> BroadcastSsoHandoffResponse:
    configured_url, secret, timeout = _validate_settings()
    signed = build_signed_broadcast_handoff_request(vyon_user_id=vyon_user_id, secret=secret)
    payload = _post_signed_vyon_integration(
        configured_sso_url=configured_url,
        signing_path=GMS_VYON_BROADCAST_SSO_SIGNING_PATH,
        signed=signed,
        secret=secret,
        timeout=timeout,
    )
    try:
        handoff = BroadcastSsoHandoffResponse.model_validate(payload)
    except ValueError as exc:
        logger.warning(
            "GMS Broadcast SSO response failed validation",
            extra={"path": GMS_VYON_BROADCAST_SSO_SIGNING_PATH},
        )
        raise GmsVyonBroadcastSsoUpstreamError() from exc
    return handoff


def request_broadcast_access(*, vyon_user_id: str) -> BroadcastAccessResponse:
    configured_url, secret, timeout = _validate_settings()
    signed = build_signed_broadcast_access_request(vyon_user_id=vyon_user_id, secret=secret)
    payload = _post_signed_vyon_integration(
        configured_sso_url=configured_url,
        signing_path=GMS_VYON_BROADCAST_ACCESS_PATH,
        signed=signed,
        secret=secret,
        timeout=timeout,
    )
    try:
        return BroadcastAccessResponse.model_validate(payload)
    except ValueError as exc:
        logger.warning(
            "GMS Broadcast access response failed validation",
            extra={"path": GMS_VYON_BROADCAST_ACCESS_PATH},
        )
        raise GmsVyonBroadcastSsoUpstreamError() from exc