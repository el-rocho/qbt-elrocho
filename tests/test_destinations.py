import unittest
from types import SimpleNamespace

from qbt.config import DirectoryConfig
from qbt.destinations import (
    DestinationProposal,
    candidate_destinations,
    normalize_title,
    propose_destination,
    propose_destination_with_confidence,
)


def rec(title, destination="", kind="Serie", season=None, server="", confidence="alta"):
    return SimpleNamespace(title=title, destination=destination, kind=kind, season=season,
                           server=server, confidence=confidence)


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
    def test_existing_series_folder_with_hyphenated_name_is_preferred(self):
        configured = [DirectoryConfig("/mnt/descargas/series", "Serie", "", True),
                      DirectoryConfig("/mnt/archivo/series", "Serie", "", True)]
        cache = {"/mnt/archivo/series": [{"name": "Tierra-de-mafiosos", "type": "dir"}]}
        result = propose_destination_with_confidence(
            "Serie", "Tierra de Mafiosos", configured, dir_cache=cache, season=2,
        )
        self.assertEqual(result.destination, "/mnt/archivo/series/Tierra-de-mafiosos")

    def test_conflicting_prior_destinations_do_not_claim_high_confidence(self):
        prior = [rec("Demo", "/series/a", season=1), rec("Demo", "/series/b", season=1)]
        proposal = propose_destination_with_confidence("Serie", "Demo", (), prior, season=1)
        self.assertEqual(proposal.destination, "/series/a")
        self.assertEqual(proposal.confidence, "baja")

    def test_inherited_ambiguous_destination_remains_low_confidence(self):
        previous = rec("Demo", "/series/a", season=1)
        previous.confidence = "baja"
        proposal = propose_destination_with_confidence("Serie", "Demo", (), [previous], season=2)
        self.assertEqual(proposal.destination, "/series/a")
        self.assertEqual(proposal.confidence, "baja")

    def test_inherited_low_confidence_is_not_overridden_by_another_record(self):
        uncertain = rec("Demo", "/series/a", season=1)
        uncertain.confidence = "baja"
        reviewed = rec("Demo", "/series/a", season=1)
        reviewed.confidence = "manual"
        proposal = propose_destination_with_confidence("Serie", "Demo", (), [uncertain, reviewed], season=1)
        self.assertEqual(proposal.confidence, "baja")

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

    def test_multiple_concrete_directories_pick_the_first(self):
        result = propose_destination(
            "Serie", "Nueva Serie",
            dirs(("/mnt/series/a", "Serie"), ("/mnt/series/b", "Serie")),
        )
        self.assertEqual(result, "/mnt/series/a")

    def test_prior_destination_is_another_root_and_the_configured_root_wins(self):
        prior = [rec("Otra Serie", "/mnt/series/otra")]
        result = propose_destination("Serie", "Nueva Serie", dirs(("/mnt/series", "Serie")), prior)
        self.assertEqual(result, "/mnt/series")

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

    def test_two_matching_folders_in_same_root_pick_the_first(self):
        cache = {"/series": [{"name": "Mi.Serie", "type": "dir"},
                             {"name": "Mi_Serie", "type": "dir"}]}
        result = propose_destination("Serie", "Mi Serie", dirs(("/series", "Serie")),
                                     dir_cache=cache, subfolder=True)
        self.assertEqual(result, "/series/Mi.Serie")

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
        # Solo cuenta el destino previo del servidor A: la raíz configurada
        # ocupa el primer lugar entre las candidatas.
        self.assertEqual(result, "/mnt/series")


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

    def test_multiple_matching_folders_pick_the_first(self):
        cache = {
            "/mnt/a": [{"name": "La Película", "type": "dir"}],
            "/mnt/b": [{"name": "La Película", "type": "dir"}],
        }
        directories = dirs(("/mnt/a", "Película"), ("/mnt/b", "Película"))
        self.assertEqual(
            propose_destination("Película", "La Película", directories, (), cache), "/mnt/a"
        )
        self.assertEqual(
            propose_destination(
                "Película", "La Película", directories, (), cache, subfolder=True
            ),
            "/mnt/a/La Película",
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

    def test_multiple_roots_with_subfolder_pick_the_first(self):
        result = propose_destination(
            "Serie", "Nueva Serie",
            dirs(("/mnt/series/a", "Serie"), ("/mnt/series/b", "Serie")),
            subfolder=True,
        )
        self.assertEqual(result, "/mnt/series/a/Nueva Serie")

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


class _IndexStub:
    """Vista mínima del índice recursivo: pares ruta/entrada bajo una raíz."""

    def __init__(self, entries):
        self.entries = entries

    def entries_under(self, root):
        for path, values in self.entries.items():
            if path != root and not path.startswith(root.rstrip("/") + "/"):
                continue
            for entry in values:
                yield path, entry


class RecursiveIndexDestinationTests(unittest.TestCase):
    """El índice anidado es evidencia adicional, sin saltarse las reglas."""

    def test_nested_folder_match_uses_the_real_full_path(self):
        cache = _IndexStub({
            "/mnt/series": [{"name": "Show", "type": "dir"}],
            "/mnt/series/Show": [{"name": "Season 1", "type": "dir"}],
        })
        proposal = propose_destination_with_confidence(
            "Serie", "Season 1", [sfd("/mnt/series", "Serie", True)], dir_cache=cache,
        )
        self.assertEqual(proposal.destination, "/mnt/series/Show/Season 1")
        self.assertEqual(proposal.confidence, "alta")

    def test_nested_match_without_subfolder_still_proposes_the_root(self):
        cache = _IndexStub({
            "/mnt/series/Show": [{"name": "Season 1", "type": "dir"}],
        })
        self.assertEqual(
            propose_destination(
                "Serie", "Season 1", [sfd("/mnt/series", "Serie", False)],
                dir_cache=cache,
            ),
            "/mnt/series",
        )

    def test_index_file_infers_the_real_parent_without_inventing_a_subfolder(self):
        cache = _IndexStub({
            "/mnt/series/Archivo": [
                {"name": "Show.S01E01.1080p.mkv", "type": "file"},
            ],
        })
        proposal = propose_destination_with_confidence(
            "Serie", "Show", [sfd("/mnt/series", "Serie", True)], dir_cache=cache,
            season=1,
        )
        # La carpeta real que contiene el archivo es la evidencia; no se
        # inventa «Archivo/Show» ni se añade una subcarpeta con el título.
        self.assertEqual(proposal.destination, "/mnt/series/Archivo")
        self.assertEqual(proposal.confidence, "alta")

    def test_index_file_from_other_season_does_not_override_same_season(self):
        cache = _IndexStub({
            "/mnt/series/T1": [{"name": "Show.S01E01.1080p.mkv", "type": "file"}],
            "/mnt/series/T2": [{"name": "Show.S02E01.1080p.mkv", "type": "file"}],
        })
        proposal = propose_destination_with_confidence(
            "Serie", "Show", [sfd("/mnt/series", "Serie", True)], dir_cache=cache, season=2,
        )
        self.assertEqual(proposal.destination, "/mnt/series/T2")

    def test_index_file_of_another_kind_is_not_used(self):
        cache = _IndexStub({
            "/mnt/pelis/Show": [
                {"name": "Show.S01E01.1080p.mkv", "type": "file"},
            ],
        })
        self.assertEqual(
            propose_destination(
                "Película", "Show", [sfd("/mnt/pelis", "Película", False)],
                dir_cache=cache,
            ),
            "/mnt/pelis",
        )

    def test_index_file_with_another_year_is_not_used(self):
        cache = _IndexStub({
            "/mnt/pelis/Dune-1984": [
                {"name": "Dune.1984.1080p.mkv", "type": "file"},
            ],
        })
        self.assertEqual(
            propose_destination(
                "Película", "Dune (2021)", [sfd("/mnt/pelis", "Película", False)],
                dir_cache=cache,
            ),
            "/mnt/pelis",
        )

    def test_index_file_with_the_same_year_is_used(self):
        cache = _IndexStub({
            "/mnt/pelis/Dune-2021": [
                {"name": "Dune.2021.1080p.mkv", "type": "file"},
            ],
        })
        self.assertEqual(
            propose_destination(
                "Película", "Dune (2021)", [sfd("/mnt/pelis", "Película", False)],
                dir_cache=cache,
            ),
            "/mnt/pelis/Dune-2021",
        )

    def test_index_file_is_limited_to_kind_roots(self):
        cache = _IndexStub({
            "/mnt/libros/La-Pelicula": [
                {"name": "La Pelicula.2020.1080p.mkv", "type": "file"},
            ],
        })
        roots = [sfd("/mnt/pelis", "Película", False), sfd("/mnt/libros", "Libro", False)]
        self.assertEqual(
            propose_destination("Película", "La Pelicula (2020)", roots, dir_cache=cache),
            "/mnt/pelis",
        )

    def test_index_takes_precedence_over_an_automatic_catalog_destination(self):
        cache = _IndexStub({
            "/mnt/series/Show": [
                {"name": "Show.S01E01.1080p.mkv", "type": "file"},
            ],
        })
        prior = [rec("Show", "/old/catalog/Show", kind="Serie")]
        proposal = propose_destination_with_confidence(
            "Serie", "Show", [sfd("/mnt/series", "Serie", True)], prior,
            dir_cache=cache, season=1,
        )
        self.assertEqual(proposal.destination, "/mnt/series/Show")
        self.assertEqual(proposal.confidence, "alta")

    def test_index_precedes_a_manual_record_of_another_season(self):
        cache = _IndexStub({
            "/mnt/series/Show": [
                {"name": "Show.S02E01.1080p.mkv", "type": "file"},
            ],
        })
        prior = [rec("Show", "/manual/Show", season=1, confidence="manual")]
        proposal = propose_destination_with_confidence(
            "Serie", "Show", [sfd("/mnt/series", "Serie", True)], prior,
            dir_cache=cache, season=2,
        )
        # La corrección manual pertenece a otra temporada; el índice describe
        # la temporada revisada y por eso la propuesta nueva lo prefiere.
        self.assertEqual(proposal.destination, "/mnt/series/Show")

    def test_manual_catalog_destination_wins_over_the_index(self):
        cache = _IndexStub({
            "/mnt/series/Other": [{"name": "Show", "type": "dir"}],
        })
        prior = [rec("Show", "/manual/Show", server="", confidence="manual")]
        proposal = propose_destination_with_confidence(
            "Serie", "Show", [sfd("/mnt/series", "Serie", True)], prior, dir_cache=cache,
        )
        self.assertEqual(proposal.destination, "/manual/Show")
        self.assertEqual(proposal.confidence, "alta")

    def test_sibling_root_prefix_is_not_used_as_evidence(self):
        cache = _IndexStub({
            "/mnt/series-otra/Show": [{"name": "Show", "type": "dir"}],
        })
        self.assertEqual(
            propose_destination(
                "Serie", "Show", [sfd("/mnt/series", "Serie", True)], dir_cache=cache,
            ),
            "/mnt/series/Show",
        )


def sfd(path, kind, subfolder, server=""):
    """Directorio con la opción de subcarpeta propia de esa raíz."""
    return SimpleNamespace(path=path, kind=kind, server=server, subfolder=subfolder)


class PerDirectorySubfolderTests(unittest.TestCase):
    """Cada raíz decide su subcarpeta; ``subfolder=`` explícito es el modo antiguo."""

    def test_root_with_subfolder_joins_title(self):
        roots = [sfd("/mnt/series", "Serie", True)]
        self.assertEqual(
            propose_destination("Serie", "Nueva Serie", roots), "/mnt/series/Nueva Serie"
        )

    def test_root_without_subfolder_returns_root(self):
        roots = [sfd("/mnt/series", "Serie", False)]
        self.assertEqual(propose_destination("Serie", "Nueva Serie", roots), "/mnt/series")

    def test_windows_root_with_subfolder_joins_title(self):
        roots = [sfd(r"D:\Series", "Serie", True)]
        self.assertEqual(
            propose_destination("Serie", "Nueva Serie", roots), r"D:\Series\Nueva Serie"
        )

    def test_two_roots_pick_the_first_even_when_both_enable_subfolder(self):
        roots = [sfd("/mnt/a", "Serie", True), sfd("/mnt/b", "Serie", True)]
        self.assertEqual(propose_destination("Serie", "Nueva Serie", roots),
                         "/mnt/a/Nueva Serie")

    def test_two_roots_with_mixed_options_pick_the_first(self):
        roots = [sfd("/mnt/a", "Serie", True), sfd("/mnt/b", "Serie", False)]
        self.assertEqual(propose_destination("Serie", "Nueva Serie", roots),
                         "/mnt/a/Nueva Serie")

    def test_existing_folder_with_subfolder_uses_real_name(self):
        cache = {"/mnt/pelis": [{"name": "La Película", "type": "dir"}]}
        roots = [sfd("/mnt/pelis", "Película", True)]
        self.assertEqual(
            propose_destination("Película", "LA PELÍCULA", roots, dir_cache=cache),
            "/mnt/pelis/La Película",
        )

    def test_existing_folder_without_subfolder_returns_root(self):
        cache = {"/mnt/pelis": [{"name": "La Película", "type": "dir"}]}
        roots = [sfd("/mnt/pelis", "Película", False)]
        self.assertEqual(
            propose_destination("Película", "La Película", roots, dir_cache=cache),
            "/mnt/pelis",
        )

    def test_matching_root_wins_over_other_root_with_its_own_option(self):
        cache = {"/mnt/b": [{"name": "La Película", "type": "dir"}]}
        roots = [sfd("/mnt/a", "Película", False), sfd("/mnt/b", "Película", True)]
        self.assertEqual(
            propose_destination("Película", "La Película", roots, dir_cache=cache),
            "/mnt/b/La Película",
        )

    def test_matches_in_two_roots_pick_the_first(self):
        cache = {
            "/mnt/a": [{"name": "La Película", "type": "dir"}],
            "/mnt/b": [{"name": "La Película", "type": "dir"}],
        }
        roots = [sfd("/mnt/a", "Película", True), sfd("/mnt/b", "Película", True)]
        self.assertEqual(
            propose_destination("Película", "La Película", roots, dir_cache=cache),
            "/mnt/a/La Película",
        )

    def test_two_folders_in_one_root_with_subfolder_pick_the_first(self):
        cache = {"/mnt/pelis": [{"name": "Misión Imposible", "type": "dir"},
                                {"name": "Misión.Imposible", "type": "dir"}]}
        roots = [sfd("/mnt/pelis", "Película", True)]
        self.assertEqual(
            propose_destination("Película", "Misión Imposible", roots, dir_cache=cache),
            "/mnt/pelis/Misión Imposible",
        )

    def test_two_folders_in_one_root_without_subfolder_share_the_root(self):
        cache = {"/mnt/pelis": [{"name": "Misión Imposible", "type": "dir"},
                                {"name": "Misión.Imposible", "type": "dir"}]}
        roots = [sfd("/mnt/pelis", "Película", False)]
        self.assertEqual(
            propose_destination("Película", "Misión Imposible", roots, dir_cache=cache),
            "/mnt/pelis",
        )

    def test_fallback_uses_option_of_that_root(self):
        self.assertEqual(
            propose_destination("Película", "La Película",
                                [sfd("/mnt/general", "Sin determinar", True)]),
            "/mnt/general/La Película",
        )
        self.assertEqual(
            propose_destination("Película", "La Película",
                                [sfd("/mnt/general", "Sin determinar", False)]),
            "/mnt/general",
        )

    def test_multiple_fallback_roots_pick_the_first(self):
        roots = [sfd("/mnt/a", "Sin determinar", True), sfd("/mnt/b", "Sin determinar", True)]
        self.assertEqual(propose_destination("Película", "La Película", roots),
                         "/mnt/a/La Película")

    def test_concrete_root_wins_over_fallback_regardless_of_option(self):
        roots = [sfd("/mnt/pelis", "Película", False),
                 sfd("/mnt/general", "Sin determinar", True)]
        self.assertEqual(propose_destination("Película", "La Película", roots), "/mnt/pelis")

    def test_explicit_true_overrides_root_without_subfolder(self):
        roots = [sfd("/mnt/series", "Serie", False)]
        self.assertEqual(
            propose_destination("Serie", "Nueva Serie", roots, subfolder=True),
            "/mnt/series/Nueva Serie",
        )

    def test_explicit_false_overrides_root_with_subfolder(self):
        roots = [sfd("/mnt/series", "Serie", True)]
        self.assertEqual(
            propose_destination("Serie", "Nueva Serie", roots, subfolder=False),
            "/mnt/series",
        )

    def test_prior_destination_is_not_a_root_when_root_enables_subfolder(self):
        prior = [rec("Otra Serie", "/mnt/series/otra")]
        roots = [sfd("/mnt/series", "Serie", True)]
        self.assertEqual(
            propose_destination("Serie", "Nueva Serie", roots, prior),
            "/mnt/series/Nueva Serie",
        )

    def test_prior_destination_is_a_root_when_root_disables_subfolder(self):
        prior = [rec("Otra Serie", "/mnt/series/otra")]
        roots = [sfd("/mnt/series", "Serie", False)]
        self.assertEqual(propose_destination("Serie", "Nueva Serie", roots, prior),
                         "/mnt/series")

    def test_catalog_destination_ignores_root_option(self):
        prior = [rec("Nueva Serie", "/mnt/otra/ubicacion")]
        roots = [sfd("/mnt/series", "Serie", True)]
        self.assertEqual(
            propose_destination("Serie", "Nueva Serie", roots, prior),
            "/mnt/otra/ubicacion",
        )

    def test_each_root_option_respects_server_isolation(self):
        roots = [sfd("/mnt/a", "Serie", True, server="http://a"),
                 sfd("/mnt/b", "Serie", False, server="http://b")]
        self.assertEqual(
            propose_destination("Serie", "Nueva Serie", roots, server="http://b"), "/mnt/b"
        )
        self.assertEqual(
            propose_destination("Serie", "Nueva Serie", roots, server="http://a"),
            "/mnt/a/Nueva Serie",
        )

    def test_directory_without_subfolder_attribute_counts_as_false(self):
        roots = [DirectoryConfig("/mnt/series", "Serie")]
        self.assertEqual(propose_destination("Serie", "Nueva Serie", roots), "/mnt/series")

    def test_contradictory_duplicate_root_options_are_ambiguous(self):
        roots = [sfd("/mnt/series", "Serie", True), sfd("/mnt/series", "Serie", False)]
        self.assertEqual(propose_destination("Serie", "Nueva Serie", roots), "")
        self.assertEqual(
            propose_destination("Serie", "Nueva Serie", roots, subfolder=True),
            "/mnt/series/Nueva Serie",
        )

    def test_unsafe_title_with_root_subfolder_returns_empty(self):
        roots = [sfd("/mnt/series", "Serie", True)]
        for title in ("../fuera", "carpeta/sub", r"C:\fuera", "", "CON", "nombre."):
            with self.subTest(title=title):
                self.assertEqual(propose_destination("Serie", title, roots), "")

    def test_unsafe_title_without_root_subfolder_still_returns_root(self):
        roots = [sfd("/mnt/series", "Serie", False)]
        self.assertEqual(propose_destination("Serie", "../fuera", roots), "/mnt/series")


class TitleYearMatchingTests(unittest.TestCase):
    """Un año final entre paréntesis es metadato; un año suelto es título."""

    def test_existing_folder_without_year_matches_title_with_explicit_year(self):
        cache = {"/mnt/pelis": [{"name": "Oppenheimer", "type": "dir"}]}
        roots = [sfd("/mnt/pelis", "Película", True)]
        self.assertEqual(
            propose_destination("Película", "Oppenheimer (2023)", roots, dir_cache=cache),
            "/mnt/pelis/Oppenheimer",
        )

    def test_existing_folder_with_the_same_explicit_year_matches(self):
        cache = {"/mnt/pelis": [{"name": "Oppenheimer (2023)", "type": "dir"}]}
        roots = [sfd("/mnt/pelis", "Película", True)]
        self.assertEqual(
            propose_destination("Película", "Oppenheimer (2023)", roots, dir_cache=cache),
            "/mnt/pelis/Oppenheimer (2023)",
        )

    def test_existing_folder_with_another_explicit_year_does_not_match(self):
        cache = {"/mnt/pelis": [
            {"name": "Oppenheimer (2020)", "type": "dir"},
            {"name": "Oppenheimer (2023)", "type": "dir"},
        ]}
        roots = [sfd("/mnt/pelis", "Película", True)]
        self.assertEqual(
            propose_destination("Película", "Oppenheimer (2023)", roots, dir_cache=cache),
            "/mnt/pelis/Oppenheimer (2023)",
        )

    def test_bare_numeric_title_is_not_reduced_to_the_word_before_it(self):
        cache = {"/mnt/pelis": [
            {"name": "Blade Runner", "type": "dir"},
            {"name": "Blade Runner 2049", "type": "dir"},
        ]}
        roots = [sfd("/mnt/pelis", "Película", True)]
        self.assertEqual(
            propose_destination("Película", "Blade Runner 2049 (2017)", roots, dir_cache=cache),
            "/mnt/pelis/Blade Runner 2049",
        )

    def test_prior_record_without_year_is_reused_for_title_with_explicit_year(self):
        prior = [rec("Oppenheimer", "/mnt/pelis/Oppenheimer", kind="Película")]
        self.assertEqual(
            propose_destination("Película", "Oppenheimer (2023)",
                                dirs(("/mnt/pelis", "Película")), prior),
            "/mnt/pelis/Oppenheimer",
        )

    def test_prior_record_with_another_explicit_year_is_not_reused(self):
        prior = [rec("Oppenheimer (2020)", "/mnt/pelis/Oppenheimer (2020)", kind="Película")]
        self.assertEqual(
            propose_destination("Película", "Oppenheimer (2023)",
                                dirs(("/mnt/pelis", "Película")), prior),
            "/mnt/pelis",
        )


class DestinationConfidenceTests(unittest.TestCase):
    """La confianza describe la propuesta de destino, no el tipo detectado."""

    def test_single_root_without_subfolder_is_high_confidence(self):
        proposal = propose_destination_with_confidence(
            "Serie", "Nueva Serie", [sfd("/mnt/series", "Serie", False)]
        )
        self.assertEqual(proposal, DestinationProposal("/mnt/series", "alta"))

    def test_single_root_with_subfolder_is_high_confidence(self):
        proposal = propose_destination_with_confidence(
            "Serie", "Nueva Serie", [sfd("/mnt/series", "Serie", True)]
        )
        self.assertEqual(proposal, DestinationProposal("/mnt/series/Nueva Serie", "alta"))

    def test_multiple_roots_pick_the_first_with_low_confidence(self):
        roots = [sfd("/mnt/series/a", "Serie", False), sfd("/mnt/series/b", "Serie", False)]
        proposal = propose_destination_with_confidence("Serie", "Nueva Serie", roots)
        self.assertEqual(proposal, DestinationProposal("/mnt/series/a", "baja"))

    def test_multiple_roots_with_subfolder_pick_the_first_with_low_confidence(self):
        roots = [sfd("/mnt/series/a", "Serie", True), sfd("/mnt/series/b", "Serie", True)]
        proposal = propose_destination_with_confidence("Serie", "Nueva Serie", roots)
        self.assertEqual(proposal, DestinationProposal("/mnt/series/a/Nueva Serie", "baja"))

    def test_single_fallback_root_is_medium_confidence(self):
        proposal = propose_destination_with_confidence(
            "Película", "La Película", [sfd("/mnt/general", "Sin determinar", False)]
        )
        self.assertEqual(proposal, DestinationProposal("/mnt/general", "media"))

    def test_multiple_fallback_roots_pick_the_first_with_low_confidence(self):
        roots = [sfd("/mnt/a", "Sin determinar", True), sfd("/mnt/b", "Sin determinar", True)]
        proposal = propose_destination_with_confidence("Película", "La Película", roots)
        self.assertEqual(proposal, DestinationProposal("/mnt/a/La Película", "baja"))

    def test_existing_folder_is_high_confidence_and_uses_the_real_name(self):
        cache = {"/mnt/pelis": [{"name": "La Película", "type": "dir"}]}
        proposal = propose_destination_with_confidence(
            "Película", "LA PELÍCULA", [sfd("/mnt/pelis", "Película", True)], dir_cache=cache
        )
        self.assertEqual(proposal, DestinationProposal("/mnt/pelis/La Película", "alta"))

    def test_multiple_matching_folders_pick_the_first_with_low_confidence(self):
        cache = {
            "/mnt/a": [{"name": "La Película", "type": "dir"}],
            "/mnt/b": [{"name": "La Película", "type": "dir"}],
        }
        roots = [sfd("/mnt/a", "Película", True), sfd("/mnt/b", "Película", True)]
        proposal = propose_destination_with_confidence(
            "Película", "La Película", roots, dir_cache=cache
        )
        self.assertEqual(proposal, DestinationProposal("/mnt/a/La Película", "baja"))

    def test_prior_destination_outranks_root_ambiguity(self):
        prior = [rec("La Película", "/mnt/elegida/La Película", kind="Película")]
        roots = [sfd("/mnt/a", "Película", True), sfd("/mnt/b", "Película", True)]
        proposal = propose_destination_with_confidence(
            "Película", "La Película", roots, prior
        )
        self.assertEqual(proposal, DestinationProposal("/mnt/elegida/La Película", "alta"))

    def test_unsafe_title_with_subfolder_has_no_destination_and_low_confidence(self):
        proposal = propose_destination_with_confidence(
            "Serie", "../fuera", [sfd("/mnt/series", "Serie", True)]
        )
        self.assertEqual(proposal, DestinationProposal("", "baja"))

    def test_no_roots_has_no_destination_and_low_confidence(self):
        proposal = propose_destination_with_confidence("Serie", "Nueva Serie", [])
        self.assertEqual(proposal, DestinationProposal("", "baja"))

    def test_contradictory_duplicate_roots_keep_no_destination_and_low_confidence(self):
        roots = [sfd("/mnt/series", "Serie", True), sfd("/mnt/series", "Serie", False)]
        proposal = propose_destination_with_confidence("Serie", "Nueva Serie", roots)
        self.assertEqual(proposal, DestinationProposal("", "baja"))

    def test_confidence_uses_only_the_requested_server(self):
        roots = [sfd("/mnt/a", "Serie", True, server="http://a"),
                 sfd("/mnt/b", "Serie", True, server="http://b")]
        proposal = propose_destination_with_confidence(
            "Serie", "Nueva Serie", roots, server="http://b"
        )
        self.assertEqual(proposal, DestinationProposal("/mnt/b/Nueva Serie", "alta"))

    def test_explicit_subfolder_mode_keeps_working(self):
        proposal = propose_destination_with_confidence(
            "Serie", "Nueva Serie",
            dirs(("/mnt/series/a", "Serie"), ("/mnt/series/b", "Serie")),
            subfolder=True,
        )
        self.assertEqual(proposal, DestinationProposal("/mnt/series/a/Nueva Serie", "baja"))

    def test_string_api_returns_the_same_destination(self):
        roots = [sfd("/mnt/series/a", "Serie", False), sfd("/mnt/series/b", "Serie", False)]
        self.assertEqual(propose_destination("Serie", "Nueva Serie", roots), "/mnt/series/a")


if __name__ == "__main__":
    unittest.main()
