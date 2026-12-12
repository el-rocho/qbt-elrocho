"""Clasificación local, conservadora, de nombres de archivos torrent."""

from dataclasses import dataclass
from pathlib import Path
import re

_PREFIX = re.compile(r"^(?:\[[^]]+\])+\s*")
_SEASON_EPISODE = re.compile(r"(?i)(?:\bS(\d{1,2})(?:E\d{1,3})?\b|\bSeason[ ._-]*(\d{1,2})\b)")
_QUALITY = re.compile(r"(?i)(?<!\d)(480|720|1080|2160)p\b")
_YEAR = re.compile(r"(?<!\w)((?:19|20)\d{2})(?!\w)")
_BRACKET_BEFORE = re.compile(r"[\(\[]\s*$")
_BRACKET_AFTER = re.compile(r"^\s*[\)\]]")


@dataclass(frozen=True)
class Proposal:
    source: Path
    kind: str
    title: str
    season: int | None
    quality: str | None
    confidence: str


def _movie_year(stem: str, quality_match) -> tuple[re.Match, int] | None:
    """Año de estreno declarado con certeza y posición donde empieza su metadato.

    Solo se separa del título un año entre paréntesis o corchetes, o el último
    de dos o más años (el anterior se conserva como parte del título). Un único
    año suelto es ambiguo —``Blade Runner 2049`` y ``Wonder Woman 1984`` pueden
    formar parte del título— y se deja intacto. Un año posterior a la calidad
    es siempre metadato y no compite con el título. Sin calidad no se arriesga
    una clasificación de película.
    """
    if quality_match is None:
        return None
    before_quality = [match for match in _YEAR.finditer(stem)
                      if match.start() < quality_match.start()]
    if not before_quality:
        after_quality = [match for match in _YEAR.finditer(stem)
                         if match.start() >= quality_match.end()]
        if not after_quality:
            return None
        return after_quality[-1], quality_match.start()
    match = before_quality[-1]
    before, after = stem[:match.start()], stem[match.end():]
    if _BRACKET_BEFORE.search(before) and _BRACKET_AFTER.match(after):
        opener = max(before.rfind("("), before.rfind("["))
        return match, opener
    if len(before_quality) > 1:
        return match, match.start()
    return None


def classify(path: str | Path) -> Proposal:
    """Interpreta el nombre sin enviar ni alterar el archivo original.

    Una película solo se reconoce con dos señales conservadoras: un año entre
    1900 y 2099 y una calidad explícita (480p, 720p, 1080p o 2160p). El año de
    estreno solo se mueve a ``(año)`` cuando es inequívoco (entre paréntesis,
    corchetes o después de otro año del título); un año suelto se conserva tal
    cual para no romper títulos como ``Blade Runner 2049``. La temporada de una
    serie tiene prioridad.
    """
    source = Path(path)
    stem = _PREFIX.sub("", source.stem).replace(".", " ").replace("_", " ")
    season_match = _SEASON_EPISODE.search(stem)
    quality_match = _QUALITY.search(stem)
    quality_start = quality_match.start() if quality_match else len(stem)
    season = int(season_match.group(1) or season_match.group(2)) if season_match else None
    movie_year = None
    if season_match:
        kind, confidence = "Serie", "alta" if stem[:season_match.start()].strip(" -._") else "baja"
        cut = min(season_match.start(), quality_start)
    elif source.parent.name.casefold() in {"libros", "books"}:
        kind, confidence = "Libro", "media"
        cut = quality_start
    elif quality_match is not None and _YEAR.search(stem):
        kind, confidence = "Película", "alta"
        movie = _movie_year(stem, quality_match)
        if movie is None:
            # Año suelto y ambiguo: no se reescribe el título ni se declara
            # un año de estreno que el nombre no justifica.
            cut = quality_start
        else:
            movie_year, movie_start = movie
            cut = min(movie_start, quality_start)
            if cut == 0:
                # El año abre el nombre: forma parte del título
                # (``2001: A Space Odyssey``), no es un metadato que deba moverse.
                cut, movie_year = quality_start, None
    else:
        kind, confidence = "Sin determinar", "baja"
        cut = quality_start
    title = re.sub(r"\s+", " ", stem[:cut]).strip(" -._")
    if not title:
        title = source.stem
    elif movie_year is not None:
        title = f"{title} ({movie_year.group(1)})"
    return Proposal(source, kind, title, season, quality_match.group(1) + "p" if quality_match else None, confidence)
