import unittest
from types import SimpleNamespace

from qbt.config import DirectoryConfig
from qbt.destinations import candidate_destinations, normalize_title, propose_destination


def rec(title, destination="", kind="Serie", season=None, server=""):
    return SimpleNamespace(title=title, destination=destination, kind=kind, season=season,
                           server=server)


def dirs(*pairs):
    return [DirectoryConfig(path, kind) for path, kind in pairs]


def server_dirs(server, *pairs):
    return [DirectoryConfig(path, kind, server) for path, kind in pairs]


class NormalizeTitleTests(unittest.TestCase):
    def test_lowercases_and_strips_tags_dots_and_underscores(self):
        self.assertEqual(normalize_title("[TAG] Mi.Serie_S01"), "mi serie s01")

    def test_collapses_whitespace_and_folds_case(self):
        self.assertEqual(normalize_title("  Tierra   de\nMafiosos "), "tierra de mafiosos")


class ProposeDestinationTests(unittest.TestCase):
    def test_reuses_prior_destination_with_same_title(self):
        prior = [rec("Tierra de Mafiosos", "/mnt/series/mafiosos")]
        result = propose_destination(
            "Serie", "Tierra.de.Mafiosos", dirs(("/mnt/series", "Serie")), prior
        )
        self.assertEqual(result, "/mnt/series/mafiosos")

    def test_series_prefers_destination_of_same_season(self):
        prior = [
            rec("Tierra de Mafiosos", "/mnt/series/a/mafiosos", season=1),
            rec("Tierra de Mafiosos", "/mnt/series/b/mafiosos", season=2),
        ]
        result = propose_destination(
            "Serie", "Tierra de Mafiosos",
            dirs(("/mnt/series/a", "Serie"), ("/mnt/series/b", "Serie")),
            prior, season=2,
        )
        self.assertEqual(result, "/mnt/series/b/mafiosos")

    def test_series_without_season_match_falls_back_to_title(self):
        prior = [rec("Tierra de Mafiosos", "/mnt/series/a/mafiosos", season=1)]
        result = propose_destination(
            "Serie", "Tierra de Mafiosos", dirs(("/mnt/series/a", "Serie")), prior, season=3
        )
        self.assertEqual(result, "/mnt/series/a/mafiosos")

    def test_series_without_season_reuses_prior_destination_by_title(self):
        prior = [rec("Tierra de Mafiosos", "/mnt/series/mafiosos", season=1)]
        result = propose_destination(
            "Serie", "Tierra de Mafiosos", dirs(("/mnt/series", "Serie")), prior, season=None
        )
        self.assertEqual(result, "/mnt/series/mafiosos")

    def test_reuses_existing_folder_for_series(self):
        cache = {"/mnt/series": [{"name": "Tierra de Mafiosos", "type": "dir"}]}
        result = propose_destination(
            "Serie", "Tierra de Mafiosos", dirs(("/mnt/series", "Serie")), (), cache
        )
        self.assertEqual(result, "/mnt/series")

    def test_single_concrete_directory_is_proposed(self):
        result = propose_destination("Serie", "Nueva Serie", dirs(("/mnt/series", "Serie")))
        self.assertEqual(result, "/mnt/series")

    def test_multiple_concrete_directories_require_choice(self):
        result = propose_destination(
            "Serie", "Nueva Serie",
            dirs(("/mnt/series/a", "Serie"), ("/mnt/series/b", "Serie")),
        )
        self.assertEqual(result, "")

    def test_prior_destination_counts_as_second_root(self):
        prior = [rec("Otra Serie", "/mnt/series/otra")]
        result = propose_destination("Serie", "Nueva Serie", dirs(("/mnt/series", "Serie")), prior)
        self.assertEqual(result, "")

    def test_fallback_directory_when_no_concrete(self):
        result = propose_destination("Película", "La Película", dirs(("/mnt/general", "Sin determinar")))
        self.assertEqual(result, "/mnt/general")

    def test_no_candidates_returns_empty(self):
        self.assertEqual(propose_destination("Serie", "X", dirs(("/mnt/libros", "Libro"))), "")

    def test_otros_kind_maps_to_otros_directory(self):
        result = propose_destination("Otros", "Documental", dirs(("/mnt/otros", "Otros")))
        self.assertEqual(result, "/mnt/otros")

    def test_sin_determinar_kind_maps_to_catch_all_directory(self):
        result = propose_destination(
            "Sin determinar", "Archivo suelto", dirs(("/mnt/general", "Sin determinar"))
        )
        self.assertEqual(result, "/mnt/general")


    def test_posix_double_slash_root_is_not_rewritten_as_unc(self):
        self.assertEqual(propose_destination("Película", "Título", dirs(("//nas/share", "Película")),
                                             subfolder=True), "//nas/share/Título")

    def test_posix_folder_with_colon_is_reused(self):
        cache = {"/pelis": [{"name": "Misión: Imposible", "type": "dir"}]}
        self.assertEqual(propose_destination("Película", "Misión: Imposible",
                          dirs(("/pelis", "Película")), dir_cache=cache, subfolder=True),
                         "/pelis/Misión: Imposible")

    def test_unicode_equivalent_folder_is_reused(self):
        cache = {"/pelis": [{"name": "Película", "type": "dir"}]}
        self.assertEqual(propose_destination("Película", "Peli\u0301cula",
                          dirs(("/pelis", "Película")), dir_cache=cache, subfolder=True),
                         "/pelis/Película")

    def test_control_characters_at_component_edges_are_not_stripped(self):
        result = propose_destination("Serie", "Serie\n", dirs(("/series", "Serie")), subfolder=True)
        self.assertEqual(result, "")

    def test_two_matching_folders_in_same_root_are_ambiguous(self):
        cache = {"/series": [{"name": "Mi.Serie", "type": "dir"},
                             {"name": "Mi_Serie", "type": "dir"}]}
        result = propose_destination("Serie", "Mi Serie", dirs(("/series", "Serie")),
                                     dir_cache=cache, subfolder=True)
        self.assertEqual(result, "")

