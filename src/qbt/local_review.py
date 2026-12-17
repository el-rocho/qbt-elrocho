"""Panel de revisión y catálogo local; el envío lo orquesta la ventana principal."""

from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from functools import cache
from pathlib import Path, PureWindowsPath
import re
import unicodedata

from PySide6.QtCore import QEvent, QRect, QStringListModel, Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFrame,
    QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton,
    QSizePolicy, QProgressDialog, QStyle, QStyledItemDelegate, QStyleOptionViewItem,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from .catalog import Catalog, CatalogError, LocalRecord, SendRecord
from .classification import Proposal, classify
from .destinations import (
    DestinationProposal,
    MovingContent,
    is_moving,
    _candidate_keys,
    _title_key,
    _file_destinations,
    _file_title_matches,
    _has_parent_reference,
    _kind_directories,
    _path_within,
    candidate_destinations,
    normalize_title,
    propose_destination,
    propose_destination_with_confidence,
)
from .import_diagnostics import (
    EVENT_ERROR,
    EVENT_HIDDEN_FILTERS,
    EVENT_HIDDEN_SERVER,
    EVENT_IMPORTED,
    EVENT_SKIPPED,
    EVENT_UNCHANGED,
    ImportLog,
    log_path_for_catalog,
)
from .torrent import TorrentError, read_torrent
from .review import MatchIndex
from .status import (
    IdentityIndex,
    RemoteSnapshot,
    MAX_REMOTE_TORRENTS,
    PENDING,
    PRESENT,
    SENT_ABSENT,
    SENT_PRESENT,
    UNCHECKED,
    complete_hashes,
    identities_match,
    status_for,
    torrent_identity,
)
from .style import ACTIONS_BAR_QSS, SEND_BUTTON_QSS

KINDS = ("Sin determinar", "Película", "Serie", "Libro", "Otros")

# Filtros de solo vista. La opción «Todos…»/«Cualquier…» no restringe; el
# resto de opciones se combina con «y».
STATUS_FILTER_ALL = "Todos los estados"
STATUS_FILTER_PENDING = "Pendiente"
STATUS_FILTER_SENT_ALL = "Enviado (todos)"
STATUS_FILTER_SENT_PRESENT = "Enviado presente"
STATUS_FILTER_SENT_ABSENT = "Enviado ausente"
STATUS_FILTER_SENT_UNCHECKED = "Enviado sin comprobar"
STATUS_FILTER_PRESENT = "En servidor (no enviado)"
STATUS_FILTERS = (
    STATUS_FILTER_ALL, STATUS_FILTER_PENDING, STATUS_FILTER_SENT_ALL,
    STATUS_FILTER_SENT_PRESENT, STATUS_FILTER_SENT_ABSENT,
    STATUS_FILTER_SENT_UNCHECKED, STATUS_FILTER_PRESENT,
)
TYPE_FILTER_ALL = "Todos los tipos"
TYPE_FILTER_MOVIES = "Películas"
TYPE_FILTER_SERIES = "Series"
TYPE_FILTER_BOOKS = "Libros"
TYPE_FILTER_OTHER = "Otros"
TYPE_FILTERS = (
    TYPE_FILTER_ALL, TYPE_FILTER_MOVIES, TYPE_FILTER_SERIES,
    TYPE_FILTER_BOOKS, TYPE_FILTER_OTHER,
)
DATE_FILTER_ALL = "Cualquier fecha"
DATE_FILTER_7 = "7 días"
DATE_FILTER_30 = "30 días"
DATE_FILTER_365 = "365 días"
DATE_FILTERS = (DATE_FILTER_ALL, DATE_FILTER_7, DATE_FILTER_30, DATE_FILTER_365)
# Días naturales, contando hoy; el día se interpreta en la zona local.
DATE_FILTER_DAYS = {DATE_FILTER_7: 7, DATE_FILTER_30: 30, DATE_FILTER_365: 365}
_TYPE_FILTER_KINDS = {
    TYPE_FILTER_MOVIES: {"Película"},
    TYPE_FILTER_SERIES: {"Serie"},
    TYPE_FILTER_BOOKS: {"Libro"},
    # El usuario agrupa aquí lo que no es película, serie ni libro: «Otros» y
    # las revisiones que siguen «Sin determinar».
    TYPE_FILTER_OTHER: {"Otros", "Sin determinar"},
}

# La columna «Confianza» solo muestra Alta, Media o Baja. El registro y el
# catálogo conservan el valor interno completo (incluida la procedencia:
# «catálogo», «título» o «manual»); este mapa es solo presentación. Un destino
# manual equivale a una decisión del usuario; «catálogo» y «título» se
# almacenan solo si el destino propuesto tenía confianza alta. Cualquier valor
# desconocido (catálogos antiguos o editados) falla cerrado a Baja, igual que
# una fila sin destino.
_CONFIDENCE_HIGH = frozenset({"alta", "manual", "catálogo", "título", "servidor"})
_CONFIDENCE_MEDIUM = frozenset({"media", "archivo"})


def confidence_label(confidence: str, destination: str = "") -> str:
    """Etiqueta visible de la columna «Confianza»: Alta, Media o Baja.

    ``confidence`` es el valor interno del registro y no se modifica; la
    función solo traduce a la presentación. Sin destino no hay propuesta que
    respalde ninguna confianza, así que se muestra Baja aunque el valor
    interno sea «manual» (destino borrado por el usuario).
    """
    if not destination:
        return "Baja"
    if confidence in _CONFIDENCE_HIGH:
        return "Alta"
    if confidence in _CONFIDENCE_MEDIUM:
        return "Media"
    return "Baja"


# Etiquetas del registro diagnóstico. Solo presentación: los códigos guardados
# son cerrados y no incluyen texto libre.
_LOG_EVENT_LABELS = {
    "imported": "incorporado",
    "unchanged": "ya estaba",
    "hidden_filters": "oculto por filtros",
    "hidden_server": "oculto por otro servidor",
    "error": "error",
    "skipped": "omitido",
    "other": "otro",
}
_LOG_REASON_LABELS = {
    "active_filters": "los filtros de la vista no lo muestran",
    "other_server": "pertenece a otro servidor",
    "torrent_unreadable": "no se pudo leer el torrent",
    "catalog_write_failed": "no se pudo guardar en el catálogo",
    "catalog_unavailable": "el catálogo local no está disponible",
    "catalog_read_failed": "no se pudo leer el catálogo",
    "history_read_failed": "no se pudo leer el historial de envíos",
    "aborted": "se detuvo la importación anterior",
    "other": "sin detalle",
}


def import_log_path_for(settings=None, catalog_path=None) -> Path | None:
    """Ruta del registro a partir de la configuración o del catálogo.

    Es la vía reutilizable fuera del panel: la ventana principal puede ofrecer
    el visor en modo sin conexión porque solo necesita el catálogo local, nunca
    una URL ni una sesión. ``None`` significa que el catálogo vive en memoria y
    no hay archivo que consultar.
    """
    if catalog_path is None:
        if settings is None or not hasattr(settings, "fileName"):
            return None
        catalog_path = Path(settings.fileName()).with_suffix(".sqlite3")
    return log_path_for_catalog(catalog_path)


class _ImportProgress(QProgressDialog):
    """El lote no admite cancelación ni cierre durante el volcado a la tabla."""

    def reject(self):
        pass

    def closeEvent(self, event):
        event.ignore()


class ImportLogDialog(QDialog):
    """Vista de solo lectura del registro diagnóstico de importaciones."""

    def __init__(self, path, entries: list[dict[str, str]], parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Registro de importaciones")
        self.resize(720, 420)
        layout = QVBoxLayout(self)
        intro = QLabel(
            "Últimas importaciones locales. No contiene credenciales, URL ni el "
            "contenido de los torrents."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.path_label = QLabel(str(path) if path is not None else "")
        self.path_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.path_label.setWordWrap(True)
        layout.addWidget(self.path_label)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.text.setPlainText(
            "\n".join(self._format(entry) for entry in entries)
            if entries else "Todavía no hay importaciones registradas."
        )
        layout.addWidget(self.text, 1)
        close_button = QPushButton("Cerrar")
        close_button.clicked.connect(self.accept)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(close_button)
        layout.addLayout(row)

    @staticmethod
    def _format(entry: dict[str, str]) -> str:
        event = _LOG_EVENT_LABELS.get(entry.get("event", ""), entry.get("event", ""))
        reason = _LOG_REASON_LABELS.get(entry.get("reason", ""), "")
        parts = [entry.get("ts", ""), event, f"«{entry.get('file', '?')}»"]
        if reason:
            parts.append(reason)
        return " · ".join(part for part in parts if part)


class CenteredCheckDelegate(QStyledItemDelegate):
    """Dibuja el indicador de la casilla centrado en la celda.

    La casilla sigue siendo el estado del ``QTableWidgetItem`` y no un widget
    por fila: al ordenar por cualquier columna, el valor viaja con el registro
    y nunca queda una casilla marcada sobre otra fila.

    Como el estilo nativo calcula su zona activa donde dibujaría el indicador
    (a la izquierda), aquí se dibuja centrado y se acepta el clic únicamente
    sobre esa casilla centrada: el área activa coincide con la visible.
    """

    # Tolerancia alrededor del indicador para que su borde pintado también
    # responda; nunca alcanza el resto de la celda.
    HIT_MARGIN = 2

    def _indicator_rect(self, option) -> QRect:
        widget = option.widget
        style = widget.style() if widget is not None else QApplication.style()
        width = style.pixelMetric(QStyle.PixelMetric.PM_IndicatorWidth, None, widget)
        height = style.pixelMetric(QStyle.PixelMetric.PM_IndicatorHeight, None, widget)
        rect = QRect(0, 0, width, height)
        rect.moveCenter(option.rect.center())
        return rect

    def paint(self, painter, option, index) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        if not (opt.features & QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator):
            super().paint(painter, option, index)
            return
        widget = opt.widget
        style = widget.style() if widget is not None else QApplication.style()
        base = QStyleOptionViewItem(opt)
        base.features = (
            base.features & ~QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
        )
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, base, painter, widget)
        indicator = QStyleOptionViewItem(opt)
        indicator.rect = self._indicator_rect(opt)
        indicator.state = indicator.state & ~QStyle.StateFlag.State_HasFocus
        # El estilo no lee ``checkState`` al pintar el indicador: decide entre
        # marcada, desmarcada y parcial por los estados State_On/State_Off/
        # State_NoChange. Sin esta conversión, Fusion pinta siempre la misma
        # casilla (desmarcada) aunque el item esté marcado.
        indicator.state = indicator.state & ~(
            QStyle.StateFlag.State_On
            | QStyle.StateFlag.State_Off
            | QStyle.StateFlag.State_NoChange
        )
        if opt.checkState == Qt.CheckState.Checked:
            indicator.state |= QStyle.StateFlag.State_On
        elif opt.checkState == Qt.CheckState.PartiallyChecked:
            indicator.state |= QStyle.StateFlag.State_NoChange
        else:
            indicator.state |= QStyle.StateFlag.State_Off
        style.drawPrimitive(
            QStyle.PrimitiveElement.PE_IndicatorItemViewItemCheck,
            indicator, painter, widget,
        )

    def editorEvent(self, event, model, option, index) -> bool:
        """Activa la casilla con el ratón donde se pinta y con Espacio.

        El clic se acepta dentro del indicador centrado (más un margen mínimo
        para su borde), no en la zona invisible de la izquierda donde el estilo
        nativo lo colocaría. Fuera de la casilla, el evento sigue su curso y la
        selección de la fila no cambia.
        """
        if event.type() in (QEvent.Type.MouseButtonRelease,
                            QEvent.Type.MouseButtonDblClick):
            if event.button() != Qt.MouseButton.LeftButton:
                return False
            target = self._indicator_rect(option).adjusted(
                -self.HIT_MARGIN, -self.HIT_MARGIN,
                self.HIT_MARGIN, self.HIT_MARGIN,
            )
            if not target.contains(event.position().toPoint()):
                return False
            return self._toggle(model, option, index)
        # La barra espaciadora la resuelve la implementación base (comprueba
        # que el item sea marcable y esté habilitado).
        return super().editorEvent(event, model, option, index)

    @staticmethod
    def _toggle(model, option, index) -> bool:
        flags = model.flags(index)
        if (not (flags & Qt.ItemFlag.ItemIsUserCheckable)
                or not (flags & Qt.ItemFlag.ItemIsEnabled)
                or not (option.state & QStyle.StateFlag.State_Enabled)):
            return False
        value = model.data(index, Qt.ItemDataRole.CheckStateRole)
        if value is None:
            return False
        state = Qt.CheckState(value)
        new_state = (Qt.CheckState.Unchecked if state == Qt.CheckState.Checked
                     else Qt.CheckState.Checked)
        model.setData(index, new_state, Qt.ItemDataRole.CheckStateRole)
        return True


class IncludeSortItem(QTableWidgetItem):
    """Item de «Incluir» que ordena por estado y no por su texto vacío.

    La celda no muestra texto (solo la casilla), así que el criterio nativo
    comparaba dos cadenas vacías y la columna no ordenaba nada. Con este item,
    ascendente deja primero las filas sin marcar y descendente las marcadas.
    """

    def __lt__(self, other) -> bool:
        if isinstance(other, QTableWidgetItem) and self.column() == 7 and other.column() == 7:
            return self.checkState().value < other.checkState().value
        return super().__lt__(other)


_ORDER_ROLE = Qt.ItemDataRole.UserRole + 1
# Servidor de la fila dibujada. La identidad de una revisión es la pareja
# (servidor, ruta): una misma ruta puede existir en varios servidores y ninguna
# acción diferida debe alcanzar a la fila de otro servidor.
_SERVER_ROLE = Qt.ItemDataRole.UserRole + 2


class OrderSortItem(QTableWidgetItem):
    """Número de incorporación que ordena como entero, no como texto.

    Con el texto por defecto, «10» quedaría antes que «9». El valor numérico
    vive en un rol propio y la identidad del registro sigue en ``UserRole``,
    que ``_render`` asigna a todas las columnas de la fila.
    """

    def __init__(self, order: int) -> None:
        super().__init__(str(order))
        self.setData(_ORDER_ROLE, order)
        self.setTextAlignment(Qt.AlignmentFlag.AlignRight
                              | Qt.AlignmentFlag.AlignVCenter)

    def __lt__(self, other) -> bool:
        if isinstance(other, QTableWidgetItem):
            left = self.data(_ORDER_ROLE)
            right = other.data(_ORDER_ROLE)
            if isinstance(left, int) and isinstance(right, int):
                return left < right
        return super().__lt__(other)


def _parse_sent_at(value: str) -> datetime | None:
    """Instante UTC del historial; ``None`` si no se puede interpretar."""
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)

