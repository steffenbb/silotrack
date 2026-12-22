from django.test import SimpleTestCase

from integrations.silo_collections import _kind_words


class KindWordsTests(SimpleTestCase):
    def test_a_taste_name_names_the_page_kind(self):
        self.assertEqual(
            _kind_words("Hævnende krigeres film", films=False),
            "Hævnende krigeres serier",
        )
        self.assertEqual(_kind_words("Mørke serier", films=True), "Mørke film")
        self.assertEqual(
            _kind_words("Feel-good films", films=False), "Feel-good series"
        )

    def test_words_that_only_contain_film_are_kept(self):
        self.assertEqual(
            _kind_words("Filmatiske eventyr", films=False), "Filmatiske eventyr"
        )
        self.assertEqual(
            _kind_words("Superhelte og rumeventyr", films=True),
            "Superhelte og rumeventyr",
        )
