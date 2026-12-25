"""Browser / home-screen app push notifications (ADR-146), with no third-party account or key.

The browser (Chrome, Edge, Firefox, Safari on a Mac, and an iPhone home-screen app from iOS 16.4)
subscribes with its own push service and hands us an endpoint plus two keys. We sign each request
with our own VAPID key (RFC 8292) and encrypt the message for that browser (RFC 8291, aes128gcm),
so the push service only ever sees ciphertext. Built on `cryptography` and `pyjwt`, which the
backend already depends on.

Everything is stored in app_settings: the VAPID key pair (made on first use) and the list of
subscribed devices. A device that its push service reports gone (404 / 410) is removed.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import jwt
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models import AppSetting
from app.services import runtime_settings

log = logging.getLogger("aiops.webpush")

VAPID_KEY = "webpush_vapid"
SUBS_KEY = "webpush_subscriptions"
MAX_DEVICES = 20
# Only real push services: the endpoint comes from the browser, so never let it point anywhere else.
PUSH_HOSTS = ("fcm.googleapis.com", "updates.push.services.mozilla.com", "web.push.apple.com")
PUSH_SUFFIXES = (".notify.windows.com", ".push.apple.com", ".push.services.mozilla.com", ".googleapis.com")


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64u(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def allowed_endpoint(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and parts.port in (None, 443) and \
        (host in PUSH_HOSTS or host.endswith(PUSH_SUFFIXES))


# ---- keys and devices ----------------------------------------------------------------------------

def _raw_public(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def vapid(session: Session, create: bool = False) -> dict[str, str] | None:
    """{"private_pem", "public"} or None. With create, makes the pair once (safe with several api processes)."""
    row = session.get(AppSetting, VAPID_KEY)
    if row is not None or not create:
        return row.value if row is not None else None
    key = ec.generate_private_key(ec.SECP256R1())
    value = {
        "private_pem": key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()).decode(),
        "public": b64u(_raw_public(key.public_key())),
    }
    session.execute(text("INSERT INTO app_settings (key, value, updated_by, updated_at) "
                         "VALUES (:k, CAST(:v AS jsonb), 'system', now()) ON CONFLICT (key) DO NOTHING"),
                    {"k": VAPID_KEY, "v": json.dumps(value)})
    session.flush()
    session.expire_all()
    row = session.get(AppSetting, VAPID_KEY)
    return row.value if row is not None else None


def devices(session: Session) -> list[dict[str, Any]]:
    row = session.get(AppSetting, SUBS_KEY)
    return list(row.value) if row is not None and isinstance(row.value, list) else []


def _save(session: Session, subs: list[dict[str, Any]]) -> None:
    runtime_settings.locked_row(session, SUBS_KEY, []).value = subs
    session.flush()


def subscribe(session: Session, endpoint: str, p256dh: str, auth: str, label: str) -> list[dict[str, Any]]:
    # Validate the keys now, so a bad subscription fails here and not at 3 a.m.
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64u(p256dh))
    if len(unb64u(auth)) != 16:
        raise ValueError("auth must be 16 bytes")
    subs = [s for s in devices(session) if s.get("endpoint") != endpoint]
    subs.append({"endpoint": endpoint, "p256dh": p256dh, "auth": auth, "label": label[:80],
                 "created_at": datetime.now(UTC).isoformat()})
    _save(session, subs[-MAX_DEVICES:])
    return devices(session)


def unsubscribe(session: Session, endpoint: str | None) -> list[dict[str, Any]]:
    _save(session, [s for s in devices(session) if endpoint is not None and s.get("endpoint") != endpoint])
    return devices(session)


# ---- sending -------------------------------------------------------------------------------------

def encrypt(payload: bytes, p256dh: str, auth: str, *, _ephemeral: ec.EllipticCurvePrivateKey | None = None,
            _salt: bytes | None = None) -> bytes:
    """RFC 8291 message encryption, one aes128gcm record. The underscore arguments are for the RFC's test vector."""
    ua_public = unb64u(p256dh)
    peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    ephemeral = _ephemeral or ec.generate_private_key(ec.SECP256R1())
    as_public = _raw_public(ephemeral.public_key())
    shared = ephemeral.exchange(ec.ECDH(), peer)
    ikm = HKDF(algorithm=hashes.SHA256(), length=32, salt=unb64u(auth),
               info=b"WebPush: info\x00" + ua_public + as_public).derive(shared)
    salt = _salt or os.urandom(16)
    cek = HKDF(algorithm=hashes.SHA256(), length=16, salt=salt, info=b"Content-Encoding: aes128gcm\x00").derive(ikm)
    nonce = HKDF(algorithm=hashes.SHA256(), length=12, salt=salt, info=b"Content-Encoding: nonce\x00").derive(ikm)
    body = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    return salt + (4096).to_bytes(4, "big") + bytes([len(as_public)]) + as_public + body


def _vapid_header(keys: dict[str, str], endpoint: str, subject: str) -> str:
    parts = urlsplit(endpoint)
    claims = {"aud": f"{parts.scheme}://{parts.netloc}", "exp": int(time.time()) + 12 * 3600, "sub": subject}
    token = jwt.encode(claims, keys["private_pem"], algorithm="ES256")
    return f"vapid t={token}, k={keys['public']}"


def _subject(session: Session) -> str:
    row = session.get(AppSetting, "phone_access")   # the panel's own https address, when phone access is on
    url = row.value.get("url") if row is not None and isinstance(row.value, dict) else None
    return url or "mailto:aiops-centre@example.com"


def tag_of(message: dict[str, Any]) -> str:
    """One entry per thing to look at. The event name alone was the same for every task, so a browser swapped
    the previous note for the new one without popping up (ADR-232). notifier.ts uses the same tag."""
    parts = urlsplit(str(message.get("url") or ""))
    return f"{message.get('event')}:{parts.path}" + (f"?{parts.query}" if parts.query else "")


def send_one(keys: dict[str, str], sub: dict[str, Any], message: dict[str, Any], subject: str) -> int:
    """HTTP status from the push service (0 = network error)."""
    payload = json.dumps({"title": message.get("title"), "body": message.get("body"),
                          "url": message.get("url"), "tag": tag_of(message)}, ensure_ascii=False).encode()
    req = urllib.request.Request(sub["endpoint"], data=encrypt(payload, sub["p256dh"], sub["auth"]), method="POST",
                                 headers={"Authorization": _vapid_header(keys, sub["endpoint"], subject),
                                          "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
                                          "TTL": "86400", "Urgency": "high"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 - endpoint checked by allowed_endpoint
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except Exception as exc:  # noqa: BLE001
        log.warning("web push failed: %s", type(exc).__name__)
        return 0


def send(session: Session, message: dict[str, Any]) -> tuple[int, int]:
    """Push to every subscribed device: (delivered, devices). Devices that are gone are removed."""
    keys = vapid(session)
    subs = devices(session)
    if keys is None or not subs:
        return 0, 0
    subject = _subject(session)
    ok, gone = 0, []
    for sub in subs:
        if not allowed_endpoint(sub.get("endpoint", "")):
            continue
        status = send_one(keys, sub, message, subject)
        if 200 <= status < 300:
            ok += 1
        elif status in (404, 410):
            gone.append(sub["endpoint"])
        else:
            log.warning("web push to %s refused: HTTP %s", urlsplit(sub["endpoint"]).hostname, status)
    if gone:
        _save(session, [s for s in subs if s["endpoint"] not in gone])
    return ok, len(subs)
