"""Danish texts from the language model: recaps and Hvorfor sentences."""

from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from app import ai_text
from app.tests.danish import DanishTestCase
from integrations import workers_ai

EPISODES = [
    (1, "Pilot", "Walt learns he has cancer and starts cooking meth with Jesse."),
    (2, "Cat's in the Bag", "Walt and Jesse get rid of two bodies."),
    (3, "And the Bag's in the River", "Walt decides what to do with Krazy-8."),
]


class RecapTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(username="r", password="x")
        self.client.force_login(self.user)

    def test_only_episodes_up_to_the_one_reached_are_told_and_the_recap_is_kept(self):
        ask = mock.Mock(return_value=("Walt fik kræft og begyndte at lave meth.", {}))
        with (
            mock.patch.object(ai_text, "episodes", return_value=EPISODES),
            mock.patch.object(workers_ai, "can_ask", return_value=True),
            mock.patch.object(workers_ai, "ask", ask),
        ):
            first = self.client.get(
                reverse("season_recap"), {"tmdb_id": 1396, "season": 1, "upto": 2}
            )
            again = self.client.get(
                reverse("season_recap"), {"tmdb_id": 1396, "season": 1, "upto": 2}
            )
        self.assertContains(first, "Walt fik kræft")
        self.assertContains(again, "Walt fik kræft")
        self.assertEqual(ask.call_count, 1)
        prompt = ask.call_args[0][2]
        self.assertIn("Cat's in the Bag", prompt)
        self.assertNotIn("Krazy-8", prompt)

    def test_without_cloudflare_it_says_so_and_asks_again_later(self):
        with (
            mock.patch.object(ai_text, "episodes", return_value=EPISODES),
            mock.patch.object(workers_ai, "can_ask", return_value=False),
        ):
            response = self.client.get(
                reverse("season_recap"), {"tmdb_id": 1396, "season": 1, "upto": 2}
            )
        self.assertContains(response, 'id="season-recap"')
        self.assertNotContains(response, "Walt")

    def test_a_thinking_part_is_left_out(self):
        self.assertEqual(ai_text._clean("<think>hmm</think>\n Hej "), "Hej")


class WhySentenceTests(TestCase):
    def test_the_sentence_is_built_from_the_facts_only(self):
        cache.clear()
        user = get_user_model().objects.create_user(username="w", password="x")
        title = SimpleNamespace(
            content_id="movie:1",
            title="Paddington",
            year=2014,
            overview="A bear in London.",
        )
        why = {
            "like": SimpleNamespace(title="Paddington 2"),
            "points": ["varm humor"],
            "also": None,
            "friends": None,
        }
        ask = mock.Mock(
            return_value=("Den har samme varme humor som Paddington 2.", {})
        )
        with (
            mock.patch.object(workers_ai, "can_ask", return_value=True),
            mock.patch.object(workers_ai, "ask", ask),
        ):
            self.assertEqual(
                ai_text.why_sentence(user, title, why),
                "Den har samme varme humor som Paddington 2.",
            )
            ai_text.why_sentence(user, title, why)
        self.assertEqual(ask.call_count, 1)
        self.assertIn("Paddington 2", ask.call_args[0][2])
        self.assertIsNone(
            ai_text.why_sentence(
                user, title, {"like": None, "points": [], "also": None, "friends": None}
            )
        )


