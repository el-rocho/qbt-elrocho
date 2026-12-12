import unittest
from pathlib import Path

from qbt.classification import classify


class ClassificationTests(unittest.TestCase):
    def test_prefixed_season_episode(self):
        result = classify(Path("[Torrentland][18695]Tierra.de.Mafiosos.S02E05.1080p.WEB-DL.torrent"))
        self.assertEqual((result.kind, result.title, result.season, result.quality), ("Serie", "Tierra de Mafiosos", 2, "1080p"))

    def test_season_word(self):
        result = classify("Example.Show.Season.02.720p.torrent")
        self.assertEqual((result.title, result.season), ("Example Show", 2))

    def test_unknown_is_not_guessed_as_movie(self):
        result = classify("unrecognizable-name.torrent")
        self.assertEqual(result.kind, "Sin determinar")
        self.assertIsNone(result.season)

    def test_books_folder(self):
        result = classify("/downloads/Libros/Autor - Título.torrent")
        self.assertEqual(result.kind, "Libro")

    def test_release_group_suffix_is_not_a_year(self):
        result = classify("Some.Movie.1080p.WEB-DL.x264-TEAM2019.torrent")
        self.assertEqual((result.kind, result.title), ("Sin determinar", "Some Movie"))

    def test_movie_with_an_explicit_year_is_detected(self):
        result = classify("Oppenheimer.(2023).1080p.BluRay.x264.torrent")
        self.assertEqual(
            (result.kind, result.title, result.season, result.quality, result.confidence),
            ("Película", "Oppenheimer (2023)", None, "1080p", "alta"),
        )

    def test_movie_with_quality_attached_to_source(self):
        result = classify("[Torrentland][18695]Tiempo.de.Victoria.(2026).BDRip1080p.ESP-ENG.DD+.5.1.SUBS.x264-GODPremiere.torrent")
        self.assertEqual((result.kind, result.title, result.quality, result.confidence),
                         ("Película", "Tiempo de Victoria (2026)", "1080p", "alta"))

    def test_other_qualities_attached_to_source(self):
        for name, quality in (
            ("Some.Movie.(2021).WEB-DL720p.mkv", "720p"),
            ("Some.Movie.(2021).HDTV2160p.mkv", "2160p"),
        ):
            with self.subTest(name=name):
                result = classify(name)
                self.assertEqual((result.kind, result.title, result.quality, result.confidence),
                                 ("Película", "Some Movie (2021)", quality, "alta"))

    def test_resolution_inside_larger_number_is_not_quality(self):
        result = classify("Some.Movie.(2021).12160p.mkv")
        self.assertEqual((result.kind, result.quality), ("Sin determinar", None))

    def test_bare_trailing_year_is_not_assumed_to_be_the_release_year(self):
        # Sin paréntesis, el último año puede formar parte del título. No se
        # reescribe el título ni se declara un año de estreno no justificado.
        for name, title in (
            ("Blade.Runner.2049.1080p.BluRay.torrent", "Blade Runner 2049"),
            ("Wonder.Woman.1984.1080p.WEB-DL.torrent", "Wonder Woman 1984"),
            ("Oppenheimer.2023.1080p.BluRay.torrent", "Oppenheimer 2023"),
        ):
            with self.subTest(name=name):
                result = classify(name)
                self.assertEqual((result.kind, result.title, result.quality),
                                 ("Película", title, "1080p"))

    def test_movie_title_keeps_a_year_that_belongs_to_the_title(self):
        result = classify("Blade.Runner.2049.2017.2160p.WEB-DL.torrent")
        self.assertEqual((result.kind, result.title, result.quality),
                         ("Película", "Blade Runner 2049 (2017)", "2160p"))

    def test_parenthesized_movie_year_is_normalized_once(self):
        result = classify("Dune.(2021).1080p.WEB-DL.torrent")
        self.assertEqual((result.kind, result.title), ("Película", "Dune (2021)"))

    def test_parentheses_in_the_movie_title_are_preserved(self):
        result = classify("Movie.(Director's.Cut).(2023).1080p.torrent")
        self.assertEqual((result.kind, result.title),
                         ("Película", "Movie (Director's Cut) (2023)"))

    def test_bare_year_after_a_parenthesized_title_is_kept(self):
        result = classify("Movie.(Director's.Cut).2023.1080p.torrent")
        self.assertEqual((result.kind, result.title),
                         ("Película", "Movie (Director's Cut) 2023"))

    def test_bracketed_movie_year_is_also_explicit(self):
        result = classify("Dune.[2021].1080p.WEB-DL.torrent")
        self.assertEqual((result.kind, result.title), ("Película", "Dune (2021)"))

    def test_movie_title_that_starts_with_a_year_keeps_it_once(self):
        result = classify("2001.A.Space.Odyssey.1080p.torrent")
        self.assertEqual((result.kind, result.title),
                         ("Película", "2001 A Space Odyssey"))

    def test_year_only_movie_title_is_not_duplicated(self):
        result = classify("1917.1080p.torrent")
        self.assertEqual((result.kind, result.title), ("Película", "1917"))

    def test_year_without_quality_is_not_guessed_as_movie(self):
        result = classify("Documental.2023.torrent")
        self.assertEqual(result.kind, "Sin determinar")

    def test_series_wins_over_movie_year_and_quality(self):
        result = classify("Dark.2017.S01.1080p.WEB-DL.torrent")
        self.assertEqual((result.kind, result.title, result.season),
                         ("Serie", "Dark 2017", 1))

    def test_books_folder_still_wins_over_movie_shape(self):
        result = classify("/downloads/Libros/Autor.2020.1080p.torrent")
        self.assertEqual(result.kind, "Libro")


if __name__ == "__main__":
    unittest.main()
