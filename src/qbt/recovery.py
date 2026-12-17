"""Recuperación explícita de un torrent ausente, sin iniciar la descarga.

La recuperación vuelve a enviar un ``.torrent`` que el historial da por enviado
pero que ya no está en el servidor. No es un reintento: exige demostrar la
ausencia con una fotografía fresca, comprobar que el archivo local sigue siendo
exactamente el mismo y que el destino es seguro, y dejar el alta detenida para
que la persona decida cuándo empezar. Nunca se reintenta un POST cuyo resultado
es incierto y nunca se promete que los datos descargados sean íntegros.
"""

from __future__ import annotations

import ntpath
import posixpath
from dataclasses import dataclass
from pathlib import Path
from pathlib import PureWindowsPath

from .destinations import _has_parent_reference
from .qbittorrent import QBittorrentError
from .status import (
    MAX_REMOTE_TORRENTS,
    complete_hashes,
    declared_hashes_are_complete,
    remote_may_be_identity,
    torrent_identity,
)
from .torrent import MAX_TORRENT_BYTES, TorrentError, identify_torrent

# Estados en los que qBittorrent declara el alta detenida o comprobando. Las
# variantes ``UP`` cubren un torrent ya completo; ``paused*`` son las antiguas
# (qBittorrent 4.x). Cualquier otro estado implica que el alta no quedó como se
# pidió y no se puede presentar como recuperación correcta.
_STOPPED_OR_CHECKING = frozenset(
    {
        "stoppedDL",
        "stoppedUP",
        "pausedDL",
        "pausedUP",
        "checkingDL",
        "checkingUP",
        "checkingResumeData",
        "queuedForChecking",
    }
)


def _record_hashes(record) -> dict[str, str]:
    """Identidad completa del registro, normalizada a minúsculas.

    Solo se aceptan hashes completos. Un valor truncado, vacío o de otro tipo
    no prueba identidad y se rechaza en lugar de ignorarse: ignorarlo podría
    convertir un registro dañado en una ausencia aparente.
    """
    raw_v1 = getattr(record, "info_hash_v1", None)
    raw_v2 = getattr(record, "info_hash_v2", None)
    hashes = complete_hashes(raw_v1, raw_v2)
    provided = sum(value is not None for value in (raw_v1, raw_v2))
    if len(hashes) != provided:
        raise QBittorrentError(
            "La identidad guardada del torrent está truncada o no es válida; "
            "no se puede comprobar la ausencia"
        )
    if not hashes:
        raise QBittorrentError(
            "La identidad guardada del torrent está incompleta; se requiere "
            "al menos un hash completo para comprobar la ausencia"
        )
    return hashes


def _complete_snapshot(client) -> tuple[list[dict], list[tuple[dict, dict[str, str]]]]:
    """Consulta fresca de ``torrents/info`` que puede demostrar ausencia.

    Una fotografía solo sirve si es una lista completa y cada entrada declara
    al menos un hash completo. Una entrada sin identidad podría ser el torrent
    buscado y, por tanto, impide afirmar que no está. También se rechaza
    cualquier hash declarado con longitud distinta de la esperada: un valor
    truncado no identifica y podría ocultar una coincidencia. Se comprueba
    ``MAX_REMOTE_TORRENTS`` aunque el cliente use otro límite configurado.
    """
    torrents = client.torrents_info(include_files=False)
    if not isinstance(torrents, list):
        raise QBittorrentError(
            "Respuesta no válida de qBitTorrent para torrents/info: "
            "se esperaba una lista"
        )
    if len(torrents) > MAX_REMOTE_TORRENTS:
        raise QBittorrentError(
            "La consulta de torrents supera el límite de "
            f"{MAX_REMOTE_TORRENTS} entradas; no se puede demostrar la ausencia"
        )
    entries: list[tuple[dict, dict[str, str]]] = []
    for torrent in torrents:
        if not isinstance(torrent, dict):
            raise QBittorrentError(
                "Respuesta no válida de qBitTorrent para torrents/info: "
                "entrada no es objeto"
            )
        if not declared_hashes_are_complete(torrent):
            raise QBittorrentError(
                "La consulta de torrents contiene un hash truncado o no "
                "válido; no se puede demostrar la ausencia"
            )
        v1, v2 = torrent_identity(torrent)
        if v1 is None and v2 is None:
            raise QBittorrentError(
                "La consulta de torrents está incompleta: una entrada no "
                "declara una identidad completa y no se puede demostrar la "
                "ausencia"
            )
        entries.append((torrent, complete_hashes(v1, v2)))
    return torrents, entries


