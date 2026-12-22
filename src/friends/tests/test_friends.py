from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from app.models import Item, MediaTypes, Movie, Sources, Status, UserMessage
from app.tests.danish import DanishTestCase
from friends import services
from friends.models import Friendship, Recommendation
from lists.models import CustomList


def make_user(name, **fields):
    user = get_user_model().objects.create_user(username=name, password="x")
    for field, value in fields.items():
        setattr(user, field, value)
    user.save()
    return user


def befriend(one, other):
    return Friendship.objects.create(
        from_user=one,
        to_user=other,
        status=Friendship.Status.ACCEPTED,
    )


def movie(user, media_id="1", **fields):
    item, _ = Item.objects.get_or_create(
        media_id=media_id,
        source=Sources.MANUAL.value,
        media_type=MediaTypes.MOVIE.value,
        defaults={"title": f"Film {media_id}", "image": "http://example.com/p.jpg"},
    )
    return Movie.objects.create(item=item, user=user, **fields)


class FriendRequestTests(DanishTestCase):
    """Finding people, asking, and answering."""

    def setUp(self):
        """Two users; anna is signed in."""
        cache.clear()
        self.anna = make_user("anna", silo_profile_name="Anna")
        self.bo = make_user("bo", email="bo@example.com")
        self.client.force_login(self.anna)

    def test_search_finds_others_by_username(self):
        """Part of a username finds the user, never oneself."""
        page = self.client.get(reverse("friends"), {"q": "b"})
        self.assertNotContains(page, "Tilføj som ven")  # one letter is too few

        page = self.client.get(reverse("friends"), {"q": "bo"})
        self.assertContains(page, "Tilføj som ven")
        self.assertEqual(services.search(self.anna, "ann"), [])

    def test_request_tells_the_other_in_app_and_by_mail(self):
        """The other gets a message here and a mail, since they have an address."""
        with (
            mock.patch("friends.tasks.mail.send") as send,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.client.post(reverse("friend_request", args=[self.bo.id]))

        friendship = Friendship.objects.get()
        self.assertEqual(friendship.status, Friendship.Status.PENDING)
        self.assertIn(
            "Anna vil gerne være venner", UserMessage.objects.get(user=self.bo).message
        )
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], "bo@example.com")
        self.assertEqual(send.call_args.args[3], "mail/friend_request.html")

    def test_no_mail_without_an_address(self):
        """No address: the message here is all."""
        carl = make_user("carl")
        with (
            mock.patch("friends.tasks.mail.send") as send,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.client.post(reverse("friend_request", args=[carl.id]))
        send.assert_not_called()
        self.assertTrue(UserMessage.objects.filter(user=carl).exists())

    def test_mail_template_renders(self):
        """The mail names who asked and links to Venner."""
        friendship = Friendship.objects.create(from_user=self.anna, to_user=self.bo)
        with mock.patch("users.mail.requests.post") as post:
            post.return_value.ok = True
            post.return_value.json.return_value = {"id": "m1"}
            with self.settings(RESEND_API_KEY="key"):
                from friends import tasks

                tasks.mail_friend_request(friendship.id)
        html = post.call_args.kwargs["json"]["html"]
        self.assertIn("Anna vil gerne være venner med dig", html)
        self.assertIn("/venner", html)

    def test_asking_someone_who_already_asked_makes_friends(self):
        """Two requests the other way round are a yes."""
        Friendship.objects.create(from_user=self.bo, to_user=self.anna)
        self.client.post(reverse("friend_request", args=[self.bo.id]))
        self.assertTrue(services.are_friends(self.anna, self.bo))
        self.assertEqual(Friendship.objects.count(), 1)

    def test_accept_and_decline(self):
        """Only the one asked can answer; a no leaves no trace."""
        asked = Friendship.objects.create(from_user=self.bo, to_user=self.anna)
        self.client.post(
            reverse("friend_answer", args=[asked.id]), {"action": "accept"}
        )
        self.assertTrue(services.are_friends(self.anna, self.bo))
        self.assertIn("har sagt ja", UserMessage.objects.get(user=self.bo).message)

        carl = make_user("carl")
        other = Friendship.objects.create(from_user=carl, to_user=self.anna)
        self.client.post(
            reverse("friend_answer", args=[other.id]), {"action": "decline"}
        )
        self.assertFalse(Friendship.objects.filter(id=other.id).exists())

        # Someone else's request cannot be answered
        dora = make_user("dora")
        theirs = Friendship.objects.create(from_user=carl, to_user=dora)
        response = self.client.post(
            reverse("friend_answer", args=[theirs.id]), {"action": "accept"}
        )
        self.assertEqual(response.status_code, 404)

    def test_home_card_and_badge(self):
        """Waiting requests show on Home and as a count in the menu."""
        asked = Friendship.objects.create(from_user=self.bo, to_user=self.anna)
        self.assertContains(
            self.client.get(reverse("home_friend_requests")), "vil gerne være venner"
        )
        self.assertContains(self.client.get(reverse("friend_requests_badge")), ">1<")

        response = self.client.post(
            reverse("friend_answer", args=[asked.id]),
            {"action": "accept"},
            HTTP_HX_REQUEST="true",
        )
        self.assertContains(response, "er nu venner")
        self.assertEqual(self.client.get(reverse("friend_requests_badge")).content, b"")


class FriendPageTests(DanishTestCase):
    """What friends see of each other."""

    def setUp(self):
        """Anna and Bo are friends; Carl is not."""
        cache.clear()
        self.anna = make_user("anna")
        self.bo = make_user("bo", silo_profile_name="Bo")
        self.carl = make_user("carl")
        befriend(self.anna, self.bo)
        self.client.force_login(self.anna)

    def test_only_friends_have_a_page(self):
        """A stranger's page sends you back to Venner."""
        response = self.client.get(reverse("friend_page", args=["carl"]))
        self.assertRedirects(response, reverse("friends"))

    def test_page_shows_what_the_friend_shares(self):
        """Top rated, counts, titles on both Planlagt lists, taste."""
        movie(self.bo, "1", status=Status.COMPLETED.value, score=9)
        movie(self.bo, "2", status=Status.PLANNING.value)
        movie(self.anna, "2", status=Status.PLANNING.value)
        page = self.client.get(reverse("friend_page", args=["bo"]))
        self.assertContains(page, "Karakterer")
        self.assertContains(page, "Film 1")
        self.assertContains(page, "I vil begge se")
        self.assertContains(page, "Fjern som ven")
        self.assertEqual(page.context["counts"]["films"], 1)
        self.assertEqual(page.context["counts"]["rated"], 1)

        self.bo.share_with_friends = False
        self.bo.save()
        page = self.client.get(reverse("friend_page", args=["bo"]))
        self.assertContains(page, "deler ikke sin aktivitet")
        self.assertNotContains(page, "Film 1")

    def test_create_a_list_together(self):
        """The quick action makes a list both can edit."""
        response = self.client.post(
            reverse("friend_list", args=["bo"]), {"name": "Juleaften"}
        )
        custom_list = CustomList.objects.get(name="Juleaften")
        self.assertRedirects(
            response,
            reverse("list_detail", args=[custom_list.id]),
            fetch_redirect_response=False,
        )
        self.assertEqual(custom_list.owner, self.anna)
        self.assertTrue(custom_list.user_can_edit(self.bo))

        response = self.client.post(reverse("friend_list", args=["carl"]))
        self.assertEqual(response.status_code, 400)

    def test_taste_match(self):
        """Same scores on three titles: a full match."""
        for media_id in ("1", "2", "3"):
            movie(self.anna, media_id, status=Status.COMPLETED.value, score=8)
            movie(self.bo, media_id, status=Status.COMPLETED.value, score=8)
        self.assertEqual(
            services.taste_match(self.anna, self.bo), {"percent": 100, "common": 3}
        )

    def test_lists_are_marked_and_open_read_only(self):
        """Shared lists first and marked; the friend's own lists open read only."""
        together = CustomList.objects.create(name="Sammen", owner=self.anna)
        together.collaborators.add(self.bo)
        theirs = CustomList.objects.create(name="Bos egen", owner=self.bo)
        CustomList.objects.create(name="Carls", owner=self.carl)
        page = self.client.get(reverse("friend_page", args=["bo"]))
        lists = page.context["lists"]
        self.assertEqual(
            [entry["list"].name for entry in lists], ["Sammen", "Bos egen"]
        )
        self.assertTrue(lists[0]["shared"])
        self.assertFalse(lists[1]["shared"])
        self.assertContains(page, "I er begge på")

        view = reverse("friend_list_view", args=["bo", theirs.id])
        self.assertContains(page, view)
        self.assertContains(self.client.get(view), "du kan se den, men ikke ændre den")
        # A list the viewer is on opens as usual
        shared = self.client.get(reverse("friend_list_view", args=["bo", together.id]))
        self.assertRedirects(
            shared,
            reverse("list_detail", args=[together.id]),
            fetch_redirect_response=False,
        )

    def test_private_friend_shows_only_shared_lists(self):
        """Not sharing: their own lists are hidden and cannot be opened."""
        theirs = CustomList.objects.create(name="Bos egen", owner=self.bo)
        self.bo.share_with_friends = False
        self.bo.save()
        page = self.client.get(reverse("friend_page", args=["bo"]))
        self.assertNotContains(page, "Bos egen")
        response = self.client.get(reverse("friend_list_view", args=["bo", theirs.id]))
        self.assertRedirects(
            response, reverse("friends"), fetch_redirect_response=False
        )

    def test_strangers_lists_stay_closed(self):
        """Not friends: their lists cannot be opened."""
        carls = CustomList.objects.create(name="Carls", owner=self.carl)
        response = self.client.get(reverse("friend_list_view", args=["carl", carls.id]))
        self.assertRedirects(
            response, reverse("friends"), fetch_redirect_response=False
        )

    def test_page_queries_do_not_grow_with_titles(self):
        """Many titles, ratings and lists: the same handful of queries."""

        def count():
            with CaptureQueriesContext(connection) as queries:
                self.client.get(reverse("friend_page", args=["bo"]))
            return len(queries)

        movie(self.bo, "1", status=Status.COMPLETED.value, score=9)
        CustomList.objects.create(name="Første", owner=self.bo)
        few = count()
        for number in range(2, 30):
            movie(self.bo, str(number), status=Status.COMPLETED.value, score=7)
            movie(self.anna, str(number), status=Status.PLANNING.value)
        for number in range(5):
            CustomList.objects.create(name=f"L{number}", owner=self.bo)
        self.assertEqual(count(), few)

    def test_remove_friend(self):
        """Removing ends the friendship for both."""
        self.client.post(reverse("friend_remove", args=[self.bo.id]))
        self.assertFalse(services.are_friends(self.anna, self.bo))


class TitleAndRecommendationTests(DanishTestCase):
    """Friends on title pages, and recommending titles."""

    def setUp(self):
        """Anna and Bo are friends; Carl is not."""
        cache.clear()
        self.anna = make_user("anna", silo_profile_name="Anna")
        self.bo = make_user("bo", silo_profile_name="Bo")
        self.carl = make_user("carl")
        befriend(self.bo, self.anna)
        self.client.force_login(self.anna)
        self.title = {
            "media_type": "movie",
            "media_id": "1",
            "source": Sources.MANUAL.value,
        }

    def test_panel_is_empty_without_friends(self):
        """No friends, no box."""
        self.client.force_login(self.carl)
        response = self.client.get(reverse("friend_title_panel"), self.title)
        self.assertEqual(response.content, b"")

    def test_panel_names_friends_and_their_scores(self):
        """A friend's status and score, by name; strangers are left out."""
        movie(self.bo, "1", status=Status.COMPLETED.value, score=8)
        movie(self.carl, "1", status=Status.COMPLETED.value, score=2)
        response = self.client.get(reverse("friend_title_panel"), self.title)
        self.assertContains(response, "Bo")
        self.assertContains(response, "har set den")
        self.assertContains(response, "★ 8")
        self.assertNotContains(response, "carl")

    def test_recommend_only_to_friends(self):
        """Picked friends get it; anyone else in the form is ignored."""
        movie(self.anna, "1", status=Status.COMPLETED.value)
        response = self.client.post(
            reverse("friend_recommend"),
            {**self.title, "friends": [self.bo.id, self.carl.id], "note": "Se den!"},
        )
        self.assertContains(response, "Anbefalet til Bo")
        recommendation = Recommendation.objects.get()
        self.assertEqual(recommendation.to_user, self.bo)
        self.assertEqual(recommendation.note, "Se den!")

        self.client.force_login(self.bo)
        home = self.client.get(reverse("home_recommendations"))
        self.assertContains(home, "Anbefalet af Anna")
        self.assertContains(home, "Film 1")

        self.client.post(
            reverse("friend_recommendation_dismiss", args=[recommendation.id])
        )
        self.assertNotContains(
            self.client.get(reverse("home_recommendations")), "Film 1"
        )

    def test_recommend_needs_a_friend(self):
        """Nobody picked: an answer saying so, nothing saved."""
        response = self.client.post(
            reverse("friend_recommend"), {**self.title, "friends": [self.carl.id]}
        )
        self.assertContains(response, "Vælg mindst én ven")
        self.assertFalse(Recommendation.objects.exists())

    def test_sidebar_has_venner(self):
        """The menu links to Venner."""
        self.assertContains(self.client.get(reverse("friends")), 'href="/venner"')


class FriendsWatchedTests(DanishTestCase):
    """What friends watched: the Home row and the weekly mail."""

    def setUp(self):
        from django.utils import timezone

        self.now = timezone.now()
        self.anna = make_user("anna", email="anna@example.com")
        self.bo = make_user("bo")
        self.cy = make_user("cy", share_with_friends=False)
        self.dan = make_user("dan")
        befriend(self.anna, self.bo)
        befriend(self.cy, self.anna)
        for user in (self.bo, self.cy, self.dan):
            movie(
                user,
                "1",
                status=Status.COMPLETED.value,
                end_date=self.now - timezone.timedelta(days=1),
            )
        movie(
            self.bo,
            "2",
            status=Status.COMPLETED.value,
            end_date=self.now - timezone.timedelta(days=30),
        )

    def test_only_sharing_friends_and_recent_titles(self):
        from django.utils import timezone

        rows = services.friends_watched(
            self.anna, self.now - timezone.timedelta(days=14)
        )
        self.assertEqual([row["item"].title for row in rows], ["Film 1"])
        self.assertEqual(rows[0]["names"], ["bo"])
        self.assertEqual(rows[0]["who"], "bo")

    def test_names_line(self):
        self.assertEqual(services.names_line(["Bo", "Cy"]), "Bo og Cy")
        self.assertEqual(services.names_line(["Bo", "Cy", "Dan"]), "Bo og 2 andre")

    def test_home_row(self):
        self.client.force_login(self.anna)
        response = self.client.get(reverse("home_friends_watched"))
        self.assertContains(response, "Dine venner ser")
        self.assertContains(response, "Film 1")
        self.client.force_login(self.dan)
        self.assertNotContains(
            self.client.get(reverse("home_friends_watched")), "Dine venner ser"
        )

    @override_settings(RESEND_API_KEY="re_test", SITE_URL="https://t.example")
    def test_weekly_mail_has_friends(self):
        from django.utils import timezone

        from users import mail_jobs
        from users.tests.test_mail import FakeResponse

        Recommendation.objects.create(
            from_user=self.bo,
            to_user=self.anna,
            item=Item.objects.get(media_id="2"),
            note="Den er god",
        )
        start = self.now - timezone.timedelta(days=3)
        with (
            mock.patch("integrations.silo_new_for_you.new_for_you", return_value=[]),
            mock.patch("users.mail.requests.post", return_value=FakeResponse()) as post,
        ):
            mail_jobs.send_digest(
                self.anna, start, self.now + timezone.timedelta(hours=1)
            )
        html = post.call_args.kwargs["json"]["html"]
        self.assertIn("Dine venner", html)
        self.assertIn("Set af bo", html)
        self.assertIn("bo anbefaler den til dig", html)
        self.assertIn("Den er god", html)
