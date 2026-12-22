"""Web push to the installed app (and browsers that allow it).

Implemented with `cryptography` alone: the message is encrypted for the
device as "aes128gcm" (RFC 8291) and the request is signed with a VAPID key
(RFC 8292). The VAPID key is derived from SECRET_KEY, so it needs no setup
and stays the same across deploys; subscriptions made with one key stop
working if SECRET_KEY changes, and are then removed on their first failure.
"""

import base64
import functools
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import socket
import struct
import time
from email.utils import parseaddr
from urllib.parse import urlsplit

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

TIMEOUT = 10
TTL_SECONDS = 24 * 60 * 60
RECORD_SIZE = 4096
# The push service no longer knows the subscription: forget it
GONE = (404, 410)
KINDS = {
    "episodes": "push_episodes",
    "silo": "push_silo",
    "friends": "push_friends",
}


def _is_private_or_reserved_ip(ip):
    """Return True if an IP address targets loopback, private, link-local, or reserved space."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def is_valid_endpoint(endpoint):
    """Validate a Web Push subscription endpoint against SSRF and invalid schemes."""
    if not isinstance(endpoint, str) or not endpoint or len(endpoint) > 1000:
        return False
    parts = urlsplit(endpoint)
    if parts.scheme != "https" or not parts.hostname:
        return False
    if parts.username or parts.password:
        return False
    if getattr(settings, "PUSH_ALLOW_PRIVATE", False):
        return True

    host = parts.hostname.rstrip(".").lower()
    if (
        not host
        or host == "localhost"
        or host.endswith((".localhost", ".local", ".internal"))
    ):
        return False

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None

    if ip is not None:
        return not _is_private_or_reserved_ip(ip)

    if "." not in host:
        return False

    try:
        infos = socket.getaddrinfo(host, parts.port or 443, type=socket.SOCK_STREAM)
    except OSError:
        return True

    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        try:
            resolved = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            return False
        if _is_private_or_reserved_ip(resolved):
            return False
    return True


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _hkdf_expand(prk, info, length):
    """HKDF-Expand for one block (length <= 32), as RFC 8291 uses it."""
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()[:length]


def _public_bytes(key):
    return key.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )


def vapid_key():
    """The server's VAPID key, derived from SECRET_KEY."""
    return _vapid_key(settings.SECRET_KEY)


@functools.lru_cache(maxsize=2)
def _vapid_key(secret):
    seed = hashlib.sha256(f"silotrack-vapid:{secret}".encode()).digest()
    # Any value from 1 to the curve order minus one is a valid key
    order = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
    number = int.from_bytes(seed, "big") % (order - 1) + 1
    return ec.derive_private_key(number, ec.SECP256R1())


def public_key():
    """The VAPID public key for the browser, base64url."""
    return _b64(_public_bytes(vapid_key()))


def _subject():
    """Who to contact about these pushes: the site, when it is https."""
    if settings.SITE_URL.startswith("https://"):
        return settings.SITE_URL
    return "mailto:" + parseaddr(settings.MAIL_FROM)[1]


def _vapid_header(endpoint):
    parts = urlsplit(endpoint)
    claims = {
        "aud": f"{parts.scheme}://{parts.netloc}",
        "exp": int(time.time()) + 12 * 60 * 60,
        "sub": _subject(),
    }
    header = _b64(json.dumps({"typ": "JWT", "alg": "ES256"}).encode())
    payload = _b64(json.dumps(claims, separators=(",", ":")).encode())
    key = vapid_key()
    signature = key.sign(f"{header}.{payload}".encode(), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(signature)
    raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    token = f"{header}.{payload}.{_b64(raw)}"
    return f"vapid t={token}, k={_b64(_public_bytes(key))}"


def encrypt(payload, p256dh, auth, *, salt=None, server_key=None):
    """Encrypt payload bytes for a subscription; return the request body."""
    ua_public = _unb64(p256dh)
    auth_secret = _unb64(auth)
    server_key = server_key or ec.generate_private_key(ec.SECP256R1())
    as_public = _public_bytes(server_key)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    shared = server_key.exchange(ec.ECDH(), ua_key)

    prk_key = hmac.new(auth_secret, shared, hashlib.sha256).digest()
    ikm = _hkdf_expand(prk_key, b"WebPush: info\x00" + ua_public + as_public, 32)
    salt = salt or os.urandom(16)
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    cek = _hkdf_expand(prk, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf_expand(prk, b"Content-Encoding: nonce\x00", 12)

    # One record: the payload and the "last record" delimiter
    ciphertext = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    header = salt + struct.pack("!IB", RECORD_SIZE, len(as_public)) + as_public
    return header + ciphertext


def send_one(subscription, message):
    """Send one message to one subscription; False if it should be retried later."""
    if not is_valid_endpoint(subscription.endpoint):
        logger.warning(
            "Refusing push to unsafe endpoint for user %s", subscription.user_id
        )
        return False
    body = encrypt(
        json.dumps(message).encode(),
        subscription.p256dh,
        subscription.auth,
    )
    try:
        response = requests.post(
            subscription.endpoint,
            data=body,
            headers={
                "Authorization": _vapid_header(subscription.endpoint),
                "Content-Encoding": "aes128gcm",
                "Content-Type": "application/octet-stream",
                "TTL": str(TTL_SECONDS),
                "Urgency": "normal",
            },
            timeout=TIMEOUT,
            allow_redirects=False,
        )
    except requests.RequestException as error:
        logger.info("Push to %s failed: %s", subscription.user_id, error)
        return False
    if response.status_code in GONE:
        subscription.delete()
        return True
    if not response.ok:
        logger.warning(
            "Push to %s refused: %s %s",
            subscription.user_id,
            response.status_code,
            response.text[:200],
        )
        return False
    subscription.last_sent_at = timezone.now()
    subscription.save(update_fields=["last_sent_at"])
    return True


def notify(user, kind, title, body, url="/"):
    """Push a notification to every device of a user who wants this kind.

    Sent from a background job, so a slow push service never holds a page.
    """
    if not getattr(user, KINDS[kind]):
        return 0
    if not user.push_subscriptions.exists():
        return 0
    from users import tasks

    tasks.send_push.delay(user.id, {"title": title, "body": body, "url": url})
    return 1


def deliver(user, message):
    """Send a message to all of a user's devices now; return how many took it."""
    sent = 0
    for subscription in list(user.push_subscriptions.all()):
        if send_one(subscription, message):
            sent += 1
    return sent