def _relation(target: dict[str, str], candidate: dict[str, str]) -> str:
    """Relación entre dos identidades: sin parentesco, coincidencia o conflicto.

    Un conflicto aparece cuando comparten al menos una familia de hash con el
    mismo valor y otra familia compartida discrepa. Si todas las familias
    compartidas discrepan, los torrents son distintos: no hay conflicto.
    """
    shared = target.keys() & candidate.keys()
    if not shared:
        return "none"
    equal = [key for key in shared if target[key] == candidate[key]]
    if not equal:
        return "none"
    if len(equal) == len(shared):
        return "match"
    return "conflict"


def _ambiguous(torrents: list[dict], target: dict[str, str], skip=()) -> bool:
    """Hay un hash genérico truncado que podría ser el torrent buscado.

    Se excluyen las entradas ya identificadas como coincidencia exacta: el
    hash genérico de 40 caracteres de un torrent v2 puede ser el prefijo de su
    propia v2 y no debe invalidar la verificación de su alta única.
    """
    candidates = [torrent for torrent in torrents if all(torrent is not item for item in skip)]
    return remote_may_be_identity(target.get("v1"), target.get("v2"), candidates)


def _check_absent(client, target: dict[str, str]) -> None:
    torrents, entries = _complete_snapshot(client)
    for _torrent, hashes in entries:
        if _relation(target, hashes) == "match":
            raise QBittorrentError(
                "El torrent ya está presente en el servidor; no se recupera"
            )
    for _torrent, hashes in entries:
        if _relation(target, hashes) == "conflict":
            raise QBittorrentError(
                "La consulta contiene una identidad en conflicto con el "
                "registro; no se puede demostrar la ausencia"
            )
    if _ambiguous(torrents, target):
        raise QBittorrentError(
            "La consulta contiene una identidad ambigua (hash truncado) que "
            "podría ser el torrent; no se puede demostrar la ausencia"
        )


def check_absent(client, record) -> None:
    """Comprueba que el torrent no está en el servidor.

    Realiza una consulta fresca a ``torrents/info`` (sin caché) y devuelve
    ``None`` solo si la fotografía completa demuestra la ausencia. Lanza
    ``QBittorrentError`` si el registro no tiene una identidad completa, si la
    consulta falla, si supera ``MAX_REMOTE_TORRENTS``, si alguna entrada no declara
    identidad, si la identidad está presente, si hay un conflicto entre hashes
    o si un hash genérico truncado deja la ausencia en duda. Un fallo de red
    nunca se interpreta como ausencia.
    """
    _check_absent(client, _record_hashes(record))


def _check_server(client, record) -> None:
    """El registro debe pertenecer al servidor activo, no a otro."""
    server = getattr(record, "server", None)
    base_url = getattr(client, "base_url", None)
    if not isinstance(server, str) or not server:
        raise QBittorrentError(
            "El registro no declara servidor; no se puede demostrar que "
            "pertenezca al servidor activo"
        )
    if not isinstance(base_url, str) or not base_url:
        raise QBittorrentError(
            "El cliente no declara la URL del servidor activo; no se recupera"
        )
    if server.rstrip("/") != base_url.rstrip("/"):
        raise QBittorrentError(
            "El servidor del registro no coincide con el servidor activo; "
            "no se recupera"
        )


def _safe_destination(record) -> str:
    """Destino que no puede escapar de su raíz ni depender del directorio actual.

    Se exige ruta absoluta POSIX o Windows, sin caracteres de control y sin
    componentes ``..``. También se rechaza la raíz de un volumen o de un
    recurso compartido: guardar torrents directamente allí no es un destino
    utilizable. No se conocen aquí las raíces configuradas, así que la
    pertenencia a ellas debe comprobarla quien construye el registro.
    """
    destination = getattr(record, "destination", None)
    if not isinstance(destination, str) or not destination:
        raise QBittorrentError(
            "El destino guardado no es seguro: falta la ruta absoluta"
        )
    if any(ord(char) < 32 or ord(char) == 127 for char in destination):
        raise QBittorrentError(
            "El destino guardado no es seguro: contiene caracteres de control"
        )
    if not (destination.startswith("/") or PureWindowsPath(destination).is_absolute()):
        raise QBittorrentError(
            "El destino guardado no es seguro: debe ser una ruta absoluta"
        )
    if _has_parent_reference(destination):
        raise QBittorrentError(
            "El destino guardado no es seguro: contiene un componente '..'"
        )
    if destination.startswith("/"):
        if not destination.strip("/") or posixpath.normpath(destination) == "/":
            raise QBittorrentError(
                "El destino guardado no es seguro: es la raíz del sistema"
            )
    else:
        _drive, tail = ntpath.splitdrive(destination)
        if not tail.strip("\\/"):
            raise QBittorrentError(
                "El destino guardado no es seguro: es la raíz de un volumen"
            )
    return destination