class RowDescriptionTests(DanishTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def test_a_heading_is_described_once_for_everyone(self):
        ask = mock.Mock(
            return_value=(
                "Roste film og serier med masser af latter.\nEkstra linje",
                {},
            )
        )
        with (
            mock.patch.object(workers_ai, "can_ask", return_value=True),
            mock.patch.object(workers_ai, "ask", ask),
        ):
            self.assertIsNone(
                ai_text.row_description("Højt bedømt: humor", write=False)
            )  # pages never wait
            first = ai_text.row_description("Højt bedømt: humor")
            again = ai_text.row_description("Højt  bedømt: humor", write=False)
        self.assertEqual(first, "Roste film og serier med masser af latter.")
        self.assertEqual(again, first)
        self.assertEqual(ask.call_count, 1)
        self.assertIn("«Højt bedømt: humor»", ask.call_args[0][2])

    def test_silo_rows_get_the_written_line_and_til_dig_keeps_its_own(self):
        from integrations import silo_collections

        with mock.patch.object(
            ai_text, "row_description", return_value="Skarpe krimier fra Korea."
        ):
            self.assertEqual(
                silo_collections._row_text("theme", "Kun serier: koreanske krimier"),
                "Skarpe krimier fra Korea.",
            )
            rotating = next(iter(silo_collections.ROTATING))
            self.assertIn("SiloTrack", silo_collections._row_text(rotating, "Til dig"))
        with mock.patch.object(ai_text, "row_description", return_value=None):
            self.assertIn(
                "Opdag", silo_collections._row_text("theme", "Fordi du kan lide humor")
            )


def _title(n, name, genres=("Crime", "Drama")):
    return SimpleNamespace(
        content_id=f"m{n}",
        title=name,
        title_en=name,
        year=2010 + n,
        genres=genres,
        keywords=("detective", "scandinavia"),
        overview_en="A detective in the north.",
    )


class TasteNameTests(TestCase):
    def setUp(self):
        from django.utils import translation

        cache.clear()
        translation.activate("da")
        self.addCleanup(translation.deactivate)
        self.titles = [
            _title(n, name)
            for n, name in enumerate(
                ("Broen", "Forbrydelsen", "Wallander", "Bordertown")
            )
        ]

    def test_named_once_in_the_background_and_shown_after(self):
        ask = mock.Mock(return_value=("«Mørke nordiske krimier.»", {}))
        with (
            mock.patch.object(workers_ai, "background_left", return_value=5000),
            mock.patch.object(workers_ai, "can_ask", return_value=True),
            mock.patch.object(workers_ai, "ask", ask),
        ):
            self.assertIsNone(
                ai_text.taste_name(self.titles)
            )  # a page never waits for the model
            with ai_text.background():
                first = ai_text.taste_name(self.titles)
            again = ai_text.taste_name(
                list(reversed(self.titles))
            )  # the same group in another order
        self.assertEqual(first, "Mørke nordiske krimier")
        self.assertEqual(again, first)
        self.assertEqual(ask.call_count, 1)
        prompt = ask.call_args[0][2]
        self.assertIn("Forbrydelsen", prompt)
        self.assertIn("2-6 ord", prompt)

    def test_the_row_it_heads_is_in_the_prompt_but_not_in_the_cache_key(self):
        ask = mock.Mock(return_value=("Skandinaviske politikrimier", {}))
        row = [
            _title(n, name) for n, name in ((10, "Den som dræber"), (11, "Rejseholdet"))
        ]
        with (
            mock.patch.object(workers_ai, "background_left", return_value=5000),
            mock.patch.object(workers_ai, "can_ask", return_value=True),
            mock.patch.object(workers_ai, "ask", ask),
            ai_text.background(),
        ):
            first = ai_text.taste_name(self.titles, row=row)
            again = ai_text.taste_name(
                self.titles, row=row[:1]
            )  # tomorrow's row: the same name
            rejected = ai_text._valid_name(
                "Rejseholdet og venner", [*self.titles, *row]
            )
        self.assertEqual(first, "Skandinaviske politikrimier")
        self.assertEqual(again, first)
        self.assertEqual(ask.call_count, 1)
        prompt = ask.call_args[0][2]
        self.assertIn("Under overskriften foreslår vi", prompt)
        self.assertIn("Rejseholdet", prompt)
        self.assertIn("Broen", prompt)
        self.assertIsNone(rejected)

    def test_a_bad_answer_is_no_name(self):
        valid = ai_text._valid_name
        self.assertIsNone(
            valid("Broen og andre krimier", self.titles)
        )  # a title of the group
        self.assertIsNone(valid("Krimi", self.titles))  # one word
        self.assertIsNone(
            valid(
                "Her er en overskrift der er alt for lang til en række i appen",
                self.titles,
            )
        )
        self.assertEqual(
            valid("Overskrift: skæve familiekomedier\nfordi ...", self.titles),
            "Skæve familiekomedier",
        )
        self.assertEqual(
            valid("Eventyrlige animationer med dyrevenner", self.titles),
            "Animationer med dyrevenner",
        )
        self.assertIsNone(
            valid("Episke eventyr", self.titles)
        )  # nothing left but one word
        self.assertIsNone(valid("", self.titles))
        self.assertIsNone(valid(None, self.titles))

    def test_no_name_when_the_background_share_is_spent_or_too_few_titles(self):
        ask = mock.Mock(return_value=("Mørke nordiske krimier", {}))
        with (
            mock.patch.object(workers_ai, "background_left", return_value=10),
            mock.patch.object(workers_ai, "ask", ask),
            ai_text.background(),
        ):
            self.assertIsNone(ai_text.taste_name(self.titles))
            self.assertIsNone(ai_text.taste_name(self.titles[:2]))
        ask.assert_not_called()
