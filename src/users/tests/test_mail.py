import base64
import hashlib
import hmac
import json
import time
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from app.tests.danish import DanishTestCase
from users import mail, mail_jobs, silo_onboarding
from users.models import MailMessage, SiloOnboarding

SECRET = "whsec_" + base64.b64encode(b"0123456789abcdef0123456789abcdef").decode()


def _sign(body, msg_id="msg_1", stamp=None):
    stamp = str(stamp or int(time.time()))
    key = base64.b64decode(SECRET.removeprefix("whsec_"))
    sig = base64.b64encode(
        hmac.new(key, f"{msg_id}.{stamp}.".encode() + body, hashlib.sha256).digest(),
    ).decode()
    return {
        "HTTP_SVIX_ID": msg_id,
        "HTTP_SVIX_TIMESTAMP": stamp,
        "HTTP_SVIX_SIGNATURE": f"v1,{sig}",
    }


class FakeResponse:
    def __init__(self, status=200, data=None):
        self.status_code = status
        self.ok = status < 400
        self._data = data or {"id": "re_123"}
        self.text = json.dumps(self._data)

    def json(self):
        return self._data


@override_settings(
    RESEND_API_KEY="re_test", RESEND_WEBHOOK_SECRET=SECRET, SITE_URL="https://t.example"
)
class MailTests(DanishTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="anna",
            password="x",
            email="anna@example.com",
        )

    def _send(self):
        with mock.patch(
            "users.mail.requests.post", return_value=FakeResponse()
        ) as post:
            message = mail.send(
                "anna@example.com",
                "test",
                "Hej",
                "mail/permissions.html",
                {"login_url": "https://t.example/login/", "max_mails": 3},
                user=self.user,
            )
        return message, post

    def test_send_logs_the_mail(self):
        message, post = self._send()
        self.assertEqual(message.status, "sent")
        self.assertEqual(message.resend_id, "re_123")
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["to"], ["anna@example.com"])
        self.assertIn("Log ind", body["html"])
        self.assertTrue(body["text"])

    @override_settings(RESEND_API_KEY="")
    def test_without_key_it_is_marked_failed(self):
        message = mail.send("a@b.dk", "test", "Hej", "mail/permissions.html", {})
        self.assertEqual(message.status, "failed")

    def test_webhook_updates_status_and_never_goes_back(self):
        message, _post = self._send()
        url = reverse("mail_webhook")
        for kind in ("email.delivered", "email.sent"):
            body = json.dumps({"type": kind, "data": {"email_id": "re_123"}}).encode()
            response = self.client.post(
                url, body, content_type="application/json", **_sign(body)
            )
            self.assertEqual(response.status_code, 200)
        message.refresh_from_db()
        self.assertEqual(message.status, "delivered")
        body = json.dumps(
            {
                "type": "email.bounced",
                "data": {"email_id": "re_123", "bounce": {"message": "No such user"}},
            },
        ).encode()
        self.client.post(url, body, content_type="application/json", **_sign(body))
        message.refresh_from_db()
        self.assertEqual(message.status, "bounced")
        self.assertEqual(message.detail, "No such user")

    def test_webhook_refuses_bad_signatures(self):
        body = b'{"type": "email.delivered", "data": {"email_id": "re_123"}}'
        headers = _sign(body)
        headers["HTTP_SVIX_SIGNATURE"] = "v1,AAAA"
        response = self.client.post(
            reverse("mail_webhook"), body, content_type="application/json", **headers
        )
        self.assertEqual(response.status_code, 400)
        old = _sign(body, stamp=int(time.time()) - 3600)
        response = self.client.post(
            reverse("mail_webhook"), body, content_type="application/json", **old
        )
        self.assertEqual(response.status_code, 400)

    def test_reset_password_sets_it_and_mails_a_new_link(self):
        admin = get_user_model().objects.create_superuser("boss", password="x")
        old = SiloOnboarding.objects.create(
            token="old",
            user=self.user,
            silo_username="anna",
            expires_at=timezone.now() + timedelta(days=3),
        )
        with mock.patch(
            "users.mail.requests.post", return_value=FakeResponse()
        ) as post:
            link, sent = silo_onboarding.reset_password(admin, self.user, "NyKode-1234")
        self.user.refresh_from_db()
        old.refresh_from_db()
        self.assertTrue(self.user.check_password("NyKode-1234"))
        self.assertTrue(self.user.silo_password)
        self.assertEqual(silo_onboarding.stored_password(self.user)[0], "NyKode-1234")
        self.assertTrue(old.revoked)
        self.assertTrue(link.is_active)
        self.assertEqual(sent.kind, MailMessage.Kind.PASSWORD)
        self.assertIn(link.token, post.call_args.kwargs["json"]["html"])

    def test_welcome_mail_leaves_silotrack_to_the_welcome_page(self):
        link = SiloOnboarding.objects.create(
            token="tok",
            user=self.user,
            silo_username="anna",
            account_created=True,
            expires_at=timezone.now() + timedelta(days=7),
        )
        with mock.patch(
            "users.mail.requests.post", return_value=FakeResponse()
        ) as post:
            silo_onboarding.mail_link(link)
        html = post.call_args.kwargs["json"]["html"]
        self.assertIn("Åbn din velkomstside", html)
        self.assertIn(link.token, html)
        self.assertNotIn("Bonus til dig", html)
        self.assertNotIn("bonus", html)

    @override_settings(ROOT_URLCONF="app.tests.admin_urls")
    def test_admin_can_send_one_digest_now(self):
        admin = get_user_model().objects.create_superuser("boss", password="x")
        self.client.force_login(admin)
        url = reverse("admin:silotrack_account", args=[self.user.id])
        with mock.patch(
            "users.mail.requests.post", return_value=FakeResponse()
        ) as post:
            response = self.client.post(url, {"action": "send_digest"}, follow=True)
        self.assertContains(response, "Ugens overblik er sendt til anna@example.com")
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.kwargs["json"]["to"], ["anna@example.com"])

    @override_settings(ROOT_URLCONF="app.tests.admin_urls")
    def test_admin_sends_a_welcome_mail_to_an_existing_user(self):
        admin = get_user_model().objects.create_superuser("boss", password="x")
        self.client.force_login(admin)
        url = reverse("admin:silotrack_account", args=[self.user.id])
        page = self.client.get(url)
        self.assertContains(page, "Har ikke fået en velkomstmail")
        users_page = self.client.get(reverse("admin:silotrack_users"))
        self.assertContains(
            users_page,
            '<span class="th-chip warn th-plain">Ingen velkomstmail</span>',
            count=2,
        )
        with mock.patch(
            "users.mail.requests.post", return_value=FakeResponse()
        ) as post:
            response = self.client.post(url, {"action": "welcome"}, follow=True)
        self.assertContains(response, "Velkomstmailen er sendt til anna@example.com")
        self.assertContains(response, "Har fået en velkomstmail")
        self.assertContains(response, "Kopiér besked")
        self.assertEqual(post.call_count, 1)
        link = SiloOnboarding.objects.get(user=self.user)
        self.assertTrue(link.is_active)
        self.assertIn(link.token, post.call_args.kwargs["json"]["html"])

        users_page = self.client.get(reverse("admin:silotrack_users"))
        self.assertContains(
            users_page,
            '<span class="th-chip warn th-plain">Ingen velkomstmail</span>',
            count=1,
        )

        # Again: the old link stops, a new one is sent
        with mock.patch("users.mail.requests.post", return_value=FakeResponse()):
            self.client.post(url, {"action": "welcome"})
        self.assertEqual(
            SiloOnboarding.objects.filter(user=self.user, revoked=False).count(), 1
        )

    @override_settings(ROOT_URLCONF="app.tests.admin_urls")
    def test_welcome_mail_in_the_chosen_language(self):
        admin = get_user_model().objects.create_superuser("boss", password="x")
        self.client.force_login(admin)
        url = reverse("admin:silotrack_account", args=[self.user.id])
        self.assertContains(self.client.get(url), "Som nu (automatisk, lige nu dansk)")
        with mock.patch(
            "users.mail.requests.post", return_value=FakeResponse()
        ) as post:
            self.client.post(url, {"action": "welcome", "language": "en"})
        self.user.refresh_from_db()
        self.assertEqual(self.user.language, "en")
        self.assertIn("Open your welcome page", post.call_args.kwargs["json"]["html"])

    @override_settings(ROOT_URLCONF="app.tests.admin_urls")
    def test_without_email_the_link_is_there_to_copy(self):
        self.user.email = ""
        self.user.save(update_fields=["email"])
        admin = get_user_model().objects.create_superuser("boss", password="x")
        self.client.force_login(admin)
        url = reverse("admin:silotrack_account", args=[self.user.id])
        with mock.patch("users.mail.requests.post") as post:
            response = self.client.post(url, {"action": "welcome"}, follow=True)
        post.assert_not_called()
        link = SiloOnboarding.objects.get(user=self.user)
        self.assertContains(response, "ingen e-mailadresse")
        self.assertContains(response, link.token)
        self.assertContains(response, "Kopiér link")

    def test_reset_password_refuses_short_ones(self):
        with self.assertRaises(silo_onboarding.SetupError):
            silo_onboarding.reset_password(None, self.user, "kort")

    def test_permission_reminders_at_most_three_a_month_apart(self):
        with mock.patch(
            "users.mail.requests.post", return_value=FakeResponse()
        ) as post:
            self.assertEqual(
                mail_jobs.permission_reminders({self.user.id: "limited"}), 1
            )
            self.assertEqual(
                mail_jobs.permission_reminders({self.user.id: "limited"}), 0
            )
            for _round in range(4):
                self.user.refresh_from_db()
                self.user.permission_mail_at = timezone.now() - timedelta(days=31)
                self.user.save()
                mail_jobs.permission_reminders({self.user.id: "limited"})
        self.assertEqual(post.call_count, 3)
        mail_jobs.permission_reminders({self.user.id: "ok"})
        self.user.refresh_from_db()
        self.assertEqual(self.user.permission_mails_sent, 0)

    def test_weekly_digest_once_a_week_with_wrapped_in_december(self):
        december = timezone.make_aware(timezone.datetime(2026, 12, 7, 9, 0))
        with mock.patch(
            "users.mail.requests.post", return_value=FakeResponse()
        ) as post:
            self.assertEqual(mail_jobs.weekly_digest(december), 1)
            self.assertEqual(mail_jobs.weekly_digest(december), 0)
        html = post.call_args.kwargs["json"]["html"]
        self.assertIn("Wrapped", html)
        self.assertIn("Vidste du", html)
        self.assertIn("List-Unsubscribe", post.call_args.kwargs["json"]["headers"])

    def test_weekly_digest_shows_new_titles_for_the_user(self):
        card = {
            "title": "Mindhunter",
            "year": 2017,
            "image": "https://silo/p.jpg",
            "url": "/details/tmdb/tv/3/mindhunter",
            "silo_url": "https://silo/item/m",
            "kind": "serie",
            "reason": "krimi",
        }
        with (
            mock.patch(
                "integrations.silo_new_for_you.new_for_you", return_value=[card]
            ) as new,
            mock.patch("users.mail.requests.post", return_value=FakeResponse()) as post,
        ):
            mail_jobs.weekly_digest()
        self.assertEqual(new.call_args.kwargs, {"days": 7, "limit": 5})
        html = post.call_args.kwargs["json"]["html"]
        self.assertIn("Nyt på serveren til dig", html)
        self.assertIn("https://t.example/details/tmdb/tv/3/mindhunter", html)

    def test_weekly_digest_goes_out_when_new_titles_fail(self):
        with (
            mock.patch(
                "integrations.silo_new_for_you.new_for_you", side_effect=RuntimeError
            ),
            mock.patch("users.mail.requests.post", return_value=FakeResponse()) as post,
        ):
            self.assertEqual(mail_jobs.weekly_digest(), 1)
        self.assertNotIn(
            "Nyt på serveren til dig", post.call_args.kwargs["json"]["html"]
        )

    def test_weekly_digest_shows_picks_from_recent_watches(self):
        from types import SimpleNamespace

        pick = SimpleNamespace(
            title=SimpleNamespace(
                content_id="m9",
                title="Zodiac",
                year=2007,
                image="https://silo/z.jpg",
                url="/details/tmdb/movie/9/zodiac",
                play_url="https://silo/watch/m9",
            )
        )
        rows = [{"seed": SimpleNamespace(title="Se7en"), "cards": [pick]}]
        with (
            mock.patch("app.discover_more.rated_rows", return_value=rows),
            mock.patch("integrations.silo_new_for_you.new_for_you", return_value=[]),
            mock.patch("users.mail.requests.post", return_value=FakeResponse()) as post,
        ):
            mail_jobs.weekly_digest()
        html = post.call_args.kwargs["json"]["html"]
        self.assertIn("Fordi du så Se7en", html)
        self.assertIn("https://t.example/details/tmdb/movie/9/zodiac", html)
        with (
            mock.patch("app.discover_more.rated_rows", side_effect=RuntimeError),
            mock.patch("users.mail.requests.post", return_value=FakeResponse()) as post,
        ):
            mail_jobs.send_digest(self.user, *mail_jobs.week_bounds())
        self.assertNotIn("Fordi du så", post.call_args.kwargs["json"]["html"])

    def test_unsubscribe_link_turns_the_digest_off(self):
        url = mail.unsubscribe_url(self.user).removeprefix("https://t.example")
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.post(url)
        self.user.refresh_from_db()
        self.assertFalse(self.user.weekly_digest_enabled)