def _read_verified(record, target: dict[str, str]) -> tuple[Path, bytes]:
    """Relee el ``.torrent`` y exige la identidad exacta guardada.

    La identidad se calcula sobre los mismos bytes que se van a enviar, de modo
    que sustituir el archivo entre la lectura y el POST no pueda colar otro
    contenido. La comparación es exacta: si el archivo ahora declara una familia
    de hash distinta o adicional, no se recupera.
    """
    source = getattr(record, "source", None)
    if not isinstance(source, str) or not source:
        raise QBittorrentError(
            "El registro no declara un archivo .torrent de origen"
        )
    path = Path(source)
    if not path.name:
        raise QBittorrentError(
            "El origen guardado no identifica un archivo .torrent"
        )
    try:
        with path.open("rb") as handle:
            content = handle.read(MAX_TORRENT_BYTES + 1)
    except OSError as exc:
        raise QBittorrentError(
            f"No se pudo leer {path.name}: {exc.strerror or exc}"
        ) from None
    if len(content) > MAX_TORRENT_BYTES:
        raise QBittorrentError(
            f"El archivo supera el límite de {MAX_TORRENT_BYTES} bytes"
        )
    try:
        identity = identify_torrent(content)
    except TorrentError as exc:
        raise QBittorrentError(
            f"No se pudo verificar la identidad de {path.name}: {exc}"
        ) from None
    if (identity.info_hash_v1, identity.info_hash_v2) != (
        target.get("v1"), target.get("v2")
    ):
        raise QBittorrentError(
            f"La identidad de {path.name} ya no coincide exactamente con la "
            "guardada; no se recupera"
        )
    return path, content


def _verify_added(client, target: dict[str, str]) -> dict:
    """Comprueba que el alta posterior existe una sola vez y está detenida.

    Una única consulta fresca, sin sondeos ni esperas: si el torrent no aparece
    una sola vez en estado detenido o de comprobación, la recuperación no puede
    darse por buena. No se examina el progreso ni se afirma que los datos estén
    íntegros o que la comprobación haya terminado; solo se informa del estado
    que el servidor declara en ese momento.
    """
    torrents, entries = _complete_snapshot(client)
    for _torrent, hashes in entries:
        if _relation(target, hashes) == "conflict":
            raise QBittorrentError(
                "El alta posterior contiene una identidad en conflicto con el "
                "registro; no se puede verificar la recuperación"
            )
    matches = [
        torrent for torrent, hashes in entries
        if _relation(target, hashes) == "match"
    ]
    if not matches:
        if _ambiguous(torrents, target):
            raise QBittorrentError(
                "El alta posterior contiene una identidad ambigua que podría "
                "ser el torrent; no se puede verificar la recuperación"
            )
        raise QBittorrentError(
            "El torrent no aparece tras el alta; no se puede verificar la "
            "recuperación y no se reintenta"
        )
    if len(matches) > 1:
        raise QBittorrentError(
            "El torrent aparece más de una vez tras el alta; no se puede "
            "verificar una recuperación única"
        )
    if _ambiguous(torrents, target, skip=matches):
        raise QBittorrentError(
            "El alta posterior contiene otra identidad ambigua que podría ser "
            "el torrent; no se puede verificar una recuperación única"
        )
    state = matches[0].get("state")
    if not isinstance(state, str) or state not in _STOPPED_OR_CHECKING:
        detail = state if isinstance(state, str) and state else "sin estado"
        raise QBittorrentError(
            "El torrent no quedó detenido ni en comprobación tras el alta "
            f"(estado: {detail}); no se reintenta"
        )
    return matches[0]


def recover(client, record) -> dict:
    """Recupera un torrent ausente dejándolo detenido, o lanza un error.

    Pasos, en este orden: valida la identidad completa del registro y que
    pertenezca al servidor activo, comprueba que el destino es seguro, relee el
    ``.torrent`` exigiendo la identidad exacta, vuelve a demostrar la ausencia
    con una consulta fresca y envía un único POST detenido (``stopped=true``,
    ``forced=false``, ``autoTMM=false``, ``skip_checking=false``). Después
    verifica con otra consulta fresca que el alta aparece una sola vez y en
    estado detenido o de comprobación.

    Límites: no se reintenta nunca, ni el POST ni la verificación; un fallo de
    transporte deja el resultado en duda y se informa. Solo se admite si la
    versión de Web API entiende ``stopped``. La verificación no promete
    integridad de los datos ni que la comprobación haya terminado, solo el
    estado declarado por el servidor. No modifica el catálogo ni el historial.
    Devuelve la entrada remota verificada (con ``save_path`` y ``state``) para
    que el llamador registre la ruta efectiva.
    """
    target = _record_hashes(record)
    _check_server(client, record)
    destination = _safe_destination(record)
    path, content = _read_verified(record, target)
    _check_absent(client, target)
    client.add_torrent_stopped(content, path.name, destination)
    return _verify_added(client, target)