class CandidateDestinationsTests(unittest.TestCase):
    def test_deduplicates_concrete_fallback_and_prior(self):
        prior = [rec("A", "/mnt/general", kind="Película")]
        result = candidate_destinations(
            "Película",
            dirs(("/mnt/peliculas", "Película"), ("/mnt/general", "Sin determinar")),
            prior,
        )
        self.assertEqual(result, ["/mnt/peliculas", "/mnt/general"])

    def test_only_directories_and_prior_of_the_requested_server_are_offered(self):
        prior = [
            rec("A", "/mnt/a", kind="Serie", server="http://servidor-a"),
            rec("B", "/mnt/b", kind="Serie", server="http://servidor-b"),
        ]
        directories = server_dirs(
            "http://servidor-a", ("/mnt/a", "Serie")
        ) + server_dirs(
            "http://servidor-b", ("/mnt/b", "Serie")
        )
        result = candidate_destinations("Serie", directories, prior, server="http://servidor-a")
        self.assertEqual(result, ["/mnt/a"])

    def test_empty_server_matches_only_empty_server(self):
        prior = [rec("A", "/mnt/a", kind="Serie", server="http://servidor-a")]
        result = candidate_destinations(
            "Serie", server_dirs("http://servidor-a", ("/mnt/a", "Serie")), prior, server=""
        )
        self.assertEqual(result, [])


class ServerIsolationTests(unittest.TestCase):
    def test_proposal_does_not_reuse_another_servers_destination(self):
        prior = [rec("Tierra de Mafiosos", "/mnt/otro-servidor/mafiosos", server="http://servidor-b")]
        result = propose_destination(
            "Serie", "Tierra de Mafiosos",
            server_dirs("http://servidor-a", ("/mnt/series", "Serie")),
            prior, server="http://servidor-a",
        )
        self.assertEqual(result, "/mnt/series")

    def test_prior_records_are_limited_to_the_requested_server(self):
        prior = [
            rec("Otra Serie", "/mnt/series/otra", server="http://servidor-a"),
            rec("Otra Serie", "/mnt/series/otra-b", server="http://servidor-b"),
        ]
        result = propose_destination(
            "Serie", "Nueva Serie",
            server_dirs("http://servidor-a", ("/mnt/series", "Serie")),
            prior, server="http://servidor-a",
        )
        # Solo cuenta el destino previo del servidor A: dos raíces → elige el usuario.
        self.assertEqual(result, "")


