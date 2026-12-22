import base64
import hashlib
import hmac
import json
import struct
from unittest import mock

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.contrib.auth import get_user_model
from django.urls import reverse

from app.tests.danish import DanishTestCase
from users import push
from users.models import PushSubscription


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Device:
    """A browser's side of a push subscription: it can decrypt messages."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = b"0123456789abcdef"
        self.public = self.key.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )

    def decrypt(self, body):
        """RFC 8291 from the receiving end."""
        salt, record_size, id_length = body[:16], *struct.unpack("!IB", body[16:21])
        server_public = body[21 : 21 + id_length]
        ciphertext = body[21 + id_length :]
        self.record_size = record_size
        server_key = ec.EllipticCurvePublicKey.from_encoded_point(
            ec.SECP256R1(), server_public
        )
        shared = self.key.exchange(ec.ECDH(), server_key)

        def expand(prk, info, length):
            return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()[:length]

        prk_key = hmac.new(self.auth, shared, hashlib.sha256).digest()
        ikm = expand(prk_key, b"WebPush: info\x00" + self.public + server_public, 32)
        prk = hmac.new(salt, ikm, hashlib.sha256).digest()
        cek = expand(prk, b"Content-Encoding: aes128gcm\x00", 16)
        nonce = expand(prk, b"Content-Encoding: nonce\x00", 12)
        plain = AESGCM(cek).decrypt(nonce, ciphertext, None)
        assert plain.endswith(b"\x02")
        return plain[:-1]


class PushTests(DanishTestCase):
    """Encrypting, signing and sending push messages."""

    def setUp(self):
        """A user with one device."""
        self.user = get_user_model().objects.create_user(username="anna", password="x")
        self.device = Device()
        self.subscription = PushSubscription.objects.create(
            user=self.user,
            endpoint="https://push.example.com/send/abc",
            p256dh=b64(self.device.public),
            auth=b64(self.device.auth),
        )

    def test_message_decrypts_on_the_device(self):
        """What the server encrypts, the device reads back."""
        body = push.encrypt(
            b'{"title": "Hej"}', self.subscription.p256dh, self.subscription.auth
        )
        self.assertEqual(self.device.decrypt(body), b'{"title": "Hej"}')
        self.assertEqual(self.device.record_size, 4096)

    def test_vapid_signature_verifies(self):
        """The JWT is signed by the key the browser was given."""
        header = push._vapid_header("https://push.example.com/send/abc")
        token = header.split("t=")[1].split(",")[0]
        key = header.split("k=")[1]
        self.assertEqual(key, push.public_key())
        head, claims, signature = token.split(".")
        raw = unb64(signature)
        der = encode_dss_signature(
            int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")
        )
        public = ec.EllipticCurvePublicKey.from_encoded_point(
            ec.SECP256R1(), unb64(key)
        )
        public.verify(der, f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))
        self.assertEqual(json.loads(unb64(claims))["aud"], "https://push.example.com")

    def test_key_stays_the_same(self):
        """Derived from SECRET_KEY: the same on every call and deploy."""
        self.assertEqual(push.public_key(), push.public_key())
        self.assertEqual(len(unb64(push.public_key())), 65)

    @mock.patch("users.push.requests.post")
    def test_deliver_sends_and_forgets_gone_devices(self, post):
        """A sent message is readable; a 410 removes the device."""
        post.return_value.status_code = 201
        post.return_value.ok = True
        self.assertEqual(
            push.deliver(self.user, {"title": "Hej", "body": "Test", "url": "/"}), 1
        )
        sent = post.call_args
        self.assertEqual(sent.kwargs["headers"]["Content-Encoding"], "aes128gcm")
        self.assertEqual(
            json.loads(self.device.decrypt(sent.kwargs["data"]))["body"], "Test"
        )

        post.return_value.status_code = 410
        post.return_value.ok = False
        push.deliver(self.user, {"title": "Hej"})
        self.assertFalse(PushSubscription.objects.exists())

    @mock.patch("users.tasks.send_push.delay")
    def test_notify_respects_the_users_choices(self, delay):
        """A kind turned off sends nothing."""
        push.notify(self.user, "friends", "Hej", "Med dig")
        delay.assert_called_once()
        self.user.push_friends = False
        self.user.save()
        push.notify(self.user, "friends", "Hej", "Med dig")
        self.assertEqual(delay.call_count, 1)

    def test_subscribe_and_unsubscribe(self):
        """The browser's subscription is saved for the signed-in user, and removed."""
        self.client.force_login(self.user)
        body = {
            "endpoint": "https://fcm.example.com/x",
            "keys": {"p256dh": "p", "auth": "a"},
        }
        response = self.client.post(
            reverse("push_subscribe"), json.dumps(body), content_type="application/json"
        )
        self.assertEqual(response.json()["devices"], 2)
        self.client.post(
            reverse("push_unsubscribe"),
            json.dumps({"endpoint": body["endpoint"]}),
            content_type="application/json",
        )
        self.assertEqual(self.user.push_subscriptions.count(), 1)

        bad = self.client.post(
            reverse("push_subscribe"), "{}", content_type="application/json"
        )
        self.assertEqual(bad.status_code, 400)

    def test_settings_page_has_the_panel(self):
        """Settings show the push box with the server key."""
        self.client.force_login(self.user)
        page = self.client.get(reverse("notifications"))
        self.assertContains(page, "Notifikationer på telefonen")
        self.assertContains(page, push.public_key())

    def test_service_worker_handles_push(self):
        """The worker shows notifications and opens their page."""
        response = self.client.get(reverse("service_worker"))
        self.assertContains(response, "showNotification")
        self.assertContains(response, "notificationclick")