@dataclass(frozen=True)
class Verification:
    """Resultado de comprobar por identidad un alta posterior al POST.

    ``confirmed`` es ``True`` solo cuando una consulta fresca encuentra el
    torrent exactamente una vez (y, si se exige, detenido o comprobando).
    ``torrent`` es la entrada remota coincidente; ``reason`` explica por qué
    no se pudo confirmar sin afirmar nada sobre el contenido descargado.
    """

    confirmed: bool
    torrent: dict | None = None
    reason: str | None = None


def ensure_not_present(client, record) -> None:
    """Descarta un duplicado exacto antes de enviar, con una consulta dirigida.

    Consulta ``torrents/info`` filtrada solo por las identidades completas del
    registro. Si el servidor devuelve una coincidencia exacta, un conflicto o
    una identidad ambigua, no se puede descartar el duplicado y no se envía:
    se lanza ``QBittorrentError``. Una respuesta vacía o sin coincidencia no
    demuestra ausencia por sí sola, pero permite continuar; el ``POST`` y su
    verificación posterior siguen siendo la autoridad.
    """
    target = _record_hashes(record)
    keys = sorted(set(target.values()))
    rows = client.torrents_info(include_files=False, hashes=keys)
    if not isinstance(rows, list):
        raise QBittorrentError(
            "Respuesta no válida de qBitTorrent para la comprobación previa"
        )
    entries = []
    for torrent in rows:
        if not isinstance(torrent, dict):
            raise QBittorrentError(
                "Respuesta no válida de qBitTorrent para la comprobación previa"
            )
        v1, v2 = torrent_identity(torrent)
        entries.append((torrent, complete_hashes(v1, v2)))
    for _torrent, hashes in entries:
        if _relation(target, hashes) == "match":
            raise QBittorrentError(
                "El torrent ya está presente en el servidor; no se envía"
            )
    for _torrent, hashes in entries:
        if _relation(target, hashes) == "conflict":
            raise QBittorrentError(
                "La comprobación previa contiene una identidad en conflicto; "
                "no se envía"
            )
    if _ambiguous(rows, target):
        raise QBittorrentError(
            "La comprobación previa contiene una identidad ambigua que podría "
            "ser el torrent; no se envía"
        )


def verify_add(client, record, *, require_stopped: bool = False) -> Verification:
    """Consulta por identidad tras el alta y confirma (o no) el resultado.

    Una única consulta fresca filtrada por las identidades completas del
    registro, sin sondeos ni reintentos. Devuelve ``Verification`` con la
    entrada remota cuando aparece exactamente una vez; en caso contrario,
    ``confirmed=False`` con el motivo. Un fallo de transporte no se confunde
    con ausencia: queda como «no confirmado» y el llamador decide. No examina
    el progreso ni afirma que los datos estén íntegros.
    """
    target = _record_hashes(record)
    keys = sorted(set(target.values()))
    try:
        rows = client.torrents_info(include_files=False, hashes=keys)
    except QBittorrentError as exc:
        return Verification(False, reason=f"consulta de verificación fallida: {exc}")
    if not isinstance(rows, list):
        return Verification(False, reason="respuesta no válida")
    entries = []
    for torrent in rows:
        if not isinstance(torrent, dict):
            return Verification(False, reason="respuesta no válida")
        v1, v2 = torrent_identity(torrent)
        entries.append((torrent, complete_hashes(v1, v2)))
    for _torrent, hashes in entries:
        if _relation(target, hashes) == "conflict":
            return Verification(False, reason="identidad en conflicto")
    matches = [
        torrent for torrent, hashes in entries
        if _relation(target, hashes) == "match"
    ]
    if not matches:
        if _ambiguous(rows, target):
            return Verification(False, reason="identidad ambigua")
        return Verification(False, reason="no aparece tras el alta")
    if len(matches) > 1:
        return Verification(False, reason="aparece más de una vez")
    state = matches[0].get("state")
    if require_stopped and (not isinstance(state, str) or state not in _STOPPED_OR_CHECKING):
        detail = state if isinstance(state, str) and state else "sin estado"
        return Verification(False, reason=f"no quedó detenido (estado: {detail})")
    return Verification(True, torrent=matches[0])