class SubfolderDestinationTests(unittest.TestCase):
    """``subfolder=True`` combina la raíz con el título; ``False`` solo da la raíz."""

    def test_catalog_destination_has_priority_over_subfolder(self):
        prior = [rec("Tierra de Mafiosos", "/mnt/series/mafiosos", season=2)]
        result = propose_destination(
            "Serie", "Tierra.de.Mafiosos",
            dirs(("/mnt/series", "Serie")), prior, season=2, subfolder=True,
        )
        self.assertEqual(result, "/mnt/series/mafiosos")

    def test_catalog_destination_requires_the_same_kind(self):
        prior = [rec("La Película", "/mnt/libros/La Película", kind="Libro")]
        result = propose_destination(
            "Película", "La Película", dirs(("/mnt/peliculas", "Película")), prior
        )
        self.assertEqual(result, "/mnt/peliculas")

    def test_existing_folder_returns_root_without_subfolder(self):
        cache = {"/mnt/peliculas": [{"name": "La Película", "type": "dir"}]}
        result = propose_destination(
            "Película", "LA PELÍCULA", dirs(("/mnt/peliculas", "Película")), (), cache
        )
        self.assertEqual(result, "/mnt/peliculas")

    def test_existing_folder_with_subfolder_uses_the_real_name(self):
        cache = {"/mnt/peliculas": [{"name": "La Película", "type": "dir"}]}
        result = propose_destination(
            "Película", "LA PELÍCULA", dirs(("/mnt/peliculas", "Película")), (), cache,
            subfolder=True,
        )
        self.assertEqual(result, "/mnt/peliculas/La Película")

    def test_windows_existing_folder_with_subfolder_keeps_accents_and_separator(self):
        root = r"D:\Descargas\Películas"
        cache = {root: [{"name": "Ángel de la Muerte", "type": "dir"}]}
        result = propose_destination(
            "Película", "ángel de la muerte", dirs((root, "Película")), (), cache,
            subfolder=True,
        )
        self.assertEqual(result, r"D:\Descargas\Películas\Ángel de la Muerte")

    def test_multiple_matching_folders_are_ambiguous(self):
        cache = {
            "/mnt/a": [{"name": "La Película", "type": "dir"}],
            "/mnt/b": [{"name": "La Película", "type": "dir"}],
        }
        directories = dirs(("/mnt/a", "Película"), ("/mnt/b", "Película"))
        self.assertEqual(
            propose_destination("Película", "La Película", directories, (), cache), ""
        )
        self.assertEqual(
            propose_destination(
                "Película", "La Película", directories, (), cache, subfolder=True
            ),
            "",
        )

    def test_folder_matching_is_limited_to_kind_roots(self):
        cache = {"/mnt/libros": [{"name": "La Película", "type": "dir"}]}
        directories = dirs(("/mnt/peliculas", "Película"), ("/mnt/libros", "Libro"))
        result = propose_destination(
            "Película", "La Película", directories, (), cache, subfolder=True
        )
        self.assertEqual(result, "/mnt/peliculas/La Película")

    def test_single_root_with_subfolder_joins_title_posix(self):
        result = propose_destination(
            "Serie", "Nueva Serie", dirs(("/mnt/series", "Serie")), subfolder=True
        )
        self.assertEqual(result, "/mnt/series/Nueva Serie")

    def test_single_root_with_subfolder_joins_title_windows(self):
        result = propose_destination(
            "Serie", "Nueva Serie", dirs((r"D:\Series", "Serie")), subfolder=True
        )
        self.assertEqual(result, r"D:\Series\Nueva Serie")

    def test_multiple_roots_with_subfolder_require_choice(self):
        result = propose_destination(
            "Serie", "Nueva Serie",
            dirs(("/mnt/series/a", "Serie"), ("/mnt/series/b", "Serie")),
            subfolder=True,
        )
        self.assertEqual(result, "")

    def test_unsafe_title_returns_empty_with_subfolder(self):
        for title in ("../fuera", "carpeta/sub", r"C:\fuera", "", "CON", "nombre.",
                      "salto\nlinea"):
            with self.subTest(title=title):
                self.assertEqual(
                    propose_destination(
                        "Serie", title, dirs(("/mnt/series", "Serie")), subfolder=True
                    ),
                    "",
                )

    def test_unsafe_title_still_returns_root_without_subfolder(self):
        self.assertEqual(
            propose_destination("Serie", "../fuera", dirs(("/mnt/series", "Serie"))),
            "/mnt/series",
        )

    def test_other_title_destination_is_not_a_root_with_subfolder(self):
        prior = [rec("Otra Serie", "/mnt/series/otra")]
        result = propose_destination(
            "Serie", "Nueva Serie", dirs(("/mnt/series", "Serie")), prior,
            subfolder=True,
        )
        self.assertEqual(result, "/mnt/series/Nueva Serie")

    def test_fallback_root_with_subfolder_joins_title(self):
        result = propose_destination(
            "Película", "La Película", dirs(("/mnt/general", "Sin determinar")),
            subfolder=True,
        )
        self.assertEqual(result, "/mnt/general/La Película")

    def test_subfolder_respects_server_isolation(self):
        prior = [rec("Tierra de Mafiosos", "/mnt/otro/mafiosos",
                     server="http://servidor-b")]
        result = propose_destination(
            "Serie", "Tierra de Mafiosos",
            server_dirs("http://servidor-a", ("/mnt/series", "Serie")),
            prior, season=None, server="http://servidor-a", subfolder=True,
        )
        self.assertEqual(result, "/mnt/series/Tierra de Mafiosos")

    def test_malicious_listed_name_is_never_escaped(self):
        cache = {"/mnt/peliculas": [{"name": "../fuera", "type": "dir"}]}
        result = propose_destination(
            "Película", "../fuera", dirs(("/mnt/peliculas", "Película")), (), cache,
            subfolder=True,
        )
        self.assertEqual(result, "")


if __name__ == "__main__":
    unittest.main()