_CATALOG_TITLE_TOKEN = re.compile(r"[a-z0-9]+")
_FINAL_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})[)\]]?\s*$")
_BRACKETED_YEAR = re.compile(r"[\(\[]\s*(?:19|20)\d{2}\s*[\)\]]\s*$")


def _catalog_title_key(value: str) -> str:
    """Reduce variantes tipográficas sin perder las palabras del título."""
    decomposed = unicodedata.normalize("NFKD", value).casefold()
    without_accents = "".join(char for char in decomposed if not unicodedata.combining(char))
    tokens = _CATALOG_TITLE_TOKEN.findall(without_accents)
    if len(tokens) > 1 and _BRACKETED_YEAR.search(value):
        tokens.pop()
    return "".join(tokens)


def _catalog_features(title: str):
    year = _FINAL_YEAR.search(title)
    return (_catalog_title_key(title), year.group(1) if year else None,
            bool(_BRACKETED_YEAR.search(title)))


def _catalog_title_score(left: str, right: str, *, features=_catalog_features, matchers=None) -> float:
    """Puntúa títulos tras normalizar acentos, separadores y año final."""
    normalized_left, left_year, left_explicit = features(left)
    normalized_right, right_year, right_explicit = features(right)
    if left_explicit and right_explicit and left_year and right_year and left_year != right_year:
        return 0.0
    if left_year and right_year and left_year == right_year:
        if left_explicit and not right_explicit:
            normalized_right = normalized_right[:-4]
        elif right_explicit and not left_explicit:
            normalized_left = normalized_left[:-4]
    elif left_explicit and not right_explicit and left_year and right_year:
        if normalized_left != normalized_right:
            return 0.0
    elif right_explicit and not left_explicit:
        # No borrar el año explícito de la propuesta al adoptar un registro
        # sin año. Un título numérico completo (Blade Runner 2049) es excepción.
        if not left_year or normalized_left != normalized_right:
            return 0.0
    if not normalized_left or not normalized_right:
        return 0.0
    if matchers is None:
        return SequenceMatcher(None, normalized_left, normalized_right).ratio()
    # La propuesta es siempre la segunda secuencia. Solo cambia si al
    # comparar con un año explícito se excluyen sus cuatro cifras finales.
    if normalized_right not in matchers:
        matchers[normalized_right] = SequenceMatcher(None, "", normalized_right)
    matcher = matchers[normalized_right]
    matcher.set_seq1(normalized_left)
    # Ambas cotas son superiores a la similitud real. Por debajo de 0,86
    # no se alcanza 0,90 ni se disputa el margen de 0,04 del segundo puesto.
    if matcher.real_quick_ratio() < 0.86 or matcher.quick_ratio() < 0.86:
        return 0.0
    return matcher.ratio()


def _best_catalog_match(
    records: list[LocalRecord], proposal: Proposal, server: str, *, features=_catalog_features,
) -> LocalRecord | None:
    """Elige una única coincidencia sólida, usando el tipo cuando se conoce."""
    seen = set()
    matchers = {}
    best = None
    first = second = 0.0
    for record in records:
        if record.server != server or record.source == proposal.source:
            continue
        if proposal.kind != "Sin determinar" and record.kind != proposal.kind:
            continue
        # Las temporadas del mismo título no compiten entre sí.
        key = record.kind, record.title
        if key in seen:
            continue
        seen.add(key)
        score = _catalog_title_score(record.title, proposal.title,
                                     features=features, matchers=matchers)
        if score > first:
            best, first, second = record, score, first
        elif score > second:
            second = score
    return best if first >= 0.90 and first - second >= 0.04 else None


def _valid_destination(value: str) -> bool:
    return not value or (not any(ord(char) < 32 or ord(char) == 127 for char in value) and (
        value.startswith("/") or PureWindowsPath(value).is_absolute()
    ))


def _server_label(server: str) -> str:
    """Nombre legible del servidor; la cadena vacía es «sin servidor»."""
    return f"«{server}»" if server else "sin servidor"


def _server_counts(records: list[LocalRecord]) -> list[tuple[str, int]]:
    """Cuenta revisiones por servidor conservando el orden de aparición."""
    counts: dict[str, int] = {}
    for record in records:
        counts[record.server] = counts.get(record.server, 0) + 1
    return list(counts.items())


def _quoted_names(records: list[LocalRecord], limit: int = 3) -> str:
    """Nombres de archivo entre comillas; resume una lista larga sin rutas."""
    names = [f"«{Path(record.source).name}»" for record in records]
    if len(names) > limit:
        return f"{', '.join(names[:limit])} y {len(names) - limit} más"
    return ", ".join(names)


# Extensiones habituales de un torrent de un solo archivo. qBittorrent da el
# nombre del torrent, no una ruta; la extensión no forma parte del título.
_MEDIA_SUFFIXES = frozenset(
    {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".mpg", ".mpeg", ".ts", ".webm"}
)


def _remote_save_path(value: object, roots=()) -> str:
    """``save_path`` remoto utilizable: absoluto, sin controles y dentro de una raíz.

    Solo se confía en una ruta del servidor si pertenece a alguna de las raíces
    compatibles configuradas para el tipo revisado. Sin raíces no hay forma de
    demostrar esa pertenencia y la ruta se descarta. Un componente ``..`` se
    rechaza siempre, aunque al normalizarlo quedara dentro de la raíz, para no
    aceptar rutas ambiguas ni dependientes del directorio de trabajo del
    servidor.
    """
    if not isinstance(value, str) or any(ord(char) < 32 or ord(char) == 127 for char in value):
        return ""
    destination = value.strip()
    if not destination or not _valid_destination(destination):
        return ""
    if _has_parent_reference(destination):
        return ""
    if not any(isinstance(root, str) and _path_within(root, destination) for root in roots):
        return ""
    return destination


def _remote_metadata(torrent: dict) -> tuple[str, str, int | None] | None:
    """Tipo, título y temporada que declara el nombre de un torrent remoto.

    Se clasifica con las mismas reglas que un ``.torrent`` local. El sufijo
    ``.torrent`` evita que ``Path.stem`` recorte un token del título
    (``The.100``); las extensiones de vídeo conocidas se retiran antes.
    Devuelve ``None`` si el nombre no permite extraer un título.
    """
    name = torrent.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    name = name.strip()
    suffix = Path(name).suffix.casefold()
    if suffix in _MEDIA_SUFFIXES:
        name = name[: -len(suffix)]
    proposal = classify(name + ".torrent")
    if not proposal.title:
        return None
    return proposal.kind, proposal.title, proposal.season


def _remote_candidates(torrents):
    for torrent in torrents or ():
        if isinstance(torrent, dict) and not is_moving(torrent):
            metadata = _remote_metadata(torrent)
            if metadata is not None:
                yield torrent, metadata


class RemoteTitleIndex:
    """Conserva el orden remoto para desempatar igual que en una edición suelta."""

    def __init__(self, torrents):
        self._buckets = {}
        for torrent, metadata in _remote_candidates(torrents):
            for key in _candidate_keys(metadata[1]):
                self._buckets.setdefault(key, []).append((torrent, metadata))

    def candidates(self, title):
        return self._buckets.get(_title_key(title), ())


def _remote_destination(
    torrents: list[dict] | RemoteTitleIndex | None, kind: str, title: str, season: int | None,
    roots=(),
) -> DestinationProposal | None:
    """Destino propuesto por los torrents remotos de la última consulta.

    Información usada: ``save_path`` y ``name`` de cada torrent devuelto por el
    servidor activo. El nombre se clasifica igual que un archivo local para
    compararlo por tipo, título y temporada; el hash no interviene aquí, de modo
    que una coincidencia de título es evidencia, nunca prueba de identidad. El
    ``save_path`` debe ser absoluto, sin caracteres de control ni ``..`` y debe
    estar dentro de una raíz compatible del servidor; se conserva tal cual
    —sin añadir el título ni normalizar separadores— porque es la carpeta donde
    el servidor ya guarda esos torrents. Sin raíces configuradas no se confía
    en ninguna ruta remota.

    En series se prefiere el torrent de la misma temporada; los de otra
    temporada solo cuentan si no hay ninguno de la revisada y en ese caso la
    confianza es siempre ``baja``. Si las coincidencias preferidas declaran
    rutas distintas, se elige la primera en el orden recibido y la confianza es
    ``baja``. Devuelve ``None`` cuando ningún torrent remoto aporta a la vez una
    ruta válida y un título compatible.

    Límites: solo se lee la lista ya consultada (sin red y sin modificar el
    servidor); esa lista pertenece al servidor activo y se descarta al cambiar
    de servidor. El título remoto puede no declarar tipo o temporada: entonces
    no se descarta por tipo y no compite por la preferencia de temporada.
    """
    if not torrents or not title or not roots:
        return None
    if kind == "Sin determinar":
        compatible = [directory.path for directory in roots
                      if getattr(directory, "path", "")]
    else:
        compatible = [directory.path for directory in _kind_directories(kind, roots)
                      if getattr(directory, "path", "")]
    if not compatible:
        return None
    same_season: list[str] = []
    fallback: list[str] = []
    other_season = False
    candidates = (torrents.candidates(title) if isinstance(torrents, RemoteTitleIndex)
                  else _remote_candidates(torrents))
    for torrent, metadata in candidates:
        destination = _remote_save_path(torrent.get("save_path"), compatible)
        if not destination:
            continue
        remote_kind, remote_title, remote_season = metadata
        if kind != "Sin determinar" and remote_kind != "Sin determinar" and remote_kind != kind:
            continue
        if not _file_title_matches(title, remote_title):
            continue
        if kind == "Serie" and season is not None:
            if remote_season == season:
                same_season.append(destination)
            else:
                fallback.append(destination)
                other_season = other_season or remote_season is not None
        else:
            fallback.append(destination)
    preferred = same_season or fallback
    if not preferred:
        return None
    distinct = list(dict.fromkeys(preferred))
    if not same_season and other_season:
        # Una temporada distinta solo ubica el título de forma aproximada.
        return DestinationProposal(distinct[0], "baja")
    return DestinationProposal(distinct[0], "alta" if len(distinct) == 1 else "baja")


class _ComboCell(QWidget):
    """La tabla puede destruir la celda sin destruir un combo ya extraído."""

    def __init__(self, combo: QComboBox, parent: QWidget) -> None:
        super().__init__(parent)
        self.combo = combo
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(combo)
        combo.show()
        self.setFocusProxy(combo)


class _ReviewTable(QTableWidget):
    """Mantiene la API de combos, pero Qt es dueño de sus contenedores.

    removeCellWidget programa deleteLater sobre el widget de celda incluso
    si después se cambia su padre. Envolver el combo permite sacarlo ANTES
    de retirar la celda, sin cancelar eventos internos ni reutilizar objetos
    pendientes de destrucción.
    """

    def setCellWidget(self, row: int, column: int, widget: QWidget) -> None:
        super().setCellWidget(
            row, column,
            _ComboCell(widget, self.viewport()) if isinstance(widget, QComboBox) else widget,
        )

    def cellWidget(self, row: int, column: int) -> QWidget | None:
        cell = super().cellWidget(row, column)
        return cell.combo if isinstance(cell, _ComboCell) else cell

    def take_combo(self, row: int, column: int, owner: QWidget) -> QComboBox:
        cell = super().cellWidget(row, column)
        assert isinstance(cell, _ComboCell)
        combo = cell.combo
        combo.setParent(owner)
        combo.hide()
        self.removeCellWidget(row, column)
        return combo


