"""Datos sintéticos reproducibles para el benchmark del catálogo local.

Genera archivos ``.torrent`` válidos (bencode v1) con títulos variados y una
identidad única por índice. Todo el contenido es sintético: no se leen torrents
reales, no se contacta ningún tracker y el catálogo del usuario nunca se toca.

Uso como módulo (lo normal desde ``scripts/benchmark_catalog.py``)::

    from catalog_fixture import build_torrents, default_directories

La generación depende solo de ``count``, ``seed`` y ``offset``; dos ejecuciones
con los mismos argumentos producen los mismos bytes y los mismos infohashes.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import hashlib
import random
import re
import unicodedata

# Dos listas de 56 palabras permiten 3136 combinaciones únicas sin recurrir a
# numeración: los títulos no son casi iguales entre sí.
_FIRST = (
    "Faro", "Jardín", "Protocolo", "Ciudad", "Río", "Bosque", "Archivo",
    "Código", "Estación", "Desierto", "Reloj", "Teatro", "Puente", "Isla",
    "Museo", "Tren", "Mercado", "Cielo", "Torre", "Semilla", "Laberinto",
    "Espejo", "Volcán", "Biblioteca", "Cosecha", "Frontera", "Túnel", "Feria",
    "Orquesta", "Caballo", "Naufragio", "Cumbre", "Pintura", "Reliquia",
    "Sendero", "Fábrica", "Diamante", "Huerto", "Catálogo", "Ventisca",
    "Cristal", "Tambor", "Oficina", "Pirata", "Ceniza", "Cueva", "Aurora",
    "Motor", "Pluma", "Ancla", "Faro Norte", "Grieta", "Jazmín", "Kiosco",
    "Lámpara", "Marea",
)
_SECOND = (
    "de Cristal", "Olvidado", "del Norte", "Escarlata", "de Hierro",
    "Silencioso", "de Medianoche", "Perdido", "de Papel", "Salvaje",
    "de Invierno", "Oculto", "de Cobre", "Errante", "de Verano", "Sagrado",
    "de Humo", "Invisible", "de Sal", "Lejano", "de Ámbar", "Prohibido",
    "de Ceniza", "Helado", "de Terciopelo", "Inmóvil", "de Otoño", "Secreto",
    "de Mármol", "Dormido", "de Tormenta", "Antiguo", "de Seda", "Quebrado",
    "de Primavera", "Recóndito", "de Niebla", "Azul", "de Pizarra",
    "Inquieto", "de Acero", "Nocturno", "de Barro", "Susurrante", "de Lino",
    "Último", "de Hielo", "Escondido", "de Bronce", "Tardío", "de Corcho",
    "Voraz", "de Piedra", "Amargo", "de Terracota", "Fugaz",
)
_QUALITIES = ("480p", "720p", "1080p", "2160p")
_KINDS = ("Película", "Serie", "Libro", "Otros", "Sin determinar")
_CAPACITY = len(_FIRST) * len(_SECOND)

# Extensiones que qBittorrent puede devolver en un nombre de torrent remoto.
_MEDIA_SUFFIXES = (".mkv", ".mp4", ".avi", ".m4v", ".mov")


@dataclass(frozen=True)
class FixtureTorrent:
    """Un `.torrent` sintético y los metadatos que el catálogo guardaría."""

    path: Path
    filename: str
    title: str
    kind: str
    season: int | None
    quality: str | None
    info_hash_v1: str
    index: int


@dataclass(frozen=True)
class DirectorySpec:
    """Directorio de descarga configurado (ruta del servidor, no local)."""

    path: str
    kind: str
    subfolder: bool = False


def default_directories() -> list[DirectorySpec]:
    """Raíces deterministas con el token «bench» que usa la búsqueda amplia.

    Son rutas con unidad de Windows a propósito: el servidor puede ser Windows
    y así el benchmark ejercita ese sabor de ruta también en Linux. Ninguna
    ruta se escribe ni se comprueba en disco: son destinos del servidor.
    """

    return [
        DirectorySpec("D:/bench/media/movies", "Película"),
        DirectorySpec("D:/bench/media/series", "Serie"),
        DirectorySpec("D:/bench/media/books", "Libro"),
        DirectorySpec("D:/bench/media/otros", "Sin determinar"),
    ]


def _slug(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value)
    ascii_text = decomposed.encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^A-Za-z0-9]+", ".", ascii_text).strip(".")
    return cleaned or "torrent"


def _title_for(global_index: int) -> str:
    if global_index >= _CAPACITY:
        raise ValueError(
            f"El banco de títulos sintéticos admite {_CAPACITY} entradas; "
            f"se pidió el índice {global_index}"
        )
    block, position = divmod(global_index, len(_FIRST))
    # Desplaza la segunda palabra dentro de cada bloque: los títulos
    # consecutivos no comparten el mismo sufijo ("... de Cristal").
    second = (block + position) % len(_SECOND)
    return f"{_FIRST[position]} {_SECOND[second]}"


def _kind_for(global_index: int) -> str:
    remainder = global_index % 10
    if remainder <= 4:
        return "Película"
    if remainder <= 7:
        return "Serie"
    if remainder == 8:
        return "Libro"
    return "Otros" if global_index % 20 == 9 else "Sin determinar"


def _torrent_bytes(name: str, global_index: int) -> bytes:
    """Bencode v1 mínimo y válido, con identidad distinta por índice."""

    encoded = name.encode("utf-8")
    length = 1024 + global_index
    pieces = hashlib.sha1(f"piezas-{global_index}".encode("ascii")).digest()
    info = (
        b"d6:lengthi"
        + str(length).encode("ascii")
        + b"e4:name"
        + str(len(encoded)).encode("ascii")
        + b":"
        + encoded
        + b"12:piece lengthi16384e6:pieces20:"
        + pieces
        + b"e"
    )
    return b"d4:info" + info + b"e"


def build_torrents(
    directory: str | Path,
    count: int,
    *,
    seed: int = 20261208,
    offset: int = 0,
    prefix: str = "catalogo",
) -> list[FixtureTorrent]:
    """Escribe ``count`` torrents válidos bajo ``directory`` y devuelve metadatos.

    ``offset`` desplaza el banco de títulos para que una tanda de importación
    no reutilice exactamente los mismos títulos que el catálogo sembrado.
    """

    if count < 0:
        raise ValueError("count no puede ser negativo")
    root = Path(directory)
    rng = random.Random((seed * 1_000_003) ^ offset)
    fixtures: list[FixtureTorrent] = []
    for position in range(count):
        global_index = offset + position
        title = _title_for(global_index)
        kind = _kind_for(global_index)
        quality = _QUALITIES[(global_index + rng.randrange(len(_QUALITIES))) % len(_QUALITIES)]
        season = None
        if kind == "Serie":
            season = 1 + (global_index * 7 + rng.randrange(12)) % 8
        year = 1980 + (global_index * 13 + rng.randrange(40)) % 45
        base = f"{prefix}.{global_index:05d}.{_slug(title)}"
        subdir = root
        if kind == "Película":
            filename = f"{base} ({year}) {quality}.torrent"
        elif kind == "Serie":
            episode = 1 + (global_index * 5 + rng.randrange(24)) % 24
            filename = f"{base}.S{season:02d}E{episode:02d}.{quality}.torrent"
            quality = quality
        elif kind == "Libro":
            filename = f"{base}.torrent"
            subdir = root / "books"
            quality = None
        else:
            filename = f"{base}.torrent"
            subdir = root / ("otros" if kind == "Otros" else "sin-determinar")
            quality = None
        subdir.mkdir(parents=True, exist_ok=True)
        path = subdir / filename
        payload = _torrent_bytes(path.stem, global_index)
        path.write_bytes(payload)
        # El infohash es el sha1 del diccionario `info` completo, tal como lo
        # calcula qbt.torrent. Se recalcula aquí para no importar el paquete.
        info_start = payload.index(b"4:info") + len(b"4:info")
        info_end = len(payload) - 1  # cierre del diccionario raíz
        info_hash = hashlib.sha1(payload[info_start:info_end]).hexdigest()
        fixtures.append(
            FixtureTorrent(
                path=path,
                filename=filename,
                title=title,
                kind=kind,
                season=season,
                quality=quality,
                info_hash_v1=info_hash,
                index=global_index,
            )
        )
    return fixtures


def remote_name(fixture: FixtureTorrent) -> str:
    """Nombre que devolvería ``torrents/info`` para ese torrent local."""

    stem = Path(fixture.filename).stem
    return stem + _MEDIA_SUFFIXES[fixture.index % len(_MEDIA_SUFFIXES)]


if __name__ == "__main__":  # pequeña utilidad manual
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory")
    parser.add_argument("count", type=int)
    parser.add_argument("--seed", type=int, default=20261208)
    args = parser.parse_args()
    items = build_torrents(args.directory, args.count, seed=args.seed)
    print(f"{len(items)} torrents en {args.directory}")
