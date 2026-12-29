import unittest
from unittest.mock import MagicMock

from cleanarr.cleanup import MediaCleanup


class MovieMatcherTests(unittest.TestCase):
    """cleanarr#161: a loose title match must not select an unrelated Radarr file."""

    MOVIE = {"id": 1, "title": "王者天下", "year": 2019, "movieFile": {"id": 101}}

    def _match(self, movies, title, year=2019):
        mc = MediaCleanup.__new__(MediaCleanup)
        mc.get_radarr_movies = MagicMock(return_value=movies)
        return mc.match_movie_to_radarr({"title": title, "year": year})

    def test_unrelated_titles_do_not_match(self):
        for title, year in (("天氣之子", 2019), ("???", 2019), ("天氣之子", None)):
            with self.subTest(title=title, year=year):
                self.assertIsNone(self._match([self.MOVIE], title, year))

    def test_empty_normalized_titles_do_not_match_each_other(self):
        movie = dict(self.MOVIE, title="!!!")
        for year in (2019, None):
            with self.subTest(year=year):
                self.assertIsNone(self._match([movie], "???", year))

    def test_vowel_signs_distinguish_titles(self):
        self.assertIsNone(self._match([dict(self.MOVIE, title="कल")], "कला"))

    def test_composed_and_decomposed_accents_match(self):
        movie = dict(self.MOVIE, title="Café")
        self.assertEqual(self._match([movie], "Cafe\u0301!")["file_id"], 101)

    def test_exact_title_takes_priority(self):
        variant = dict(self.MOVIE, id=2, title="王者・天下", movieFile={"id": 102})
        match = self._match([variant, self.MOVIE], "王者天下")
        self.assertEqual(match, {"movie": self.MOVIE, "file_id": 101})

    def test_normalized_unicode_title_respects_year_and_uniqueness(self):
        title = "王者・天下 (2019)"
        older = dict(self.MOVIE, id=2, year=2000, movieFile={"id": 102})
        expected = {"movie": self.MOVIE, "file_id": 101}
        self.assertEqual(self._match([self.MOVIE], title, None), expected)
        self.assertEqual(self._match([older, self.MOVIE], title), expected)
        self.assertIsNone(self._match([older, self.MOVIE], title, None))
        self.assertIsNone(self._match([older], title))


if __name__ == "__main__":
    unittest.main()