class LocalReviewPanel(QGroupBox):
    def __init__(self, settings, directories, dir_cache, catalog_path=None, server=None,
                 browser_opener=None, send_callback=None, restore_locked=False,
                 force_start=False) -> None:
        super().__init__()
        # La sección ya no muestra rótulo visible: el título ocupaba una fila
        # entera y la barra de acciones identifica el área. El nombre se
        # conserva para lectores de pantalla.
        self.setFlat(True)
        self.setAccessibleName("Archivos locales")
        self._directories = directories
        self._dir_cache = dir_cache
        self._server = server if server is not None else (lambda: "")
        self._browser_opener = browser_opener
        self._send_callback = send_callback
        self._rendering = False
        self._warning_snapshot = None
        self._local_matches = MatchIndex()
        self._remote_matches = MatchIndex()
        self._warning_text: dict[tuple[str, str], str] = {}
        self._row_signatures: dict[tuple[str, str], tuple] = {}
        # Desplegables desprendidos de filas filtradas, listos para reaparecer
        # sin reconstruir el widget (y sin perder sus señales ya conectadas).
        self._combo_cache: dict[tuple[str, str], tuple[QComboBox, QComboBox]] = {}
        self._destination_models: dict[str, QStringListModel] = {}
        self._detected_paths = {}
        self._last_save_error: str | None = None
        # Una restauración preparada sustituirá el catálogo al arrancar.
        # Mientras esté pendiente, esta sesión no debe escribir en él: los
        # cambios se perderían o se mezclarían con la copia restaurada.
        self._restore_locked = bool(restore_locked)
        self._catalog_error = ""
        self._records: list[LocalRecord] = []
        self._remote_torrents: list[dict] | None = None
        # Solo una respuesta completa y dentro del límite puede demostrar
        # presencia o ausencia. El historial de envíos es independiente.
        self._remote_checked = False
        self._remote_server = ""
        self._sends: list[SendRecord] = []
        self._send_indexes: dict[str, IdentityIndex] = {}
        self._remote_snapshot = RemoteSnapshot(None)
        self._moving = MovingContent(None)
        # Identidades enviadas con éxito después de la última fotografía remota
        # fiable. Ninguna de esas identidades puede calificarse de presente ni
        # de ausente con una lista anterior al envío.
        self._sent_since_snapshot: list[tuple[str, str | None, str | None]] = []
        # Envíos aceptados cuyo historial no se pudo escribir. Bloquean en esta
        # sesión para no reenviarlos, pero no se presentan como auditados.
        self._unrecorded_sends: list[tuple[str, str | None, str | None]] = []
        self._catalog = None
        layout = QVBoxLayout(self)
        self.add_button = QPushButton("Añadir archivos .torrent")
        self.add_button.setAccessibleName("Añadir archivos .torrent")
        self.add_button.clicked.connect(self.choose_files)
        self.remove_button = QPushButton("Eliminar seleccionados")
        self.remove_button.setAccessibleName("Eliminar los archivos seleccionados")
        self.remove_button.clicked.connect(self.remove_selected)
        self.send_button = QPushButton("Enviar a qBitTorrent")
        self.send_button.setAccessibleName("Enviar los archivos seleccionados a qBitTorrent")
        self.send_button.setStyleSheet(SEND_BUTTON_QSS)
        self.send_button.clicked.connect(self._request_send)
        self.force_start_check = QCheckBox("Forzar inicio (F)")
        self.force_start_check.setAccessibleName("Forzar inicio de los torrents enviados")
        self.force_start_check.setChecked(bool(force_start))
        self.force_start_check.setToolTip(
            "Intenta añadir los torrents nuevos en marcha forzada cuando el "
            "servidor lo permite: ignoran la cola y los "
            "límites de ratio y de tiempo de siembra, así que pueden compartir "
            "indefinidamente; no ignoran los límites de velocidad. No cambia los "
            "torrents ya existentes en el servidor. Requiere qBitTorrent 5.1 o "
            "superior (Web API 2.11.4); si no lo permite, se añade normalmente y se avisa."
        )
        # Barra única de acciones: añadir y eliminar a la izquierda; el hueco
        # flexible deja a la derecha las acciones del servidor y el envío, que
        # la ventana principal añade a esta misma fila. Así el panel sirve
        # igual suelto (pruebas, herramientas) que dentro de la ventana.
        self.actions_frame = QFrame()
        self.actions_frame.setObjectName("actionsBar")
        self.actions_frame.setStyleSheet(ACTIONS_BAR_QSS)
        self.button_row = QHBoxLayout(self.actions_frame)
        self.button_row.setContentsMargins(8, 6, 8, 6)
        self.button_row.setSpacing(8)
        self.button_row.addWidget(self.add_button)
        self.button_row.addWidget(self.remove_button)
        self.button_row.addStretch(1)
        self.button_row.addWidget(self.send_button)
        self.button_row.addWidget(self.force_start_check)
        layout.addWidget(self.actions_frame)

        # Tras la barra: búsqueda primero y, a su derecha, filtros con huecos
        # iguales.
        self._build_filters()
        self.search_label = QLabel("Buscar:")
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Nombre del archivo .torrent o ruta de destino")
        self.search_edit.setAccessibleName("Buscar por nombre de archivo o ruta de destino")
        self.search_edit.textChanged.connect(self._on_filters_changed)
        self.search_clear_button = QPushButton("Limpiar")
        self.search_clear_button.setAccessibleName("Limpiar búsqueda")
        self.search_clear_button.clicked.connect(self.search_edit.clear)
        self.search_row = QHBoxLayout()
        self.search_row.addWidget(self.search_label)
        self.search_row.addWidget(self.search_edit, 4)
        self.search_row.addWidget(self.search_clear_button)
        self.search_row.addWidget(self.status_filter)
        self.search_row.addWidget(self.type_filter)
        self.search_row.addWidget(self.date_filter)
        layout.addLayout(self.search_row)

        # Después, contador y mensajes informativos, sobre la tabla.
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        info_row = QHBoxLayout()
        self.info_row = info_row
        info_row.addWidget(self.count_label)
        info_row.addWidget(self.status_label, 1)
        layout.addLayout(info_row)
        self.table = _ReviewTable(0, 10)
        # Propietario oculto, no registrado como celda: retirar una fila no
        # programa la destrucción de los combos que ya se movieron aquí.
        self._combo_holder = QWidget(self.table.viewport())
        self._combo_holder.hide()
        self.table.setHorizontalHeaderLabels(
            ["Archivo", "Tipo", "Título", "Temporada", "Confianza", "Destino",
             "Estado", "Incluir", "Avisos", "Nº"]
        )
        # La numeración ordenable sustituye a la cabecera vertical de Qt.
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().moveSection(9, 0)
        # «Orden» es numérico y solo de vista: permite recuperar el orden de
        # incorporación después de ordenar por otra columna. El número no se
        # guarda en el registro ni se deduce del texto de la celda.
        self.table.setColumnWidth(9, 70)
        order_header = self.table.horizontalHeaderItem(9)
        if order_header is not None:
            order_header.setToolTip(
                "Orden de incorporación en el catálogo: 1 = primero añadido."
            )
        confidence_header = self.table.horizontalHeaderItem(4)
        if confidence_header is not None:
            confidence_header.setToolTip(
                "Confianza del destino: Alta, Media o Baja."
            )
        # La casilla de «Incluir» se dibuja centrada sin sustituir el item: el
        # estado sigue viajando con el registro al ordenar la tabla.
        self.table.setItemDelegateForColumn(7, CenteredCheckDelegate(self.table))
        # Filas compactas: el texto de «Avisos» no debe inflar la altura; el
        # detalle completo sigue disponible en el tooltip.
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked | QAbstractItemView.EditTrigger.EditKeyPressed
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.itemChanged.connect(self._item_changed)
        self.table.cellDoubleClicked.connect(self._on_row_double_clicked)
        # Mantener la selección visible sin foco sin QSS heredado: reparentar
        # cientos de combos bajo QSS invalida repetidamente el árbol de estilos.
        palette = self.table.palette()
        for role in (QPalette.ColorRole.Highlight, QPalette.ColorRole.HighlightedText):
            palette.setColor(QPalette.ColorGroup.Inactive, role,
                             palette.color(QPalette.ColorGroup.Active, role))
        self.table.setPalette(palette)
        self.table.setSortingEnabled(True)
        self.table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        layout.addWidget(self.table)
        if catalog_path is None:
            catalog_path = (Path(settings.fileName()).with_suffix(".sqlite3")
                            if hasattr(settings, "fileName") else ":memory:")
        # El registro vive junto al catálogo. Si el catálogo es en memoria no
        # hay archivo que consultar; el visor se ofrece desde la configuración
        # de la ventana para que siga disponible en modo sin conexión.
        self.import_log_path = import_log_path_for(settings, catalog_path)
        self._import_log = ImportLog(self.import_log_path)
        try:
            self._catalog = Catalog(catalog_path)
            self._records = self._catalog.list_records()
        except (CatalogError, OSError) as exc:
            if self._catalog is not None:
                self._catalog.close()
                self._catalog = None
            self.add_button.setEnabled(False)
            self.send_button.setEnabled(False)
            self._catalog_error = f"No se pudo abrir el catálogo. No se sobrescribe: {exc}"
            self._error(self._catalog_error)
        else:
            self.status_label.setToolTip(
                f"Catálogo: {catalog_path}\nRegistro: {self.import_log_path or 'no disponible'}"
            )
            self._reload_sends()
            self._summary()
            self._verify_sources()
            self._reconcile_locks()
        self._render()
        if self._restore_locked:
            # Deshabilita los controles ya en el primer dibujo: la ventana puede
            # abrirse con una solicitud pendiente de otra sesión.
            self.set_restore_locked(True)

    def _verify_sources(self) -> None:
        updates = []
        for record in list(self._records):
            try:
                identity = read_torrent(record.source)
            except TorrentError as exc:
                error = str(exc)
            else:
                error = ("El archivo ha cambiado; vuelva a añadirlo para revisar su nueva identidad."
                         if (identity.info_hash_v1, identity.info_hash_v2)
                         != (record.info_hash_v1, record.info_hash_v2) else "")
            updated = replace(record, error=error, included=False if error else record.included)
            if updated != record:
                updates.append(updated)
        if not updates or self._catalog is None:
            return
        try:
            with self._catalog.batch():
                for updated in updates:
                    if not self._save(updated):
                        break
        except CatalogError as exc:
            self._records = []
            self._reload_records()
            self._reject(str(exc))

    # --- filtros de solo vista ------------------------------------------

    def _build_filters(self) -> None:
        """Construye los filtros compactos, repartidos uniformemente en su fila.

        No consultan ni cambian el catálogo: solo deciden qué filas se dibujan.
        Los desplegables usan el ancho de sus opciones; los espacios elásticos
        del contenedor reparten el hueco disponible por igual entre ellos.
        """

        def build(items, base_tooltip, accessible_name):
            combo = QComboBox()
            combo.addItems(items)
            combo.setToolTip(base_tooltip)
            combo.setAccessibleName(accessible_name)
            # Ancho según las opciones reales (ya breves) y no un mínimo fijo
            # grande: la fila completa cabe en la ventana y aún puede
            # encogerse hasta 70 px.
            combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToContents
            )
            combo.setMinimumWidth(70)
            combo.setSizePolicy(QSizePolicy.Policy.Preferred,
                                QSizePolicy.Policy.Fixed)
            return combo, base_tooltip

        self.status_filter, status_tip = build(
            STATUS_FILTERS,
            "Estado: muestra solo las revisiones con el estado indicado.",
            "Filtrar por estado",
        )
        self.type_filter, type_tip = build(
            TYPE_FILTERS,
            "Tipo: filtra por la columna Tipo de la revisión.",
            "Filtrar por tipo",
        )
        other = TYPE_FILTERS.index(TYPE_FILTER_OTHER)
        self.type_filter.setItemData(
            other, "Incluye también las revisiones «Sin determinar».",
            Qt.ItemDataRole.ToolTipRole,
        )
        # El filtro usa nombres breves; el tooltip aclara el estado exacto que
        # representa cada opción ambigua.
        for option, full in (
            (STATUS_FILTER_PRESENT, PRESENT),
            (STATUS_FILTER_SENT_UNCHECKED, f"Enviado · {UNCHECKED}"),
        ):
            self.status_filter.setItemData(
                STATUS_FILTERS.index(option), full, Qt.ItemDataRole.ToolTipRole,
            )
        self.date_filter, date_tip = build(
            DATE_FILTERS,
            "Fecha: último envío correcto de la misma identidad en este "
            "servidor, por días naturales en la zona local.",
            "Filtrar por fecha del último envío",
        )
        self._filter_tips = {
            self.status_filter: status_tip,
            self.type_filter: type_tip,
            self.date_filter: date_tip,
        }
        self.count_label = QLabel()
        self.count_label.setTextFormat(Qt.TextFormat.PlainText)
        self.count_label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        for combo in (self.status_filter, self.type_filter, self.date_filter):
            self._refresh_filter_tooltip(combo)
            combo.currentIndexChanged.connect(self._on_filters_changed)

    def _refresh_filter_tooltip(self, combo) -> None:
        """Añade al tooltip el texto completo de la opción activa.

        El ancho compacto recorta la opción larga; el tooltip evita que la
        selección quede ambigua.
        """
        base = self._filter_tips.get(combo, "")
        combo.setToolTip(f"{base} Seleccionado: {combo.currentText()}")

    def _on_filters_changed(self, _index: int = 0) -> None:
        sender = self.sender()
        if isinstance(sender, QComboBox):
            self._refresh_filter_tooltip(sender)
        self._render()

    def _last_successful_send(
        self, record: LocalRecord,
    ) -> tuple[SendRecord, datetime] | None:
        """Envío correcto más reciente de la misma identidad en su servidor.

        Solo cuenta ``result == "ok"``. Un intento fallido, un envío sin
        historial o el de otro servidor no aportan fecha. La fecha se toma del
        campo ``sent_at`` (UTC) y se devuelve también como instante UTC.
        """
        latest: tuple[SendRecord, datetime] | None = None
        for send in self._matching_sends(record.info_hash_v1, record.info_hash_v2, record.server):
            sent_at = _parse_sent_at(send.sent_at)
            if sent_at is None:
                continue
            if latest is None or sent_at > latest[1]:
                latest = (send, sent_at)
        return latest

    def _date_filter_start(self, days: int) -> date:
        """Primer día natural local incluido en «últimos N días»."""
        today = datetime.now().astimezone().date()
        return today - timedelta(days=days - 1)

    def _matches_status_filter(self, record: LocalRecord) -> bool:
        option = self.status_filter.currentText()
        if option == STATUS_FILTER_ALL:
            return True
        status = self._status_value(record)
        if option == STATUS_FILTER_PENDING:
            return status == PENDING
        if option == STATUS_FILTER_SENT_PRESENT:
            return status == SENT_PRESENT
        if option == STATUS_FILTER_SENT_ABSENT:
            return status == SENT_ABSENT
        if option == STATUS_FILTER_SENT_UNCHECKED:
            return status == UNCHECKED
        if option == STATUS_FILTER_SENT_ALL:
            return self._is_sent(record)
        if option == STATUS_FILTER_PRESENT:
            return status == PRESENT
        return True

    def _matches_type_filter(self, record: LocalRecord) -> bool:
        option = self.type_filter.currentText()
        if option == TYPE_FILTER_ALL:
            return True
        return record.kind in _TYPE_FILTER_KINDS.get(option, set())

    def _matches_date_filter(self, record: LocalRecord) -> bool:
        days = DATE_FILTER_DAYS.get(self.date_filter.currentText())
        if days is None:
            return True
        send = self._last_successful_send(record)
        if send is None:
            return False
        # La fecha guardada está en UTC; el día se interpreta en hora local y
        # el intervalo incluye ambos extremos (hoy cuenta como día 1).
        return send[1].astimezone().date() >= self._date_filter_start(days)

    def _matches_filters(self, record: LocalRecord) -> bool:
        search = self.search_edit.text().strip().casefold()
        return (
            self._matches_status_filter(record)
            and self._matches_type_filter(record)
            and self._matches_date_filter(record)
            and (
                search in Path(record.source).name.casefold()
                or search in record.destination.casefold()
            )
        )

    def _filtered_records(self) -> list[LocalRecord]:
        """Revisiones del servidor activo que cumplen los tres filtros."""
        return [record for record in self._visible_records()
                if self._matches_filters(record)]

    def included_outside_filters(self, records: list[LocalRecord]) -> int:
        """Cuántas de ``records`` no cumplen los filtros actuales.

        Sirve para que la confirmación de envío diga expresamente cuántas
        filas marcadas quedan fuera de la vista; nunca se omiten en silencio.
        """
        visible = {record.source for record in self._filtered_records()}
        return sum(1 for record in records if record.source not in visible)

    # --- estado e identidad ---------------------------------------------

    def _reload_sends(self) -> bool:
        """Recarga el historial para no depender de una copia obsoleta.

        El catálogo es la única fuente de verdad de los envíos correctos. Se
        vuelve a leer al abrir, al refrescar, tras cada envío y al llegar una
        consulta remota, de modo que dos ventanas sobre la misma base no se
        pisen con estados en memoria.

        Devuelve ``False`` si la lectura falló: entonces no se puede confirmar
        que un envío siga bloqueado y las decisiones de envío deben fallar
        cerradas.
        """
        if self._catalog is None:
            self._sends = []
            self._send_indexes = {}
            return True
        try:
            sends = self._catalog.list_sends()
            if sends != self._sends:
                self._sends = sends
                grouped: dict[str, list] = {}
                for send in sends:
                    if send.result == "ok":
                        grouped.setdefault(send.server, []).append(
                            (send.info_hash_v1, send.info_hash_v2, send)
                        )
                self._send_indexes = {
                    server: IdentityIndex(entries) for server, entries in grouped.items()
                }
        except CatalogError as exc:
            # No se vacía la copia anterior: un fallo transitorio de lectura no
            # debe desbloquear un envío ya auditado.
            self._last_save_error = (
                f"No se pudo leer el historial de envíos; no se afirma ningún "
                f"estado de envío nuevo. {exc}"
            )
            self._error(self._last_save_error)
            return False
        return True

    def _reload_records(self) -> bool:
        """Relee el catálogo antes de editar para no guardar copias obsoletas.

        Otra ventana puede haber cambiado un destino o un título, o haber
        quitado la fila. Editar sobre la copia en memoria revertiría esos
        cambios; se parte siempre del último valor persistido. Devuelve
        ``False`` si la lectura falla: entonces no se edita nada.
        """
        if self._catalog is None:
            self._records = []
            return True
        try:
            self._records = self._catalog.list_records()
        except CatalogError as exc:
            self._last_save_error = (
                f"No se pudo leer el catálogo; no se edita sobre datos "
                f"posiblemente obsoletos. {exc}"
            )
            self._error(self._last_save_error)
            return False
        return True

    @staticmethod
    def _identity_in(
        entries: list[tuple[str, str | None, str | None]],
        server: str, info_hash_v1: str | None, info_hash_v2: str | None,
    ) -> bool:
        return any(
            entry_server == server
            and identities_match(info_hash_v1, info_hash_v2, v1, v2)
            for entry_server, v1, v2 in entries
        )

    def _sent_identity(self, record: LocalRecord) -> SendRecord | None:
        """Envío correcto al mismo servidor con identidad completa coincidente."""
        sends = self._matching_sends(record.info_hash_v1, record.info_hash_v2, record.server)
        return sends[0] if sends else None

    def _matching_sends(self, v1, v2, server: str) -> list[SendRecord]:
        index = self._send_indexes.get(server)
        return index.matching(v1, v2) if index is not None else []

    def _has_sent_identity(
        self, info_hash_v1: str | None, info_hash_v2: str | None, server: str,
    ) -> bool:
        """Variante por identidad para comprobaciones sin un registro completo."""
        return bool(self._matching_sends(info_hash_v1, info_hash_v2, server))

    def _is_sent(self, record: LocalRecord) -> bool:
        if self._sent_identity(record) is not None:
            return True
        return self._identity_in(
            self._unrecorded_sends, record.server,
            record.info_hash_v1, record.info_hash_v2,
        )

    def _remote_present(self, record: LocalRecord) -> bool | None:
        """Presencia remota: True/False solo con consulta fiable; None si no.

        ``False`` es una ausencia demostrada, nunca una consulta fallida. Un
        envío aceptado desde la última fotografía remota invalida esa foto para
        su identidad: el POST no prueba la identidad resultante y la lista es
        anterior al cambio. Una identidad local incompleta tampoco permite
        demostrar ausencia.
        """
        if self._identity_in(
            self._sent_since_snapshot, record.server,
            record.info_hash_v1, record.info_hash_v2,
        ):
            return None
        if self._remote_checked:
            if self._remote_server != record.server:
                return None
            if not complete_hashes(record.info_hash_v1, record.info_hash_v2):
                return None
            present = self._remote_snapshot.has_identity(
                record.info_hash_v1, record.info_hash_v2
            )
            if present:
                return True
            # Un hash genérico de 40 caracteres puede ser un v2 truncado del
            # torrent buscado. Si coincide con su v1 o con el prefijo de su v2,
            # la foto no demuestra la ausencia.
            if self._remote_snapshot.may_be_identity(
                record.info_hash_v1, record.info_hash_v2
            ):
                return None
            # Una entrada remota sin hash completo no puede descartarse como
            # el torrent buscado: la lista no demuestra su ausencia.
            if not self._remote_snapshot.complete:
                return None
            return False
        return None

    def _status_value(self, record: LocalRecord) -> str:
        """Estado canónico, sin los matices que añade la presentación.

        Los filtros comparan este valor: una fila enviada sin historial se
        muestra como «Enviado · presente (no registrado)», pero su estado
        canónico sigue siendo «Enviado · presente» y debe coincidir con ese
        filtro.
        """
        return status_for(self._is_sent(record), self._remote_present(record))

    def status(self, record: LocalRecord) -> str:
        """Estado visible de una revisión del servidor activo."""
        return self._status_value(record)

    def _destination_locked(self, record: LocalRecord) -> bool:
        return self._is_sent(record) and self._send_locked(record)

    def _send_locked(self, record: LocalRecord) -> bool:
        """Una recuperación requiere historial y ausencia fiable en este servidor."""
        present = self._remote_present(record)
        if self._identity_in(self._unrecorded_sends, record.server,
                             record.info_hash_v1, record.info_hash_v2):
            return True
        return present is True or (self._sent_identity(record) is not None and present is not False)

    def _reconcile_locks(self) -> bool:
        """Desmarca en disco las filas que ya no pueden enviarse.

        El bloqueo no depende de la casilla: ``included_records`` vuelve a
        filtrarlo. Se parte del catálogo recién leído, no de la copia dibujada:
        otra ventana pudo cambiar el destino o quitar la fila. El desmarcado es
        un ``UPDATE`` dirigido que no reescribe otros campos ni recrea filas
        eliminadas. Devuelve ``False`` si alguna lectura o escritura falla.
        """
        if self._catalog is None:
            return True
        if not self._reload_records():
            return False
        if not any(r.included and self._send_locked(r) for r in self._visible_records()):
            return True
        try:
            with self._catalog.batch():
                if not self._reload_records():
                    return False
                for record in list(self._visible_records()):
                    if record.included and self._send_locked(record):
                        if not self._clear_included(record.source, record.server):
                            return False
        except CatalogError as exc:
            self._records = []
            self._reload_records()
            self._reject(str(exc))
            return False
        return True

    def record_send(
        self, record: LocalRecord, server: str, sent_at: str,
        result: str, message: str = "",
    ) -> None:
        """Audita un envío y refresca el estado sin esperar otra consulta.

        Un resultado correcto bloquea de inmediato el reenvío, pero no
        las correcciones de metadatos ni afirma presencia: el POST no acredita la identidad resultante ni que la
        última lista remota siga siendo válida. Un error solo se audita: no
        demuestra que el torrent esté ni deje de estar en el servidor.
        """
        if self._catalog is None:
            raise CatalogError("El catálogo está cerrado")
        if self._restore_locked:
            raise CatalogError(self._restore_locked_message())
        self._catalog.record_send(record, server, sent_at, result, message)
        if not self._reload_sends():
            raise CatalogError(
                "El envío se guardó, pero no se pudo releer el historial"
            )
        if result == "ok":
            self._sent_since_snapshot.append(
                (server, record.info_hash_v1, record.info_hash_v2)
            )
            self._reconcile_locks()
        self._render()

    def mark_send_unrecorded(self, record: LocalRecord, server: str) -> None:
        """Bloquea en esta sesión un envío aceptado que no se pudo auditar.

        No hay historial que consultar: el bloqueo es solo en memoria y debe
        informarse como fallo, nunca como envío correcto. Al reabrir, la
        ausencia de auditoría impide demostrar que ya se envió.
        """
        self._unrecorded_sends.append(
            (server, record.info_hash_v1, record.info_hash_v2)
        )
        self._sent_since_snapshot.append(
            (server, record.info_hash_v1, record.info_hash_v2)
        )
        self._reconcile_locks()
        self._render()

    def _clear_included(self, source: str, server: str) -> bool:
        """Desmarca «Incluir» de la fila (``server``, ``source``) únicamente.

        No inserta: si la fila ya no existe, no la recrea. Actualiza en memoria
        solo la copia de esa pareja, porque la misma ruta puede pertenecer a
        otro servidor con un estado independiente y no debe desmarcarse.
        """
        if self._catalog is None:
            return True
        if self._restore_locked:
            self._error(self._restore_locked_message())
            return False
        try:
            self._catalog.clear_included(source, server)
        except CatalogError as exc:
            self._last_save_error = (
                f"No se pudo desmarcar la fila; se conserva el último valor "
                f"guardado. {exc}"
            )
            self._error(self._last_save_error)
            return False
        self._records = [
            replace(record, included=False)
            if record.source == source and record.server == server else record
            for record in self._records
        ]
        return True

    def send_record(self, source: str, server: str | None = None) -> LocalRecord | None:
        """Registro vigente de (``server``, ``source``) que aún puede enviarse.

        Relee catálogo e historial para no decidir con una copia obsoleta: otra
        ventana pudo eliminar la fila, desmarcarla o cambiar su destino. Por
        defecto se usa el servidor activo; si se indica otro y ya no es el
        activo, devuelve ``None`` para no enviar una revisión aprobada a una
        instalación distinta. Una lectura fallida también devuelve ``None``
        (falla cerrado). El llamador debe enviar exactamente este registro.
        """
        target = self._server() if server is None else server
        if target != self._server():
            return None
        if not self._reload_records() or not self._reload_sends():
            return None
        record = next(
            (item for item in self._records
             if item.source == source and item.server == target),
            None,
        )
        if (
            record is None
            or not record.included
            or record.error
        ):
            return None
        if self._send_locked(record):
            return None
        return record

    def current_record(self, source: str, server: str | None = None) -> LocalRecord | None:
        """Registro persistido ahora mismo para (``server``, ``source``).

        La pareja es la identidad real: la misma ruta puede existir en varios
        servidores con títulos, destinos o estados distintos. Por defecto se
        consulta el servidor activo. No filtra por estado, para poder comparar
        con la copia que el usuario aprobó. Una lectura fallida devuelve
        ``None`` (falla cerrado).
        """
        target = self._server() if server is None else server
        if not self._reload_records():
            return None
        return next(
            (item for item in self._records
             if item.source == source and item.server == target),
            None,
        )

    def send_blocked(self, source: str, server: str | None = None) -> bool:
        """Indica si un origen ya no debe enviarse (falla cerrado sin historial)."""
        return self.send_record(source, server) is None

    def set_remote_unreliable(self) -> None:
        """Marca la última consulta como no fiable, sin inventar ausencia.

        La lista anterior puede conservarse para proponer destinos, pero ni
        sus coincidencias ni sus ausencias se usan para el estado. Los envíos
        confirmados en esta sesión tampoco sustituyen a la consulta fallida:
        el estado vuelve a «Sin comprobar» hasta una respuesta completa.
        """
        self._remote_checked = False
        self._detected_paths.clear()
        self._reconcile_locks()
        self._sent_since_snapshot.clear()
        self._render()

    def _visible_records(self) -> list[LocalRecord]:
        """Registros del servidor activo; los de otros servidores se ocultan."""
        server = self._server()
        return [record for record in self._records if record.server == server]

    def included_records(self) -> list[LocalRecord]:
        """Revisiones marcadas Incluir, sin error y que aún pueden enviarse.

        Otra ventana puede haber enviado, desmarcado o eliminado la fila
        mientras esta mantenía su copia en memoria: catálogo e historial se
        releen justo antes de decidir un envío. Si alguna lectura falla no se
        envía nada: no se puede descartar un duplicado ni una fila retirada.
        """
        if not self._reload_records() or not self._reload_sends():
            return []
        return [record for record in self._visible_records()
                if record.included and not record.error
                and not self._send_locked(record)]

    def _request_send(self) -> None:
        if self._send_callback is not None:
            self._send_callback()

    def refresh(self) -> None:
        """Recarga historial, resumen y tabla con el servidor activo."""
        self._reload_sends()
        self._reconcile_locks()
        self._summary()
        self._render()

    def _error(self, message: str) -> None:
        self.status_label.setStyleSheet("color: #b00020;")
        self.status_label.setText(message)

    def _reject(self, message: str) -> None:
        """Rechazo de validación con el mismo aviso persistente que un fallo de guardado.

        Se registra en _last_save_error para que el cierre de la ventana y el
        resumen posterior a una consulta remota no oculten que el dato sigue
        sin guardarse.
        """
        self._last_save_error = message
        self._error(message)

    def _summary(self) -> None:
        if self._last_save_error:
            self._error(self._last_save_error)
            return
        self.status_label.setStyleSheet("")
        self.status_label.clear()

    def set_restore_locked(self, locked: bool) -> None:
        """Bloquea las escrituras locales mientras hay una restauración pendiente.

        La ventana puede seguir abierta si el cierre no se completó. En ese
        estado el catálogo será sustituido en el próximo arranque, así que
        añadir, editar, quitar o enviar perdería esos cambios o los mezclaría
        con la copia restaurada. Se deshabilitan las acciones del catálogo y
        cada método que escribe comprueba el bloqueo por si se invoca por código.
        La preferencia «Forzar inicio» no depende del catálogo, pero se bloquea
        mientras la restauración esté preparada.
        """
        self._restore_locked = bool(locked)
        available = not self._restore_locked and self._catalog is not None
        for button in (self.add_button, self.remove_button, self.send_button):
            button.setEnabled(available)
        self.force_start_check.setEnabled(not self._restore_locked)
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
            if self._restore_locked else
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
        )
        if self._restore_locked:
            self._error(
                "Restauración preparada: no se modifica el catálogo hasta "
                "aplicarla o cancelarla."
            )
        elif self._catalog is None and self._catalog_error:
            # Al desbloquear no se debe borrar el error de catálogo ilegible.
            self._error(self._catalog_error)
        elif not self._restore_locked:
            self._summary()

    def _restore_locked_message(self) -> str:
        return (
            "Hay una restauración preparada; no se modifica el catálogo local "
            "hasta aplicarla o cancelarla."
        )

    def choose_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self, "Seleccionar torrents", "", "Archivos torrent (*.torrent)"
        )
        self.import_files(files)

    def _log_import(self, source: str, event: str, reason: str = "") -> None:
        """Anota un resultado; un fallo del registro no afecta a la importación."""
        if self._import_log is not None:
            self._import_log.record(event, source, reason)

    def _log_imports(self, files: list[str], event: str, reason: str = "") -> None:
        for filename in files:
            self._log_import(str(Path(filename).expanduser().resolve()), event, reason)

    def _stable_records(self):
        for record in self._records:
            if record.server != self._server():
                continue
            if self._moving.active and self._remote_server == record.server and (
                self._moving.identities.may_be_identity(record.info_hash_v1, record.info_hash_v2)
                or self._moving.contains(record.destination)
            ):
                continue
            yield record

    def _proposal_cache(self):
        cache = self._dir_cache()
        return self._moving.filtered(cache) if self._remote_server == self._server() else cache

    def set_detected_paths(self, record, paths):
        key = (record.server, record.source)
        self._detected_paths.pop(key, None)
        if paths:
            self._detected_paths[key] = (record.info_hash_v1, record.info_hash_v2, tuple(sorted(paths)))

    def _row_paths(self, record):
        found = self._detected_paths.get((record.server, record.source))
        if not found or found[:2] != (record.info_hash_v1, record.info_hash_v2):
            return (), ""
        roots = self._compatible_roots(record.kind, record.server)
        paths = [p for p in found[2] if _remote_save_path(p, roots) == p and not self._moving.contains(p)]
        preferred = []
        if record.kind == "Serie" and record.season is not None:
            for path in paths:
                folder = PureWindowsPath(path).name
                meta = classify(folder + ".torrent")
                if meta.season == record.season and normalize_title(meta.title) == normalize_title(record.title):
                    preferred.append(path)
        if len(preferred) == 1:
            paths.remove(preferred[0])
            paths.insert(0, preferred[0])
            return tuple(paths), f"S{record.season:02d} · {preferred[0]}"
        return tuple(paths), ""

    def _destination_options(self, kind: str) -> list[str]:
        options = candidate_destinations(kind, self._directories(), self._stable_records(), self._server())
        return [option for option in options if _valid_destination(option)]

    def _compatible_roots(self, kind: str, server: str) -> list[str]:
        """Raíces del servidor indicado que pueden recibir un envío de este tipo.

        La observación pertenece a un servidor concreto: una raíz configurada
        para otra instancia no demuestra que la ruta exista en el servidor
        activo, así que no autoriza el destino de una revisión pendiente.
        """
        roots = [
            directory for directory in self._directories()
            if getattr(directory, "server", "") == server
        ]
        if kind != "Sin determinar":
            roots = _kind_directories(kind, roots)
        return [directory.path for directory in roots
                if getattr(directory, "path", "")]

    def _fresh_import_destination(
        self, server: str, v1: str | None, v2: str | None,
    ) -> str | None:
        """Ubicación de la foto remota fiable para esta identidad.

        Solo vale una fotografía completa y fiable del servidor activo que
        contenga exactamente una coincidencia estable (no ``moving``) y una
        ruta absoluta sin caracteres de control ni ``..``. Es más reciente que
        cualquier observación guardada y, por tanto, tiene prioridad al
        reimportar una ficha eliminada.
        """
        if (not self._remote_checked or self._remote_server != server
                or not self._remote_snapshot.complete):
            return None
        matches = self._remote_snapshot.matching(v1, v2)
        if len(matches) != 1:
            return None
        torrent = matches[0]
        if is_moving(torrent):
            return None
        destination = torrent.get("save_path")
        if (not isinstance(destination, str) or not destination
                or not _valid_destination(destination)
                or _has_parent_reference(destination)):
            return None
        return destination.strip()

    def _observed_import_destination(
        self, server: str, v1: str | None, v2: str | None, kind: str,
        sent: bool,
    ) -> str | None:
        """Destino de una ficha reimportada: foto fresca, observación o nada.

        Una revisión que todavía puede enviarse solo adopta la ubicación si
        está dentro de las raíces compatibles: observar una ruta no autoriza a
        enviar allí. Un enviado no se reenvía, así que puede mostrar su
        ubicación observada aunque quede fuera; la interfaz lo advierte.
        """
        if (v1 is None and v2 is None) or self._catalog is None or not server:
            return None
        if self._remote_server == server and self._moving.identities.may_be_identity(v1, v2):
            return None
        fresh = self._fresh_import_destination(server, v1, v2)
        if fresh is not None:
            # La fotografía manda sobre la observación anterior: se conserva
            # para que una reimportación posterior no vuelva a la ruta vieja.
            self._catalog.remember_observed_location(server, v1, v2, fresh)
            observed = fresh
        else:
            observed = self._catalog.last_observed_location(server, v1, v2)
            if observed and self._remote_server == server and self._moving.contains(observed):
                return None
        if observed is None:
            return None
        if not _valid_destination(observed) or _has_parent_reference(observed):
            return None
        if sent:
            return observed
        return _remote_save_path(observed, self._compatible_roots(kind, server)) or None

    def _proposed_destination(self, kind: str, title: str,
                              season: int | None = None,
                              exclude_source: str | None = None) -> DestinationProposal:
        """Destino de una propuesta; torrents remotos, índice y catálogo.

        Si la última consulta al servidor activo trae un torrent del mismo
        título (y, en series, de la misma temporada), su ``save_path`` es la
        evidencia más fuerte y se usa tal cual, siempre que esté dentro de una
        raíz compatible. Sin coincidencia remota se consultan el índice de
        archivos descargados y el catálogo local, en ese orden.

        ``exclude_source`` omite el propio registro al recalcular una edición:
        su destino anterior no debe actuar como evidencia de sí mismo.
        """
        roots = self._directories()
        remote_torrents = (
            self._remote_torrents
            if self._remote_server == self._server()
            else None
        )
        remote = _remote_destination(remote_torrents, kind, title, season, roots)
        if remote is not None:
            if remote.confidence == "baja" and kind == "Serie" and season is not None:
                current_season = [torrent for torrent in remote_torrents or []
                                  if isinstance(torrent, dict)
                                  and (metadata := _remote_metadata(torrent)) is not None
                                  and metadata[2] == season]
                if _remote_destination(current_season, kind, title, season, roots) is None:
                    indexed = _file_destinations(kind, title, roots, self._proposal_cache(), season)
                    if indexed:
                        return DestinationProposal(indexed[0], "alta" if len(indexed) == 1 else "baja")
            return remote
        prior_records = [
            record for record in self._stable_records() if record.source != exclude_source
        ]
        cache = self._proposal_cache()
        destination = propose_destination(
            kind, title, roots, prior_records, cache, season,
            self._server(),
        )
        confidence = propose_destination_with_confidence(
            kind, title, roots, prior_records, cache, season,
            self._server(),
        ).confidence
        return DestinationProposal(destination, confidence)

    def _on_row_double_clicked(self, row: int, column: int) -> None:
        """Doble clic sobre una fila: Título/Temporada editan; el resto examina el destino."""
        # Título (2) y Temporada (3) conservan la edición con doble clic.
        if column in (2, 3):
            return
        if self._browser_opener is None:
            return
        # La tabla puede estar ordenada: ``row`` es una posición visual, no el
        # índice de _records. La fuente guardada en la propia fila identifica
        # el registro visible aunque el orden mostrado sea otro.
        item = self.table.item(row, 0)
        source = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        server = item.data(_SERVER_ROLE) if item is not None else None
        if not isinstance(source, str) or not isinstance(server, str):
            return
        # El servidor capturado en la fila debe seguir siendo el activo: una
        # URL distinta identifica otra instalación y no autoriza a editar sus
        # filas aunque compartan la misma ruta local.
        if server != self._server():
            return
        if not self._reload_records():
            return
        record = next(
            (item for item in self._records
             if item.source == source and item.server == server),
            None,
        )
        if record is None or self._destination_locked(record):
            return
        chosen = self._browser_opener(record.destination or "")
        if chosen:
            self._choose_destination(record.source, record.server, chosen)

    def _selected_root_destination(self, record: LocalRecord, chosen: str) -> str | None:
        """Aplica la política de subcarpeta si ``chosen`` es una raíz configurada.

        El desplegable es editable: elegir una ruta de su lista y confirmar el
        texto emiten señales distintas. Ambas rutas deben conservar la misma
        política de la raíz, para que una corrección posterior del título pueda
        reconocer el destino automático y actualizar su subcarpeta.

        Devuelve ``None`` solo cuando ``chosen`` es una raíz y su política de
        subcarpeta no puede proponer una ruta segura; en el resto de casos
        devuelve la ruta elegida tal cual (una ruta vacía se conserva como
        «elegir destino»).
        """
        root = next((directory for directory in self._directories()
                     if directory.path == chosen and directory.server == record.server), None)
        if root is None:
            return chosen
        proposed = propose_destination(
            root.kind, record.title, [root], (), self._proposal_cache(), record.season,
            record.server,
        )
        return proposed or None

    def _choose_destination(self, source: str, server: str | None = None,
                            chosen: str | None = None) -> None:
        """Guarda una ruta elegida en el navegador o el desplegable.

        Acepta la forma histórica ``(source, chosen)`` y la actual
        ``(source, server, chosen)``: la primera usa el servidor activo.
        """
        if chosen is None:
            server, chosen = None, server
        self._change(source, server, destination=chosen or "", chosen_explicitly=True)

    def import_files(self, files: list[str]) -> set[str] | None:
        if self._restore_locked:
            self._error(self._restore_locked_message())
            return
        if self._catalog is None:
            self._log_imports(files, EVENT_SKIPPED, "catalog_unavailable")
            return
        imported: list[str] = []
        unchanged: list[str] = []
        outcomes: dict[str, tuple[str, str]] = {}
        progress = _ImportProgress(
            f"Importando {len(files)} archivo(s)…", "", 0, len(files) + 1, self
        )
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setCancelButton(None)
        progress.setWindowTitle("Importando")
        progress.setMinimumDuration(400)
        progress.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        try:
            # Una transacción, no un fsync por archivo. Releer bajo el bloqueo
            # conserva las correcciones de otras ventanas ya confirmadas.
            with self._catalog.batch():
                if not self._reload_records():
                    self._log_imports(files, EVENT_SKIPPED, "catalog_read_failed")
                    self._render()
                    return
                if not self._reload_sends():
                    self._log_imports(files, EVENT_SKIPPED, "history_read_failed")
                    self._render()
                    return
                self._import_into_batch(files, imported, unchanged, outcomes, progress)
        except CatalogError as exc:
            # Ningún resultado provisional puede anunciarse como guardado si
            # falla el COMMIT. Releer incluso si hubo escrituras en memoria.
            self._records = []
            self._reload_records()
            self._render()
            self._reject(str(exc))
            self._log_imports(files, EVENT_ERROR, "catalog_write_failed")
            return
        else:
            progress.setLabelText("Actualizando el catálogo local…")
            progress.setValue(len(files))
            progress.repaint()
            # Un corte por fallo deja sin intentar los archivos restantes; se
            # registran como omitidos en vez de desaparecer del diagnóstico.
            for filename in files:
                source = str(Path(filename).expanduser().resolve())
                outcomes.setdefault(source, (EVENT_SKIPPED, "aborted"))
            self._reload_sends()
            self._reconcile_locks()
            self._render()
            self._report_import_outcome(imported, unchanged, outcomes)
            if progress.isVisible():
                # Consumir los clics acumulados mientras el diálogo aún es
                # modal y la tabla ya está completa, nunca entre dos filas.
                self.table.viewport().repaint()
                QApplication.processEvents()
            return set(imported + unchanged)
        finally:
            # Parar también el temporizador que mostraría el diálogo si la
            # importación terminó antes de su duración mínima.
            progress.reset()
            progress.hide()
            progress.deleteLater()

    def _import_into_batch(
        self, files: list[str], imported: list[str], unchanged: list[str],
        outcomes: dict[str, tuple[str, str]], progress: QProgressDialog,
    ) -> None:
        """Procesa archivos; el llamador confirma antes de informar resultados."""
        server = self._server()
        # Vida limitada a esta importación; los registros sí cambian entre filas.
        features = cache(_catalog_features)
        local_matches = MatchIndex(asdict(r) for r in self._records if r.server == server)
        remote_matches = MatchIndex(
            self._remote_torrents or []
            if self._remote_checked and self._remote_server == server else []
        )
        total = len(files)
        for position, filename in enumerate(files, 1):
            source = str(Path(filename).expanduser().resolve())
            progress.setLabelText(
                f"Importando {position}/{total}: {Path(filename).name}"
            )
            progress.setValue(position)
            QApplication.processEvents()
            # La fila previa es la de este servidor, no «la primera con esta
            # ruta»: la misma ruta puede estar revisada en otra instalación y
            # reimportarla aquí debe crear una fila propia sin tocar la ajena.
            previous = next(
                (r for r in self._records
                 if r.source == source and r.server == server),
                None,
            )
            other_server = next(
                (r for r in self._records
                 if r.source == source and r.server != server),
                None,
            )
            if previous is None and server == "" and other_server is not None:
                # «Sin servidor» no es una instalación: no se crea un duplicado
                # serverless de una revisión ya asociada a un servidor real.
                unchanged.append(source)
                outcomes[source] = (EVENT_UNCHANGED, "other_server")
                continue
            try:
                identity = read_torrent(source)
            except TorrentError as exc:
                if previous is not None:
                    # Fuente ilegible o corrupta: se conservan las correcciones
                    # manuales y la última identidad conocida; solo se marca el
                    # error y se excluye. No se recalcula la propuesta hasta
                    # volver a leer un torrent válido.
                    if not self._set_import_state(previous, str(exc)):
                        outcomes[source] = (EVENT_ERROR, "catalog_write_failed")
                        break
                    unchanged.append(source)
                    outcomes[source] = (EVENT_ERROR, "torrent_unreadable")
                    continue
                proposal = classify(source)
                v1, v2, error = None, None, str(exc)
            else:
                if previous is not None and (identity.info_hash_v1, identity.info_hash_v2) == (
                    previous.info_hash_v1, previous.info_hash_v2
                ):
                    # Reimportar la misma identidad conserva las correcciones.
                    if previous.error and not self._set_import_state(previous, ""):
                        outcomes[source] = (EVENT_ERROR, "catalog_write_failed")
                        break
                    unchanged.append(source)
                    outcomes[source] = (EVENT_UNCHANGED, "")
                    continue
                proposal = classify(source)
                v1, v2, error = identity.info_hash_v1, identity.info_hash_v2, ""
                matches = local_matches.exact(v1, v2, exclude_source=source)
                if len(matches) == 1:
                    match = matches[0]
                    kind = match["kind"] if match["kind"] != "Sin determinar" else proposal.kind
                    proposal = replace(proposal, kind=kind, title=match["title"],
                                       season=match["season"], quality=match["quality"],
                                       confidence="catálogo")
                else:
                    identity = _best_catalog_match(self._records, proposal, server, features=features)
                    if identity is not None:
                        proposal = replace(proposal, title=identity.title, kind=identity.kind,
                                           confidence="título")
            destination_proposal = self._proposed_destination(
                proposal.kind, proposal.title, proposal.season, exclude_source=source
            )
            sent = bool(
                (v1 is not None or v2 is not None)
                and self._has_sent_identity(v1, v2, server)
            )
            # Una identidad ya enviada conserva su bloqueo aunque la ficha se
            # hubiera eliminado. El destino del historial no sirve como
            # ubicación actual: es la ruta elegida al enviar.
            observed = self._observed_import_destination(
                server, v1, v2, proposal.kind, sent
            )
            if observed is not None:
                destination_proposal = DestinationProposal(observed, "servidor")
            elif sent:
                # Sin observación no se presenta una propuesta como si fuera la
                # ubicación real: el histórico se muestra aparte y sin edición.
                destination_proposal = DestinationProposal("", "baja")
            # El valor interno de confianza califica el destino y, cuando este
            # es inequívoco, conserva la procedencia del título («catálogo» o
            # «título»). La columna la resume a Alta/Media/Baja al dibujar;
            # una raíz ambigua o el respaldo rebajan la confianza aunque el
            # título proceda del catálogo.
            confidence = (
                proposal.confidence
                if proposal.confidence in ("catálogo", "título")
                and destination_proposal.confidence == "alta"
                else destination_proposal.confidence
            )
            included = not error and previous is None
            if included and sent:
                # Recuperar exige marcar la fila expresamente tras comprobar la ausencia.
                included = False
            record = LocalRecord(source, v1, v2, proposal.kind, proposal.title,
                                 proposal.season, proposal.quality, confidence,
                                 destination_proposal.destination,
                                 included, error,
                                 server=server)
            if (local_matches.exact(v1, v2, exclude_source=source)
                    or remote_matches.exact(v1, v2)):
                record = replace(record, included=False)
            outcomes[source] = (
                (EVENT_ERROR, "torrent_unreadable") if error
                else (EVENT_IMPORTED, "")
            )
            if not self._save(record):
                outcomes[source] = (EVENT_ERROR, "catalog_write_failed")
                break
            imported.append(source)
            if previous is None:
                local_matches.add(asdict(record))
            else:
                # Sustituir una identidad debe retirar también la anterior del
                # índice; no puede excluir indebidamente el siguiente archivo.
                local_matches = MatchIndex(asdict(r) for r in self._records if r.server == server)

    def _report_import_outcome(
        self, imported: list[str], unchanged: list[str],
        outcomes: dict[str, tuple[str, str]],
    ) -> None:
        """Explica por qué una incorporación pedida no aparece en la tabla.

        Dos vistas pueden dejarla invisible: los filtros activos (la fila es
        del servidor activo pero no cumple los criterios) y la asociación a otro
        servidor (la fila existe con ese servidor y aquí no se lista). Sin este
        aviso, volver a añadir un archivo parecía una incorporación fallida.
        Solo informa; no cambia filtros, servidores ni revisiones ajenas.

        Cada archivo pedido deja además una entrada en el registro diagnóstico,
        con la ocultación real ya decidida sobre las filas guardadas.
        """
        server = self._server()
        active_by_source = {
            record.source: record for record in self._records
            if record.server == server
        }
        other_by_source: dict[str, list[LocalRecord]] = {}
        for record in self._records:
            if record.server != server:
                other_by_source.setdefault(record.source, []).append(record)
        hidden_by_filters: list[LocalRecord] = []
        hidden_by_server: list[LocalRecord] = []
        for source in imported + unchanged:
            record = active_by_source.get(source)
            if record is not None:
                if not self._matches_filters(record):
                    hidden_by_filters.append(record)
                continue
            others = other_by_source.get(source)
            if others:
                hidden_by_server.append(others[0])
        for source, (event, reason) in outcomes.items():
            record = active_by_source.get(source)
            if event != EVENT_ERROR and record is not None:
                if not self._matches_filters(record):
                    event, reason = EVENT_HIDDEN_FILTERS, "active_filters"
            elif event != EVENT_ERROR and other_by_source.get(source):
                event, reason = EVENT_HIDDEN_SERVER, "other_server"
            self._log_import(source, event, reason)
        if self._last_save_error:
            # El fallo de guardado ya ocupa el mensaje de estado.
            return
        if not hidden_by_filters and not hidden_by_server:
            return
        self.status_label.setStyleSheet("")
        notes: list[str] = []
        if imported:
            noun = "archivo" if len(imported) == 1 else "archivos"
            added = "Se incorporó" if len(imported) == 1 else "Se incorporaron"
            notes.append(f"{added} {len(imported)} {noun}.")
        if hidden_by_filters:
            count = len(hidden_by_filters)
            plural = count != 1
            names = _quoted_names(hidden_by_filters)
            if imported:
                if count == 1:
                    notes.append(
                        f"«{Path(hidden_by_filters[0].source).name}» no cumple "
                        "los filtros actuales y queda oculto."
                    )
                else:
                    notes.append(
                        f"{count} no cumplen los filtros actuales y quedan "
                        f"ocultos: {names}."
                    )
            elif plural:
                notes.append(
                    f"{count} archivos ya estaban en la revisión, pero los "
                    f"filtros actuales los ocultan: {names}."
                )
            else:
                notes.append(
                    f"«{Path(hidden_by_filters[0].source).name}» ya estaba en la "
                    "revisión, pero los filtros actuales lo ocultan."
                )
            notes.append(f"Quite los filtros para verlo{'s' if plural else ''}.")
        if hidden_by_server:
            count = len(hidden_by_server)
            if count == 1:
                record = hidden_by_server[0]
                notes.append(
                    f"«{Path(record.source).name}» ya está en la revisión del "
                    f"servidor {_server_label(record.server)} y no se lista "
                    "aquí. Cambie a ese servidor para verlo."
                )
            else:
                servers = ", ".join(
                    f"{_server_label(name)} ({occurrences})"
                    for name, occurrences in _server_counts(hidden_by_server)
                )
                notes.append(
                    f"{count} archivos ya están en la revisión de otros "
                    f"servidores y no se listan aquí: "
                    f"{_quoted_names(hidden_by_server)}."
                )
                notes.append(
                    f"Corresponden a {servers}. Cambie al servidor "
                    "correspondiente para verlos."
                )
        self.status_label.setText(" ".join(notes))

    def _set_import_state(self, record: LocalRecord, error: str) -> bool:
        """Marca o limpia el error de una fila sin reescribir el resto.

        Solo actualiza ``error`` e ``included`` y exige que sigan coincidiendo
        servidor e identidad con la copia leída: si otra ventana reimportó esa
        ruta con otro torrent o la reasoció, no se toca. Conserva título,
        destino y confianza que otra ventana pudo corregir. Devuelve ``False``
        si la escritura falla o si el catálogo ya no puede releerse.
        """
        if self._catalog is None:
            return True
        if self._restore_locked:
            self._error(self._restore_locked_message())
            return False
        try:
            matched = self._catalog.update_import_state(
                record.source, record.server, record.info_hash_v1,
                record.info_hash_v2, error, included=False,
            )
        except CatalogError as exc:
            self._last_save_error = (
                f"No se guardó la revisión; se conserva el último valor "
                f"guardado. {exc}"
            )
            self._error(self._last_save_error)
            return False
        if not matched:
            # Otra ventana cambió identidad o servidor: se descarta la copia
            # propia en lugar de imponer el error sobre el torrent nuevo.
            return self._reload_records()
        self._records = [
            replace(item, error=error, included=False)
            if item.source == record.source and item.server == record.server
            else item
            for item in self._records
        ]
        self._last_save_error = None
        self._summary()
        return True

    def _save(self, record: LocalRecord) -> bool:
        if self._restore_locked:
            self._error(self._restore_locked_message())
            return False
        try:
            self._catalog.save(record)
        except CatalogError as exc:
            self._last_save_error = f"No se guardó la revisión; se conserva el último valor guardado. {exc}"
            self._error(self._last_save_error)
            self._render()
            return False
        self._last_save_error = None
        for index, previous in enumerate(self._records):
            if previous.source == record.source and previous.server == record.server:
                self._records[index] = record
                break
        else:
            self._records.append(record)
        self._summary()
        return True

    def _warnings(self, record: LocalRecord) -> str:
        if record.error:
            return record.error
        exact, similar = self._local_matches.warnings(
            record.info_hash_v1, record.info_hash_v2, record.title,
            exclude_source=record.source,
        )
        # La lista anterior a una consulta fallida no demuestra presencia ni
        # ausencia; tampoco debe producir avisos de duplicado remoto.
        remote_exact, remote_similar = self._remote_matches.warnings(
            record.info_hash_v1, record.info_hash_v2, record.title,
        )
        messages = []
        if self._remote_present(record) is True:
            matches = self._remote_snapshot.matching(record.info_hash_v1, record.info_hash_v2)
            if any(t.get("state") == "missingFiles" for t in matches):
                messages.append("qBitTorrent informa de archivos ausentes; revisar su ubicación")
        if self._is_sent(record) and record.destination:
            roots = self._directories()
            if roots and not any(_path_within(root.path, record.destination) for root in roots):
                messages.append("Ubicación fuera de las carpetas configuradas; revisar configuración")
        if remote_exact:
            messages.append("Torrent idéntico en el servidor remoto consultado")
        if remote_similar:
            messages.append("Título parecido en el servidor remoto; revisar temporada y calidad")
        if exact:
            messages.append("Torrent idéntico en el catálogo local")
        if similar:
            messages.append("Título parecido en el catálogo; revisar temporada y calidad")
        if record.kind == "Sin determinar":
            messages.append("Tipo pendiente de revisión")
        if not record.destination:
            if self._is_sent(record):
                # El historial es una ruta elegida al enviar, no una ubicación
                # observada: se muestra aparte y nunca como destino editable.
                sent = self._sent_identity(record)
                detail = (
                    f"destino del envío registrado: {sent.destination}"
                    if sent is not None else "sin destino de envío registrado"
                )
                messages.append(f"Sin ubicación observada; {detail}")
            else:
                messages.append("Elegir destino")
        # El estado «Enviado · ausente» ya informa de la ausencia; no se repite
        # aquí para no duplicar el mismo aviso en cada consulta.
        return "; ".join(messages)

    def _prepare_warnings(self, records: list[LocalRecord]) -> None:
        # Las marcas (included), filtros, temporada, calidad y confianza no
        # cambian las comparaciones: los avisos usan identidad, metadatos,
        # raíces configuradas y el estado declarado por el servidor. Por eso la fotografía omite esos campos; añadir aquí una
        # dependencia nueva exigiría incluirla también, o los avisos quedarían
        # obsoletos sin invalidar la caché. Se conserva solo la fotografía
        # actual, nunca una caché de pares O(N²).
        snapshot = (
            self._server(),
            tuple(directory.path for directory in self._directories()),
            tuple((r.source, r.info_hash_v1, r.info_hash_v2, r.title,
                   r.kind, r.destination, r.error, self._is_sent(r),
                   getattr(self._sent_identity(r), "destination", None))
                  for r in records),
            self._remote_checked, self._remote_server,
            tuple(tuple(t.get(key) for key in (
                "hash", "info_hash_v1", "info_hash_v2", "infohash_v1",
                "infohash_v2", "name", "title", "state",
            )) for t in self._remote_torrents or []),
        )
        if snapshot != self._warning_snapshot:
            self._local_matches = MatchIndex(asdict(r) for r in records)
            self._remote_matches = MatchIndex(
                self._remote_torrents or []
                if self._remote_checked and self._remote_server == self._server()
                else []
            )
            self._warning_text = {
                (r.server, r.source): self._warnings(r) for r in records
            }
            self._warning_snapshot = snapshot

    def _render(self) -> None:
        # El historial compartido puede haber cambiado en otra ventana. Se
        # relee antes de dibujar para que el estado y los bloqueos no queden
        # obsoletos; la tabla es solo una vista de esa fuente de verdad.
        if not self._rendering:
            self._reload_sends()
        self._rendering = True
        sorting_enabled = self.table.isSortingEnabled()
        self.table.setSortingEnabled(False)
        self.table.blockSignals(True)
        self.table.setUpdatesEnabled(False)
        try:
            all_records = self._visible_records()
            self._prepare_warnings(all_records)
            records = [record for record in all_records if self._matches_filters(record)]
            # Los registros de otros servidores no se listan aquí, pero el
            # contador los nombra: sin ese dato, cambiar de servidor (o abrir
            # sin conexión) parecía haber perdido las incorporaciones.
            others = [record for record in self._records
                      if record.server != self._server()]
            counter = f"Mostrando {len(records)} de {len(all_records)}"
            if others:
                counter += (f" · {len(others)} de otro servidor"
                            if len(others) == 1
                            else f" · {len(others)} de otros servidores")
            self.count_label.setText(counter)
            tip = (f"Mostrando {len(records)} de {len(all_records)} revisiones "
                   "del servidor activo.")
            if others:
                detail = ", ".join(
                    f"{_server_label(name)} ({occurrences})"
                    for name, occurrences in _server_counts(others)
                )
                tip += (f" Fuera de la vista: {detail}. Cambie la URL para "
                        "consultarlas.")
            self.count_label.setToolTip(tip)
            # Sin sustituir filas supervivientes: conserva editores, selección
            # e identidad incluso tras ordenar. Solo retira las filtradas.
            wanted = {(r.server, r.source) for r in records}
            all_keys = {(r.server, r.source) for r in all_records}
            for stale_key in [key for key in self._combo_cache if key not in all_keys]:
                kind, destination = self._combo_cache.pop(stale_key)
                kind.deleteLater()
                destination.deleteLater()
            for row in range(self.table.rowCount() - 1, -1, -1):
                item = self.table.item(row, 0)
                assert item is not None
                key = (item.data(_SERVER_ROLE), item.data(Qt.ItemDataRole.UserRole))
                if key not in wanted:
                    # Conservar los desplegables para reutilizarlos al reaparecer
                    # la fila: reconstruirlos es el coste dominante al limpiar
                    # una búsqueda o un filtro. Si la fila se eliminó del
                    # catálogo, se descartan con ella (no deben quedar huérfanos).
                    if key in all_keys:
                        kind = self.table.take_combo(row, 1, self._combo_holder)
                        destination = self.table.take_combo(row, 5, self._combo_holder)
                        self._combo_cache[key] = (kind, destination)
                    self.table.removeRow(row)
                    self._row_signatures.pop(key, None)
            rows = {}
            for row in range(self.table.rowCount()):
                item = self.table.item(row, 0)
                assert item is not None
                rows[(item.data(_SERVER_ROLE), item.data(Qt.ItemDataRole.UserRole))] = row
            choices_by_kind = {
                kind: self._destination_options(kind) for kind in {r.kind for r in records}
            }
            for kind, choices in choices_by_kind.items():
                model = self._destination_models.get(kind)
                if model is None:
                    model = QStringListModel(self)
                    self._destination_models[kind] = model
                if model.stringList() != choices:
                    model.setStringList(choices)
            # El número identifica la incorporación en el catálogo del servidor
            # activo, antes de aplicar los filtros de vista: ocultar filas no
            # renumera las visibles ni cambia su orden de alta.
            orders = {record.source: position
                      for position, record in enumerate(all_records, 1)}
            for record in records:
                key = (record.server, record.source)
                row = rows.get(key)
                if row is None:
                    row = self.table.rowCount()
                    self.table.insertRow(row)
                destination_locked = self._destination_locked(record)
                detected, hint = self._row_paths(record) if not destination_locked else ((), "")
                send_locked = self._send_locked(record)
                status = self.status(record)
                values = [Path(record.source).name, record.kind, record.title,
                          f"{record.season:02d}" if record.season is not None else "—",
                          confidence_label(record.confidence, record.destination),
                          record.destination, status, "",
                          self._warning_text[key], orders[record.source]]
                signature = (record, destination_locked, send_locked, status,
                             self._warning_text[key], orders[record.source],
                             tuple(choices_by_kind[record.kind]), detected, hint)
                if self._row_signatures.get(key) == signature:
                    continue
                self._row_signatures[key] = signature
                for column, value in enumerate(values):
                    # Las celdas con desplegable (1 y 5) no duplican el texto en
                    # el item: lo dibuja el propio desplegable. Evita el texto
                    # fantasma por superposición.
                    item = self.table.item(row, column)
                    if item is None:
                        if column == 7:
                            item = IncludeSortItem("")
                        elif column == 9:
                            item = OrderSortItem(value)
                        else:
                            item = QTableWidgetItem()
                        self.table.setItem(row, column, item)
                    item.setText("" if column in (1, 5, 7) else str(value))
                    if column == 9:
                        item.setData(_ORDER_ROLE, value)
                    item.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled
                                  | Qt.ItemFlag.ItemIsEditable)
                    item.setData(Qt.ItemDataRole.UserRole, record.source)
                    item.setData(_SERVER_ROLE, record.server)
                    if column not in (2, 3):
                        item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                    if column == 7:
                        item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                        if send_locked:
                            # Bloqueado: ni reenvío ni una casilla que sugiera
                            # que todavía puede aprobarse.
                            item.setFlags(item.flags() & ~Qt.ItemIsEnabled)
                            item.setCheckState(Qt.Unchecked)
                        else:
                            item.setCheckState(Qt.Checked if record.included else Qt.Unchecked)
                    item.setToolTip(
                        record.source if column == 0 else str(value)
                    )
                    if column == 9:
                        item.setToolTip(
                            f"Orden de incorporación: {value} (1 = primero)"
                        )
                cached_kind, cached_destination = self._combo_cache.get(key, (None, None))
                kind = self.table.cellWidget(row, 1)
                if kind is None:
                    if cached_kind is not None:
                        kind = cached_kind
                    else:
                        kind = QComboBox()
                        kind.addItems(KINDS)
                        kind.currentTextChanged.connect(
                            lambda text, source=record.source, server=record.server:
                            self._change(source, server, kind=text)
                        )
                    self.table.setCellWidget(row, 1, kind)
                assert isinstance(kind, QComboBox)
                kind.setCurrentText(record.kind)
                kind.setEnabled(True)
                destination = self.table.cellWidget(row, 5)
                if destination is None:
                    if cached_destination is not None:
                        destination = cached_destination
                    else:
                        destination = QComboBox()
                        destination.setEditable(True)
                        destination.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
                        destination.activated.connect(
                            lambda _index, source=record.source, server=record.server,
                            combo=destination:
                            self._choose_destination(source, server, combo.currentText().strip())
                        )
                        line_edit = destination.lineEdit()
                        assert line_edit is not None
                        line_edit.editingFinished.connect(
                            lambda source=record.source, server=record.server, combo=destination:
                            self._change(source, server, destination=combo.currentText().strip())
                        )
                    self.table.setCellWidget(row, 5, destination)
                assert isinstance(destination, QComboBox)
                if detected:
                    # El modelo del tipo es compartido: no añadirle rutas de otra fila.
                    choices = list(dict.fromkeys((*detected, *choices_by_kind[record.kind])))
                    destination.setModel(QStringListModel(choices, destination))
                    destination.setCurrentIndex(-1)
                else:
                    destination.setModel(self._destination_models[record.kind])
                editor = destination.lineEdit()
                assert editor is not None
                editor.setPlaceholderText(hint)
                destination.setEditText(record.destination)
                destination.setEnabled(not destination_locked)
                if cached_kind is not None or cached_destination is not None:
                    self._combo_cache.pop(key, None)
            # Una sola pasada de alturas al final evita un repintado por fila;
            # los combos de una línea no cambian de alto entre filas.
            self.table.resizeRowsToContents()
            # Sin una ordenación elegida, recuperar el orden de incorporación
            # también al reaparecer filas tras limpiar un filtro.
            header = self.table.horizontalHeader()
            if header.sortIndicatorSection() == -1:
                self.table.sortItems(9, Qt.SortOrder.AscendingOrder)
                header.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        finally:
            self.table.setUpdatesEnabled(True)
            self.table.blockSignals(False)
            self.table.setSortingEnabled(sorting_enabled)
            self._rendering = False

    def _change(self, source: str, server: str | None = None, *,
                chosen_explicitly=False, **changes) -> None:
        if self._rendering or self._catalog is None:
            return
        if self._restore_locked:
            self._error(self._restore_locked_message())
            self._render()
            return
        # Las devoluciones de llamada capturan el servidor de la fila dibujada.
        # Si la URL activa ya no coincide, la acción es obsoleta: una URL
        # distinta es otra instalación y no puede editar sus filas aunque la
        # ruta local sea idéntica.
        target = self._server() if server is None else server
        if target != self._server():
            return
        self._row_signatures.pop((target, source), None)
        # Un destino indicado por el llamador no es una propuesta automática:
        # el recálculo por título, tipo o temporada no debe descartarlo.
        explicit_destination = "destination" in changes
        # Otra ventana pudo enviar, editar o quitar la fila desde el último
        # dibujo. Se releen catálogo e historial antes de decidir el bloqueo o
        # de guardar; editar con copias obsoletas revertiría cambios ajenos o
        # confundiría una corrección local con cambiar una ubicación enviada.
        if not self._reload_records():
            self._render()
            return
        record = next(
            (item for item in self._records
             if item.source == source and item.server == target),
            None,
        )
        if record is None:
            self._render()
            return
        history_ok = self._reload_sends()
        needs_history = (
            bool(set(changes) - {"included"}) or changes.get("included") is True
        )
        if not history_ok and needs_history:
            # Sin historial fiable no se puede descartar un envío ya hecho: la
            # edición falla cerrada. Desmarcar «Incluir» sigue permitido.
            self._reject(
                "No se pudo leer el historial de envíos; no se edita hasta "
                "confirmar que el torrent no se envió."
            )
            self._render()
            return
        if self._destination_locked(record) and "destination" in changes:
            self._reject(
                "La ubicación de un torrent ya enviado no se puede editar: se "
                "actualiza al consultar qBitTorrent."
            )
            self._render()
            return
        if changes.get("included") and self._send_locked(record):
            self._reject(
                "Ya se envió a este servidor. Actualice la lista para comprobar si sigue presente."
                if self._is_sent(record) else
                "Torrent presente o sin ausencia confirmada. Actualice la lista del servidor."
            )
            self._render()
            return
        if "destination" in changes:
            raw = changes["destination"]
            if raw == record.destination:
                # Al abrir el popup el lineEdit pierde el foco y emite
                # editingFinished con el mismo texto (también vacío); reconstruir
                # aquí el desplegable lo cerraría sin que hubiera cambio real.
                # Si la misma llamada trae otra edición (título, tipo,
                # temporada), solo se descarta el destino repetido: perder esa
                # otra edición sería un fallo silencioso.
                if set(changes) == {"destination"}:
                    if chosen_explicitly and target and record.confidence != "manual":
                        self._save(replace(record, confidence="manual"))
                        self._render()
                    return
                del changes["destination"]
                explicit_destination = False
            else:
                if not _valid_destination(raw):
                    self._reject("Destino no válido: indique una ruta absoluta sin caracteres de control.")
                    self._render()
                    return
                destination = raw if self._is_sent(record) else self._selected_root_destination(record, raw)
                if destination is None:
                    self._reject("No se puede proponer una subcarpeta segura; elija el destino manualmente.")
                    self._render()
                    return
                changes["destination"] = destination
        if "kind" in changes or "season" in changes or "title" in changes:
            new_kind = changes.get("kind", record.kind)
            new_title = changes.get("title", record.title)
            new_season = changes.get("season", record.season)
            # Una elección explícita puede coincidir con la sugerencia. No
            # deducir su procedencia comparando rutas con la caché de hoy.
            automatic = record.confidence not in ("manual", "archivo", "servidor")
            if not target and record.confidence == "manual" and record.destination:
                # Sin conexión se conserva la política de la raíz seleccionada.
                automatic = record.destination == self._proposed_destination(
                    record.kind, record.title, record.season, exclude_source=source,
                ).destination
            if not record.destination and self._row_paths(record)[0]:
                # El título no resuelve una recuperación con copias o cobertura parcial.
                automatic = False
            if automatic and not self._is_sent(record) and not explicit_destination:
                new_proposal = self._proposed_destination(
                    new_kind, new_title, new_season, exclude_source=source
                )
                changes["destination"] = new_proposal.destination
                changes["confidence"] = (
                    "manual" if not target and new_proposal.confidence == "alta"
                    else new_proposal.confidence
                )
        if "destination" in changes:
            # Una ruta elegida o escrita por el usuario deja de ser una
            # propuesta automática; su confianza es manual. Si el destino se
            # recalculó junto con título, tipo o temporada, ya trae su propia
            # confianza y no se sobrescribe.
            changes.setdefault("confidence", "manual")
            # El destino queda asociado al servidor de la fila editada.
            changes["server"] = target
        self._save(replace(record, **changes))
        self._render()

    def _item_changed(self, item: QTableWidgetItem) -> None:
        if self._rendering:
            return
        source = item.data(Qt.ItemDataRole.UserRole)
        server = item.data(_SERVER_ROLE)
        if not isinstance(source, str):
            return
        if not isinstance(server, str):
            server = self._server()
        record = next(
            (record for record in self._records
             if record.source == source and record.server == server),
            None,
        )
        if record is None:
            return
        column, text = item.column(), item.text().strip()
        # La celda puede contener una edición que será rechazada: hay que
        # reponer su valor incluso si el registro persistido no cambia.
        self._row_signatures.pop((server, source), None)
        changes = {}
        if column == 2:
            if not text:
                self._reject("El título no puede estar vacío.")
                self._render()
                return
            changes = {"title": text}
        elif column == 3:
            if text in ("", "—"):
                season = None
            elif text.isascii() and text.isdigit() and len(text) <= 3:
                season = int(text)
            else:
                self._reject("Temporada no válida: use un entero de 0 a 999 o deje el campo vacío.")
                self._render()
                return
            changes = {"season": season}
        elif column == 7:
            changes = {"included": item.checkState() == Qt.Checked and not record.error}
        if changes:
            self._change(record.source, record.server, **changes)

    def commit_edits(self) -> bool:
        if self._restore_locked:
            return True
        focused = QApplication.focusWidget()
        if focused is not None and self.table.isAncestorOf(focused):
            self._last_save_error = None
            self.add_button.setFocus(Qt.OtherFocusReason)
            return self._last_save_error is None
        return True

    def _selected_sources(self) -> list[tuple[str, str]]:
        """Parejas (ruta, servidor) de las filas seleccionadas.

        Se leen de la propia fila, no del servidor activo en este instante:
        entre dibujar y pulsar «Quitar» la URL pudo cambiar y la selección no
        debe trasladarse a las filas de otra instalación.
        """
        rows = sorted({index.row() for index in self.table.selectedIndexes()}, reverse=True)
        selected: list[tuple[str, str]] = []
        for row in rows:
            item = self.table.item(row, 0)
            if item is None:
                continue
            source = item.data(Qt.ItemDataRole.UserRole)
            server = item.data(_SERVER_ROLE)
            if isinstance(source, str) and isinstance(server, str):
                selected.append((source, server))
        return selected

    def remove_selected(self) -> None:
        """Quita de la revisión local las filas seleccionadas; no toca el disco."""
        if self._restore_locked:
            self._error(self._restore_locked_message())
            return
        if self._catalog is None or not self.commit_edits():
            return
        selected = self._selected_sources()
        if not selected:
            return
        # La selección es del dibujo anterior: se comprueba contra el catálogo
        # actual que cada pareja (servidor, ruta) siga existiendo. El borrado
        # vuelve a acotarse por servidor en SQL para no destruir la fila
        # homónima de otra instalación.
        if not self._reload_records():
            self._render()
            return
        owned = {(record.source, record.server) for record in self._records}
        selected = [pair for pair in selected if pair in owned]
        active = self._server()
        selected = [pair for pair in selected if pair[1] == active]
        if not selected:
            self._render()
            return
        if len(selected) > 1:
            scope = (
                f" del servidor {_server_label(active)}"
                if active else " (sin servidor)"
            )
            answer = QMessageBox.question(
                self,
                "Eliminar seleccionados",
                f"Se eliminarán {len(selected)} revisiones{scope}. "
                "Las revisiones de otros servidores, los archivos .torrent "
                "originales y el historial de envíos se conservan. ¿Continuar?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        try:
            with self._catalog.batch():
                for source, server in selected:
                    self._catalog.delete(source, server)
        except CatalogError as exc:
            self._error(
                "No se confirmó la eliminación de la selección. "
                f"{exc}"
            )
            if self._reload_records():
                self._render()
            return
        for source, server in selected:
            self._detected_paths.pop((server, source), None)
        self._last_save_error = None
        self._summary()
        if not self._reload_records():
            return
        self._render()

    def _sync_destinations(self, previous_moves: MovingContent | None) -> bool:
        """Guarda la ubicación observada y actualiza la de las enviadas.

        Una respuesta parcial, ambigua o de otro servidor no corrige nada. La
        ruta declarada puede estar fuera de las raíces configuradas: observarla
        no autoriza a enviar allí ni acredita que sus archivos existan.

        La observación se guarda por servidor e identidad aunque la revisión no
        se haya enviado, para poder recuperarla al reimportar. El destino de la
        revisión solo se actualiza si se envió o acaba de terminar un traslado
        dentro de las raíces compatibles. Una elección manual pendiente se
        conserva. Las consultas repetidas sin cambios no abren transacciones
        de escritura.
        """
        if (self._catalog is None or self._restore_locked
                or not self._remote_checked or not self._remote_snapshot.complete
                or self._remote_server != self._server()):
            return True
        if not self._reload_records():
            return False
        proposals: dict[LocalRecord, DestinationProposal] = {}
        updates: list[tuple[LocalRecord, str, bool]] = []
        for record in self._visible_records():
            matches = self._remote_snapshot.matching(
                record.info_hash_v1, record.info_hash_v2,
            )
            # Añadir puede haber usado la última observación antes de que
            # termine la lectura fresca. Retirar solo propuestas automáticas.
            if (record.confidence != "manual" and not self._is_sent(record)
                    and (self._moving.contains(record.destination)
                         or any(is_moving(torrent) for torrent in matches))):
                proposal = self._proposed_destination(
                    record.kind, record.title, record.season, exclude_source=record.source,
                )
                if proposal.destination != record.destination or record.confidence == "servidor":
                    proposals[record] = proposal
            if len(matches) != 1 or is_moving(matches[0]):
                continue
            destination = matches[0].get("save_path")
            if (not isinstance(destination, str) or not destination
                    or not _valid_destination(destination)
                    or _has_parent_reference(destination)):
                continue
            # «Sin servidor» no es una instalación: una observación ahí no
            # podría aislarse después por servidor.
            observed = (
                self._catalog.last_observed_location(
                    record.server, record.info_hash_v1, record.info_hash_v2,
                )
                if record.server else None
            )
            moved = (
                record.confidence != "manual" and previous_moves is not None and previous_moves.active
                and previous_moves.identities.has_identity(record.info_hash_v1, record.info_hash_v2)
                and bool(_remote_save_path(destination, self._compatible_roots(record.kind, record.server)))
            )
            update_record = destination != record.destination and (self._is_sent(record) or moved)
            if update_record or (record.server and observed != destination):
                updates.append((record, destination, update_record))
        if not updates and not proposals:
            return True
        try:
            with self._catalog.batch():
                if proposals:
                    current = set(self._catalog.list_records())
                    for record, proposal in proposals.items():
                        if record in current:
                            self._catalog.save(replace(record, destination=proposal.destination,
                                                       confidence=proposal.confidence))
                for record, destination, update_record in updates:
                    if record.server:
                        self._catalog.remember_observed_location(
                            record.server, record.info_hash_v1,
                            record.info_hash_v2, destination,
                        )
                    if update_record:
                        # UPDATE condicionado: no pisa una corrección
                        # concurrente, ni una nueva identidad, ni vuelve a
                        # insertar una fila.
                        self._catalog.update_observed_destination(
                            record, destination
                        )
        except CatalogError as exc:
            self._reload_records()
            self._reject(f"No se pudieron actualizar las ubicaciones del catálogo. {exc}")
            return False
        return self._reload_records()

    def set_remote_torrents(
        self, torrents: list[dict] | None, reliable: bool = True,
    ) -> None:
        """Registra la última consulta remota del servidor activo.

        Solo una lista completa (no ``None``, dentro de ``MAX_REMOTE_TORRENTS`` y
        marcada como fiable) puede demostrar presencia o ausencia. La lista se
        usa además como evidencia para las revisiones nuevas y se descarta al
        cambiar de servidor. En identidades enviadas, una coincidencia completa
        y única actualiza el destino desde ``save_path`` (excepto al mover).
        Esa misma coincidencia guarda la última ubicación observada por
        servidor e identidad, aunque la revisión no se haya enviado, para
        recuperarla si la ficha se elimina y se reimporta. Una propuesta
        automática pendiente puede seguir al mismo hash al terminar un
        traslado, no una elección manual. Se desmarca «Incluir» en las filas
        presentes o sin ausencia fiable tras un envío, sin alterar el historial.

        ``reliable=False`` conserva la lista para proponer destinos, pero el
        estado remoto queda «sin comprobar»: una consulta truncada o fallida
        no puede afirmar que un torrent falte.
        """
        self.commit_edits()
        rejected = self._last_save_error
        previous_moves = self._moving if self._remote_server == self._server() else None
        self._detected_paths.clear()
        self._remote_torrents = torrents
        self._remote_snapshot = RemoteSnapshot(torrents)
        self._remote_server = self._server() if torrents is not None else ""
        self._remote_checked = (
            torrents is not None
            and reliable
            and len(torrents) <= MAX_REMOTE_TORRENTS
        )
        # La omisión en una respuesta incompleta no confirma el fin del traslado.
        moving = MovingContent(torrents)
        if (previous_moves is not None and torrents is not None and not moving.active
                and not (self._remote_checked and self._remote_snapshot.complete)):
            moving = previous_moves
        self._moving = moving
        if torrents is None or self._remote_checked:
            # Una fotografía nueva (o el cambio de servidor) sustituye a la
            # invalidación provocada por los envíos posteriores.
            self._sent_since_snapshot.clear()
        failed = not self._reload_sends()
        if not failed:
            failed = not self._reconcile_locks()
        if not failed:
            failed = not self._sync_destinations(previous_moves)
        self._render()
        if not failed and self._catalog is not None:
            self._summary()
        if rejected and not failed:
            # Un guardado automático de la consulta no debe tapar el rechazo.
            self._reject(rejected)

    def note_verified_torrent(self, server: str, torrent: dict) -> None:
        """Funde un torrent recién comprobado en la foto remota en memoria.

        No vuelve a consultar el servidor ni reescribe el historial: la
        verificación posterior al alta ya demostró la presencia. La foto se
        actualiza para que la siguiente propuesta la use de inmediato, sin
        esperar a «Actualizar». Solo surte efecto sobre el servidor activo de
        la foto; una identidad ya presente se sustituye, no se duplica.
        """
        if not isinstance(torrent, dict) or server != self._remote_server:
            return
        v1, v2 = torrent_identity(torrent)
        merged = []
        for entry in self._remote_torrents or ():
            if not isinstance(entry, dict):
                continue
            entry_v1, entry_v2 = torrent_identity(entry)
            if identities_match(v1, v2, entry_v1, entry_v2):
                continue
            merged.append(entry)
        merged.append(torrent)
        self._remote_torrents = merged
        self._remote_snapshot = RemoteSnapshot(merged)
        self._render()

    def note_verified_send(self, server: str, torrent: dict) -> None:
        """Retira la invalidación de presencia para un envío ya comprobado.

        La foto remota ya incluye el torrent (``note_verified_torrent``); esta
        limpieza evita que ``_sent_since_snapshot`` siga marcando la identidad
        como «sin comprobar» pese a la verificación posterior al alta. Solo
        surte efecto si la foto es fiable: sin ella, el estado no afirma
        presencia.
        """
        if not isinstance(torrent, dict):
            return
        v1, v2 = torrent_identity(torrent)
        self._sent_since_snapshot = [
            entry for entry in self._sent_since_snapshot
            if not (
                entry[0] == server
                and identities_match(entry[1], entry[2], v1, v2)
            )
        ]
        self._render()

    def close_catalog(self) -> None:
        if self._catalog is not None:
            self._catalog.close()
            self._catalog = None
