from unittest import mock

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse

from app.tests.danish import DanishTestCase
from users import mail, mail_jobs
from users.models import MailMessage
from users.tests.test_mail import FakeResponse


@override_settings(
    RESEND_API_KEY="re_test",
    SITE_URL="https://t.example",
    BOOKS_URL="https://book.example",
)
class SiloBooksTests(DanishTestCase):
    def setUp(self):
        users = get_user_model().objects
        self.anna = users.create_user(
            username="anna", password="x", email="anna@example.com"
        )
        # A household profile with the same address, and one without an address
        self.annas_kid = users.create_user(
            username="kid", password="x", email="Anna@Example.com"
        )
        self.bo = users.create_user(username="bo", password="x")

    def test_the_announcement_goes_once_to_each_address(self):
        with mock.patch(
            "users.mail.requests.post", return_value=FakeResponse()
        ) as post:
            self.assertEqual(mail_jobs.books_announcement(), 1)
            self.assertEqual(mail_jobs.books_announcement(), 0)  # never twice
        self.assertEqual(post.call_count, 1)
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["to"], ["anna@example.com"])
        self.assertIn("lydbøger og e-bøger", body["subject"])
        self.assertIn("https://book.example", body["html"])
        self.assertEqual(
            MailMessage.objects.filter(kind=MailMessage.Kind.BOOKS).count(), 1
        )

    def test_the_announcement_is_in_the_users_language(self):
        self.anna.language = "en"
        self.anna.save()
        with mock.patch(
            "users.mail.requests.post", return_value=FakeResponse()
        ) as post:
            mail_jobs.books_announcement()
        self.assertIn("audiobooks", post.call_args.kwargs["json"]["subject"])

    def test_a_failed_send_is_tried_again(self):
        with mock.patch(
            "users.mail.requests.post",
            return_value=FakeResponse(500, {"message": "nej"}),
        ):
            mail_jobs.books_announcement()
        with mock.patch(
            "users.mail.requests.post", return_value=FakeResponse()
        ) as post:
            self.assertEqual(mail_jobs.books_announcement(), 1)
        self.assertEqual(post.call_count, 1)

    def test_the_welcome_mail_links_to_silobooks(self):
        with mock.patch(
            "users.mail.requests.post", return_value=FakeResponse()
        ) as post:
            mail.send(
                "anna@example.com",
                "welcome",
                "Hej",
                "mail/welcome.html",
                {"url": "https://t.example/v/x", "username": "anna", "expires": None},
                user=self.anna,
            )
        self.assertIn("https://book.example", post.call_args.kwargs["json"]["html"])

    def test_new_users_skip_the_home_card(self):
        self.assertTrue(self.anna.books_prompt_done)

    def test_the_home_card_shows_until_closed(self):
        get_user_model().objects.filter(id=self.anna.id).update(books_prompt_done=False)
        self.client.force_login(self.anna)
        self.assertTrue(self.client.get(reverse("home")).context["show_books"])
        self.client.post(reverse("dismiss_books_prompt"))
        self.assertFalse(self.client.get(reverse("home")).context["show_books"])

    def test_following_the_card_opens_silobooks_and_hides_it(self):
        get_user_model().objects.filter(id=self.anna.id).update(books_prompt_done=False)
        self.client.force_login(self.anna)
        response = self.client.get(reverse("open_books"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "https://book.example")
        self.anna.refresh_from_db()
        self.assertTrue(self.anna.books_prompt_done)
