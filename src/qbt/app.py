"""Interfaz de revisión local, consulta y envío a qBittorrent."""

import ctypes
import sqlite3
import sys
import threading
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__

from PySide6.QtCore import QObject, QRunnable, QSettings, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .storage import StorageScan, associate
from .backup import BackupSources
from .catalog import Catalog, CatalogError, LocalRecord, _is_memory
from .config import (
    AppConfig,
    ConfigError,
    DirectoryConfig,
    load as load_config,
    save as save_config,
    validate_directories,
)
from .connection_dialog import ConnectionDialog, URL_PLACEHOLDER
from .destinations import (
    DestinationProposal, MovingContent, StorageTitleIndex, _file_destinations, _has_parent_reference,
    _join_path, _path_within, is_moving, propose_destination_with_confidence,
)
from .directory_browser import DirectoryBrowserDialog
from .directory_dialog import DirectoryConfigDialog
from .directory_index import (
    DEFAULT_INDEX_LIMITS,
    MAX_INDEX_WORKERS,
    DirectoryIndex,
    build_directory_index,
    merge_cached_entries,
    merge_indexes,
)
from .local_review import (
    LocalReviewPanel, RemoteTitleIndex, _remote_destination, _remote_save_path,
    _valid_destination, import_log_path_for,
)
from .instance_lock import (
    InstanceAlreadyActive,
    InstanceLock,
    InstanceLockError,
    instance_lock_path,
)
from .qbittorrent import QBittorrentAuthError, QBittorrentClient, QBittorrentError
from .restore import (
    RestoreError,
    RestoreRecoveryError,
    _abandon_restore_locked,
    apply_pending_restore,
    cancel_pending_restore,
    inspect_backup,
    pending_restore,
    prepare_restore,
    restore_cli_command,
    restore_directory,
    startup_recovery_hint,
)
from .style import HIGHLIGHTED_ACTION_QSS, TABLE_SELECTION_QSS
from .status import MAX_REMOTE_TORRENTS, RemoteSnapshot, identities_match
from .sync import synchronize
from .torrent import MAX_TORRENT_BYTES, TorrentError, identify_torrent

# Icono de la aplicación (logo .torrent incluido en el paquete).
ASSETS_DIR = Path(__file__).parent / "assets"
APP_ICON_PATH = ASSETS_DIR / "qbt-elrocho.png"
RESTORE_TITLE = "Restaurar copia"
FORCE_START_UNAVAILABLE_MESSAGE = (
    "«Forzar inicio» está activado pero no ha podido configurarse en el "
    "servidor, la actual versión Web API no lo permite."
)


def _load_app_icon() -> QIcon:
    """Devuelve el icono empaquetado; QIcon vacío si el recurso no está."""
    if APP_ICON_PATH.is_file():
        return QIcon(str(APP_ICON_PATH))
    return QIcon()


# Aceptación de la restauración: resumen y tres condiciones necesarias.
RESTORE_CONDITIONS = (
    "• La aplicación se cerrará, cuando vuelva a ejecutarla se aplicará y se guardará "
    "una copia previa verificada.",
    "• Cierre cualquier otra instancia de la aplicación o programa que utilice "
    "los archivos de la copia.",
    "• No se modificará ningún dato del servidor.",
)


def restore_acceptance_text(folder) -> str:
    """Texto breve del modal de aceptación, sin rutas ni detalles técnicos."""
    lines = [f"Se dispone a restaurar la copia: {Path(folder).name}", ""]
    lines.extend(RESTORE_CONDITIONS)
    return "\n".join(lines)


def ask_restore_acceptance(parent, text: str) -> bool:
    """Modal con aceptación explícita; Cancelar es la opción predeterminada.

    Los botones propios evitan el «Yes/No» en inglés de los botones estándar
    y dejan claro que aceptar restaura y cierra la aplicación.
    """
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle(RESTORE_TITLE)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(text)
    accept = box.addButton(
        "Restaurar y cerrar", QMessageBox.ButtonRole.AcceptRole
    )
    cancel = box.addButton("Cancelar", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    box.exec()
    return box.clickedButton() is accept


# Estilos y atributos nativos para limpiar el marco de Windows.
WTA_NONCLIENT = 1  # WINDOWTHEMEATTRIBUTETYPE
WTNCA_NODRAWICON = 0x00000002  # uxtheme: no pintar el icono del marco
GWL_EXSTYLE = -20
WS_EX_DLGMODALFRAME = 0x00000001
# SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE
CAPTION_FRAME_FLAGS = 0x0037


class _WtaOptions(ctypes.Structure):
    """WTA_OPTIONS con dos DWORD.

    Se usan c_uint32 explícitos porque wintypes.DWORD es c_ulong y fuera de
    Windows ocupa 8 bytes; la estructura debe medir 8 bytes en toda plataforma.
    """

    _fields_ = [("dwFlags", ctypes.c_uint32), ("dwMask", ctypes.c_uint32)]


def _windows_caption_supported() -> bool:
    """True solo con Win32 y el backend gráfico nativo de Qt."""
    return sys.platform == "win32" and QApplication.platformName() == "windows"


def _load_windows_api(library: str):
    """Carga una DLL de Windows; None si no existe (otra plataforma o error)."""
    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        return None
    try:
        return win_dll(library, use_last_error=True)
    except OSError:
        return None


def _remove_caption_icon_with_theme(handle: int) -> bool:
    """Pide a uxtheme que deje de dibujar el icono del marco nativo.

    WTNCA_NODRAWICON actúa sobre el dibujo del área no cliente, no sobre los
    iconos de la ventana: ICON_BIG queda intacto y la barra de tareas y
    Alt+Tab conservan el icono de la aplicación.
    """
    from ctypes import wintypes

    uxtheme = _load_windows_api("uxtheme")
    if uxtheme is None:
        return False
    try:
        set_attribute = uxtheme.SetWindowThemeAttribute
        set_attribute.argtypes = (wintypes.HWND, ctypes.c_uint,
                                  ctypes.POINTER(_WtaOptions), ctypes.c_uint)
        set_attribute.restype = ctypes.c_long
        options = _WtaOptions(WTNCA_NODRAWICON, WTNCA_NODRAWICON)
        return set_attribute(handle, WTA_NONCLIENT, ctypes.byref(options),
                             ctypes.sizeof(options)) == 0
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def _remove_caption_icon_with_modal_frame(handle: int) -> bool:
    """Respaldo sin temas: quita el hueco del icono con WS_EX_DLGMODALFRAME."""
    from ctypes import wintypes

    user32 = _load_windows_api("user32")
    if user32 is None:
        return False
    try:
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int,
                                          ctypes.c_long]
        user32.SetWindowLongW.restype = ctypes.c_long
        user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND,
                                       ctypes.c_int, ctypes.c_int,
                                       ctypes.c_int, ctypes.c_int,
                                       wintypes.UINT]
        user32.SetWindowPos.restype = wintypes.BOOL
        style = user32.GetWindowLongW(handle, GWL_EXSTYLE) or 0
        user32.SetWindowLongW(handle, GWL_EXSTYLE,
                              style | WS_EX_DLGMODALFRAME)
        return bool(user32.SetWindowPos(handle, None, 0, 0, 0, 0,
                                        CAPTION_FRAME_FLAGS))
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def _clear_windows_caption_text(handle: int) -> bool:
    """Vacía el texto del marco nativo; la cabecera interna ya lo muestra."""
    from ctypes import wintypes

    user32 = _load_windows_api("user32")
    if user32 is None:
        return False
    try:
        set_text = user32.SetWindowTextW
        set_text.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
        set_text.restype = wintypes.BOOL
        return bool(set_text(handle, ""))
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def _hide_windows_caption_icon(window: QWidget) -> bool:
    """Deja el marco nativo sin icono y sin texto.

    No envía WM_SETICON en ningún caso: los iconos de la ventana se conservan,
    de modo que la barra de tareas mantiene el icono de la aplicación.
    """
    if not _windows_caption_supported():
        return False
    handle = int(window.winId())
    # Primero se solicita al tema que no dibuje el icono; si la API falla,
    # se intenta el estilo de marco alternativo. Ambos requieren prueba visual.
    removed = _remove_caption_icon_with_theme(handle)
    if not removed:
        removed = _remove_caption_icon_with_modal_frame(handle)
    _clear_windows_caption_text(handle)
    return removed


QUERY_TIMEOUT = 6.0  # inactividad por operación de socket, no plazo total
# Persistencia de anchos de columna: solo geometría de la interfaz local.
ORGANIZATION = "el-rocho"
APPLICATION = "qbt-elrocho"
COLUMN_WIDTHS_GROUP = "column_widths"
# Versión del orden de columnas de la revisión local. Los anchos guardados por
# versiones anteriores a la 2 seguían el orden antiguo (Estado al final).
LOCAL_LAYOUT_VERSION = 3
LOCAL_LAYOUT_KEY = f"{COLUMN_WIDTHS_GROUP}/local_layout"
DEFAULT_COLUMN_WIDTHS = {
    # Orden de columnas: Archivo, Tipo, Título, Temporada, Confianza, Destino,
    # Estado, Incluir, Avisos, Orden.
    "local": (300, 110, 260, 90, 100, 280, 150, 70, 300, 70),
    "torrents": (360, 180, 100, 300),
    "directory": (540, 120, 140),
}
MIN_COLUMN_WIDTH = 1
MAX_COLUMN_WIDTH = 4000
CONNECTION_MODE_LABELS = {
    "offline": "Sin conexión",
    "local": "Red local",
    "remote": "Remoto",
}


def _connection_mode_text(mode: str) -> str:
    """Etiqueta breve del modo de conexión activo de la cabecera."""
    return f"Modo de conexión: {CONNECTION_MODE_LABELS.get(mode, mode)}"


IDLE_TORRENTS_TEXT = ""
IDLE_DIRECTORY_TEXT = ""
# Contexto de las validaciones locales de la pestaña «Archivos descargados»:
# se usa el prefijo para enrutar también los errores previos a la consulta.
DIRECTORY_CONTEXT = "directory:"


def validate_base_url(raw: str) -> str:
    """Normaliza y valida la URL base de la WebUI.

    Lanza ValueError con un mensaje apto para el usuario. urlsplit lanza
    ValueError con IPv6 mal formada o puertos fuera de rango, de modo que ese
    caso también se traduce aquí en vez de escapar como excepción en la GUI.
    """
    if any(ord(char) < 32 or ord(char) == 127 for char in raw):
        raise ValueError("URL no válida: no puede contener caracteres de control.")
    text = raw.strip()
    if not text:
        raise ValueError("URL no válida: escriba la dirección de la WebUI.")
    if any(char.isspace() for char in text):
        raise ValueError("URL no válida: no puede contener espacios.")
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        raise ValueError(
            "URL no válida: puerto o dirección IPv6 incorrectos."
        ) from None
    if parts.scheme not in {"http", "https"}:
        raise ValueError("URL no válida: use http:// o https:// con un host.")
    if not parts.hostname:
        raise ValueError("URL no válida: use http:// o https:// con un host.")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("URL no válida: el puerto debe estar entre 1 y 65535.")
    if parts.username is not None or parts.password is not None:
        raise ValueError("URL no válida: no se admiten credenciales en la URL.")
    if parts.query or parts.fragment:
        raise ValueError(
            "URL no válida: no se admite query ni fragmento; indique solo esquema, host y puerto."
        )
    return text.rstrip("/")


def _is_auth_error(error: object) -> bool:
    """Rechazo de autenticación/sesión, tenga o no ``status_code``.

    Algunos errores de login se construyen sin código HTTP; tratarlos como un
    fallo de rama ocultaría que la sesión ya no sirve. Por eso se comprueba el
    tipo además del 401/403.
    """
    if isinstance(error, QBittorrentAuthError):
        return True
    return getattr(error, "status_code", None) in {401, 403}


def _send_approval_changes(approved: LocalRecord, current: LocalRecord) -> str:
    """Describe los campos que invalidan la confirmación del usuario.

    Solo se comparan los campos que cambian lo que se envía o dónde: la
    identidad del torrent, el título, el destino y el servidor. Una copia
    releída no puede sustituir a la aprobada si alguno difiere; el envío se
    omite y se pide una nueva confirmación. Devuelve una cadena vacía si la
    versión vigente conserva lo aprobado.
    """
    fields = []
    if (approved.info_hash_v1, approved.info_hash_v2) != (
        current.info_hash_v1, current.info_hash_v2
    ):
        fields.append("la identidad")
    if approved.title != current.title:
        fields.append("el título")
    if approved.destination != current.destination:
        fields.append("el destino")
    if approved.server != current.server:
        fields.append("el servidor")
    if not fields:
        return ""
    verb = "cambió" if len(fields) == 1 else "cambiaron"
    changed = fields[0] if len(fields) == 1 else ", ".join(fields[:-1]) + " y " + fields[-1]
    return f"{verb} {changed}"


@dataclass(frozen=True)
class _SendOutcome:
    """Resultado de un envío: POST aplicado y verificación posterior al alta.

    ``force_start_applied`` conserva el valor devuelto por el cliente (``None``
    si no se pidió forzar). ``recovery`` distingue el reenvío detenido del alta
    normal. ``verified`` es ``True`` solo cuando una consulta por identidad
    posterior al alta confirmó el torrent exactamente una vez; ``path``,
    ``state`` y ``torrent`` son los declarados entonces. ``reason`` explica por
    qué no se confirmó (el POST pudo ser aceptado igualmente).
    """

    force_start_applied: bool | None
    recovery: bool
    verified: bool
    path: str | None = None
    state: str | None = None
    torrent: dict | None = None
    reason: str | None = None


_BIDI_CONTROLS = frozenset({
    "\u061c",
    "\u200e", "\u200f",
    "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
    "\u2066", "\u2067", "\u2068", "\u2069",
})


def _display_text(value: object, *, limit: int | None = 160) -> str:
    """Representación en una sola línea, sin controles ni marcas bidi.

    Los nombres y mensajes del servidor no son de fiar: un salto de línea o una
    secuencia de control podría falsear el informe modal o inyectar secuencias
    al copiarlo. Se escapan como texto visible en lugar de mostrarse crudos.
    """
    text = str(value)
    safe = []
    for char in text:
        code = ord(char)
        if char == "\n":
            safe.append("\\n")
        elif char == "\r":
            safe.append("\\r")
        elif char == "\t":
            safe.append("\\t")
        elif (
            code < 32
            or code == 127
            or 0x80 <= code <= 0x9F
            or char in _BIDI_CONTROLS
            or char in {"\u2028", "\u2029"}
        ):
            safe.append(f"\\u{code:04x}")
        else:
            safe.append(char)
    rendered = "".join(safe)
    if limit is not None and len(rendered) > limit:
        rendered = rendered[:limit] + "…"
    return rendered or "(vacío)"


_STATE_LABELS = {
    "downloading": "Descargando",
    "stalledDL": "Descargando (sin pares)",
    "metaDL": "Obteniendo metadatos",
    "forcedDL": "Descargando (forzado)",
    "queuedDL": "En cola",
    "pausedDL": "En pausa",
    "stoppedDL": "Detenido",
    "uploading": "Compartiendo",
    "stalledUP": "Compartiendo (sin pares)",
    "forcedUP": "Compartiendo (forzado)",
    "queuedUP": "En cola",
    "pausedUP": "Completado (en pausa)",
    "stoppedUP": "Completado (detenido)",
    "checkingDL": "Comprobando",
    "checkingUP": "Comprobando",
    "queuedForChecking": "En cola de comprobación",
    "moving": "Moviendo",
    "error": "Error",
    "missingFiles": "Faltan archivos",
    "unknown": "Desconocido",
}


def _format_size(size: int | None) -> str:
    if size is None:
        return "—"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            text = f"{value:.0f}" if unit == "B" else f"{value:.1f}"
            return f"{text} {unit}".replace(".", ",")
        value /= 1024
    return "—"


def _format_progress(progress: float | None) -> str:
    if progress is None:
        return "—"
    return f"{progress * 100:.1f} %".replace(".", ",")


def _review_findings(records, marked, torrents, index):
    from .duplicates import analyze

    files = [(_join_path(path, entry["name"]), entry.get("size"))
             for path, children in index.entries.items()
             for entry in children if entry["type"] == "file"]
    locations = {}
    analysis = analyze(records, torrents, files if index.roots else None, locations=locations)
    notes = {source: _display_text(text, limit=None) for source, text in analysis.items()}
    for source, paths in locations.items():
        if len(paths) > 1:
            notes[source] += " Varias ubicaciones posibles: " + _display_text(
                ", ".join(sorted(paths)[:4]), limit=None,
            )
    if not index.complete or not index.roots:
        for record in marked:
            notes[record.source] = (notes.get(record.source, "") +
                                    " · Inventario completo no comprobado").strip(" ·")
    return notes, locations


class _QuerySignals(QObject):
    storage_progress = Signal(int, int, int)
    succeeded = Signal(int, str, object)
    failed = Signal(int, str, object)
    finished = Signal(int)


class _QueryTask(QRunnable):
    """Consulta en segundo plano; la cancelación descarta el resultado tardío.

    La marca es cooperativa: el hilo actual no se interrumpe ni se destruye.
    La señal ``finished`` se emite siempre, también tras cancelar, para que la
    ventana sepa cuándo el grupo de hilos vuelve a estar libre.
    """

    def __init__(self, request_id: int, operation, context, signals: _QuerySignals) -> None:
        super().__init__()
        self.setAutoDelete(False)
        self.request_id = request_id
        self._operation = operation
        self._context = context
        self._signals = signals
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    @Slot()
    def run(self) -> None:
        try:
            result = self._operation()
        except QBittorrentError as exc:
            if not self._cancelled.is_set():
                self._signals.failed.emit(self.request_id, self._context, exc)
        except Exception:
            if not self._cancelled.is_set():
                self._signals.failed.emit(
                    self.request_id,
                    self._context,
                    "Error inesperado al consultar qBitTorrent",
                )
        else:
            if not self._cancelled.is_set():
                self._signals.succeeded.emit(self.request_id, self._context, result)
        finally:
            # Una operación de login captura la contraseña; no conservarla en
            # un QRunnable ya terminado mientras se procesan señales Qt.
            self._operation = None
            self._signals.finished.emit(self.request_id)


class _IndexSignals(QObject):
    progress = Signal(int, int, int, str)
    succeeded = Signal(int, object)
    failed = Signal(int, object)
    finished = Signal(int)


class _DirectoryIndexTask(QRunnable):
    """Índice recursivo en segundo plano con cancelación cooperativa.

    La operación recibe ``is_cancelled`` y un callback de progreso; así el
    recorrido comprueba la marca entre consultas sin interrumpir el hilo.
    """

    def __init__(self, request_id: int, operation, signals: _IndexSignals) -> None:
        super().__init__()
        self.setAutoDelete(False)
        self.request_id = request_id
        self._operation = operation
        self._signals = signals
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def _progress(self, path: str, directories_read: int, entry_count: int) -> None:
        if not self._cancelled.is_set():
            self._signals.progress.emit(
                self.request_id, directories_read, entry_count, path
            )

    @Slot()
    def run(self) -> None:
        operation = self._operation
        assert operation is not None
        try:
            result = operation(self._cancelled.is_set, self._progress)
        except Exception as exc:  # QBittorrentError o inesperado
            if not self._cancelled.is_set():
                self._signals.failed.emit(self.request_id, exc)
        else:
            # Se emite también tras cancelar: la ventana decide conservar el
            # índice anterior y muestra el resultado parcial como cancelado.
            self._signals.succeeded.emit(self.request_id, result)
        finally:
            self._operation = None
            self._signals.finished.emit(self.request_id)


class BatchProgressDialog(QDialog):
    """Diálogo modal de progreso del lote; no bloquea el bucle de eventos."""

    cancelled = Signal()

    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.setMinimumWidth(400)
        layout = QVBoxLayout(self)
        self.label = QLabel("Consultando…")
        self.label.setWordWrap(True)
        layout.addWidget(self.label)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        layout.addWidget(self.progress)
        cancel = QPushButton("Cancelar")
        cancel.clicked.connect(self.cancelled.emit)
        layout.addWidget(cancel, alignment=Qt.AlignmentFlag.AlignRight)

    def set_range(self, maximum: int) -> None:
        self.progress.setRange(0, maximum)

    def set_value(self, value: int) -> None:
        self.progress.setValue(value)

    def set_text(self, text: str) -> None:
        self.label.setText(text)

    def reject(self) -> None:
        # Esc o el aspa se interpretan como cancelación cooperativa; el diálogo
        # permanece hasta que termina la consulta en curso.
        self.cancelled.emit()


class ErrorDetailsDialog(QDialog):
    """Aviso modal propio con detalle copiable y un único botón «Entendido».

    Se usa para errores que aportan información accionable (ruta concreta y
    mensaje real). No se emplea para límites alcanzados ni cancelaciones: esos
    casos son resultados parciales, no fallos.
    """

    def __init__(self, title: str, summary: str, details: str,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.setModal(True)
        self.setMinimumSize(640, 360)
        self.resize(760, 420)
        self._copy_text = f"{summary}\n\n{details}".strip()
        layout = QVBoxLayout(self)
        self.summary_label = QLabel(summary)
        self.summary_label.setTextFormat(Qt.TextFormat.PlainText)
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)
        self.detail_edit = QPlainTextEdit(details)
        self.detail_edit.setReadOnly(True)
        self.detail_edit.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        layout.addWidget(self.detail_edit, 1)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.copy_button = QPushButton("Copiar")
        self.copy_button.setToolTip("Copia el resumen y el detalle al portapapeles.")
        self.copy_button.clicked.connect(self._copy)
        buttons.addWidget(self.copy_button)
        self.ok_button = QPushButton("Entendido")
        self.ok_button.setDefault(True)
        self.ok_button.clicked.connect(self.accept)
        buttons.addWidget(self.ok_button)
        layout.addLayout(buttons)

    def _copy(self) -> None:
        QApplication.clipboard().setText(self._copy_text)
        self.copy_button.setText("Copiado")


def _create_settings() -> QSettings:
    """Preferencias propias en INI dentro del perfil del usuario.

    IniFormat/UserScope permite localizar el fichero y aislarlo en pruebas;
    las claves de sistema no se mezclan (``setFallbacksEnabled(False)``).
    """
    settings = QSettings(
        QSettings.Format.IniFormat, QSettings.Scope.UserScope, ORGANIZATION, APPLICATION
    )
    settings.setFallbacksEnabled(False)
    return settings


def _valid_stored_widths(raw, defaults: tuple[int, ...]) -> tuple[int, ...]:
    """Devuelve anchos guardados solo si son una lista completa y plausible.

    Cualquier valor corrupto (texto, longitud distinta, cero, negativo o
    desmesurado) descarta el conjunto y conserva los anchos de fábrica.
    """
    if not isinstance(raw, (list, tuple)) or len(raw) != len(defaults):
        return defaults
    widths = []
    for value in raw:
        if isinstance(value, bool):
            return defaults
        if isinstance(value, int):
            width = value
        elif isinstance(value, str):
            try:
                width = int(value.strip())
            except ValueError:
                return defaults
        else:
            return defaults
        if not MIN_COLUMN_WIDTH <= width <= MAX_COLUMN_WIDTH:
            return defaults
        widths.append(width)
    return tuple(widths)


def _catalog_path_for(settings, catalog_path) -> Path | None:
    """Ruta del catálogo en disco, o ``None`` si vive en memoria.

    Repite la resolución que usa el panel de revisión local: sin ruta explícita
    el catálogo acompaña al archivo de preferencias; ``:memory:`` y las URI de
    SQLite no tienen archivo que copiar.
    """
    if catalog_path is None:
        if settings is None or not hasattr(settings, "fileName"):
            return None
        return Path(settings.fileName()).with_suffix(".sqlite3")
    text = str(catalog_path)
    if text in ("", ":memory:") or text.startswith("file:"):
        return None
    return Path(text).expanduser()


@dataclass(frozen=True)
class _Evidence:
    index: DirectoryIndex
    torrents: list[dict] | None
    snapshot: RemoteSnapshot
    moving: MovingContent
    live: bool


@dataclass
class _BatchProposals:
    storage: StorageTitleIndex
    remote: RemoteTitleIndex
    results: dict[tuple, tuple[DestinationProposal, str]] = field(default_factory=dict)


class _HistoryAwareReviewPanel(LocalReviewPanel):
    """Muestra la ubicación actual del catálogo sin ocultar el envío histórico.

    El destino auditado queda en el tooltip y nunca sustituye a una ubicación
    observada o corregida después. Los envíos aceptados sin auditoría se marcan
    «(no registrado)». Las propuestas solo modifican las fichas nuevas del lote.
    """

    review_notes = None

    _batch_evidence: _Evidence | None = None
    _batch_proposals: _BatchProposals | None = None

    def __init__(self, *args, **kwargs):
        self._proposal_notes = {}
        super().__init__(*args, **kwargs)

    def _evidence(self):
        if self._batch_evidence is not None:
            return self._batch_evidence
        server = self._server()
        roots = tuple(d.path for d in self._directories())
        if not server or not self._catalog:
            return None
        live = self._remote_server == server and self._remote_checked
        try:
            inventory = self._catalog.inventory
            cached = None if live else inventory.load(server)
            index = inventory.storage_index(server, roots)
            manual = self._dir_cache()
            if not index.entries and not index.failed_paths and isinstance(manual, DirectoryIndex):
                index = manual
        except (sqlite3.Error, ValueError, TypeError) as exc:
            raise CatalogError("No se pudo leer el inventario local.") from exc
        torrents = self._remote_torrents if live else (
            cached.rows if cached and cached.succeeded_at else None
        )
        return _Evidence(index, torrents, self._remote_snapshot if live else RemoteSnapshot(torrents),
                         self._moving if live else MovingContent(torrents), live)

    def _observed_import_destination(self, server, v1, v2, kind, sent):
        # Una observación antigua no es una entrada del inventario activo.
        if not self._batch_evidence:
            return None
        matches = self._batch_evidence.snapshot.matching(v1, v2)
        if self._batch_evidence.live and not self._batch_evidence.snapshot.complete:
            return None
        if len(matches) != 1 or is_moving(matches[0]):
            return None
        path = matches[0].get("save_path")
        if (sent and isinstance(path, str) and _valid_destination(path)
                and not _has_parent_reference(path)):
            return path or None
        return _remote_save_path(path, self._compatible_roots(kind, server)) or None

    def _proposed_destination(self, kind, title, season=None, exclude_source=None):
        try:
            evidence = self._evidence()
        except CatalogError:
            # Nunca sustituir una propuesta por una ruta del historial si
            # durante una edición no podemos consultar la caché.
            return DestinationProposal("", "baja")
        if not evidence:
            return super()._proposed_destination(kind, title, season, exclude_source)
        roots = tuple(self._directories())
        batch = self._batch_proposals
        # Solo se comparte la orientación por título. La identidad, las copias
        # físicas y los avisos se siguen resolviendo por cada original.
        key = (self._server(), roots, kind, title, season)
        if batch is None:
            result, reason = self._title_proposal(
                evidence, evidence.moving.filtered(evidence.index), evidence.torrents,
                roots, kind, title, season,
            )
        else:
            if key not in batch.results:
                batch.results[key] = self._title_proposal(
                    evidence, batch.storage, batch.remote, roots, kind, title, season,
                )
            result, reason = batch.results[key]
        if exclude_source:
            self._proposal_notes[self._server(), exclude_source] = (result.destination, reason)
        return result

    def _title_proposal(self, evidence, cache, torrents, roots, kind, title, season):
        remote = _remote_destination(torrents, kind, title, season, roots)
        if evidence.live and not evidence.snapshot.complete:
            remote = None
        if remote is not None and remote.confidence == "alta":
            result = remote
            reason = ("Torrent de la misma serie y temporada." if kind == "Serie" and season is not None
                      else "Torrent con título compatible.")
        elif files := _file_destinations(kind, title, roots, cache, season):
            result = DestinationProposal(files[0], "alta" if len(files) == 1 else "baja")
            reason = "Carpeta con archivos del mismo título."
        elif remote:
            result = remote
            reason = "Coincidencia aproximada o varias rutas de torrents."
        else:
            result = propose_destination_with_confidence(
                kind, title, roots, (), cache, season, self._server(),
            )
            fallback = propose_destination_with_confidence(
                kind, title, roots, (), None, season, self._server(),
            )
            reason = ("Carpeta existente con título compatible." if result != fallback
                      else "Regla de tipo y subcarpeta.")
        if not evidence.index.complete:
            reason += " Inventario físico incompleto."
        if not evidence.live:
            reason += " Lectura anterior o sin comprobar."
        return result, reason

    def _import_into_batch(self, files, imported, unchanged, outcomes, progress):
        self._batch_evidence = self._evidence()
        try:
            evidence = self._batch_evidence
            if evidence and len(files) > 1:
                self._batch_proposals = _BatchProposals(
                    StorageTitleIndex(evidence.moving.filtered(evidence.index)),
                    RemoteTitleIndex(evidence.torrents),
                )
            super()._import_into_batch(files, imported, unchanged, outcomes, progress)
            if self._batch_evidence:
                self._review_cached(set(imported), set(unchanged))
        finally:
            self._batch_proposals = None
            self._batch_evidence = None

    def _review_cached(self, new, unchanged):
        assert self._catalog is not None and self._batch_evidence is not None
        evidence = self._batch_evidence
        index, torrents = evidence.index, evidence.torrents
        records = self._visible_records()
        sources = new | unchanged
        marked = [r for r in records if r.source in sources and not r.error]
        if not marked or (not index.entries and torrents is None):
            return
        notes, locations = _review_findings(records, marked, torrents, index)
        self.review_notes = dict(self.review_notes or {})
        self._warning_snapshot = None
        for r in marked:
            self.review_notes[r.server, r.source] = (
                (r.info_hash_v1, r.info_hash_v2), notes.get(r.source, ""),
            )
            if (r.source in new and not self._is_sent(r)
                    and len(evidence.snapshot.matching(r.info_hash_v1, r.info_hash_v2)) > 1):
                self._catalog.save(replace(r, destination="", confidence="baja", included=False))
                continue
            paths = locations.get(r.source, set())
            self.set_detected_paths(r, paths)
            if (not paths or r.source not in new
                    or evidence.snapshot.has_identity(r.info_hash_v1, r.info_hash_v2)):
                continue
            choices, _ = self._row_paths(r)
            if index.complete and len(paths) == len(choices) == 1:
                updated = replace(r, destination=choices[0], confidence="archivo", included=False)
            else:
                updated = replace(r, destination="", confidence="baja", included=False)
            if updated != r:
                self._catalog.save(updated)

    def _review_note(self, record):
        note = (self.review_notes or {}).get((record.server, record.source))
        if note and note[0] == (record.info_hash_v1, record.info_hash_v2):
            return note[1]
        return None

    def _send_locked(self, record):
        return (super()._send_locked(record) or
                (self._review_note(record) is not None and self._remote_present(record) is None))

    def _warnings(self, record: LocalRecord) -> str:
        warning = super()._warnings(record)
        note = self._review_note(record)
        if note is not None and self._remote_present(record) is None:
            warning = f"Servidor no comprobado · {warning}".rstrip(" ·")
        if note:
            return f"Última revisión: {note} · {warning}".rstrip(" ·")
        return warning

    def _is_unrecorded(self, record: LocalRecord) -> bool:
        """Envío aceptado en esta sesión sin entrada en el historial."""
        return self._identity_in(
            self._unrecorded_sends, record.server,
            record.info_hash_v1, record.info_hash_v2,
        )

    def status(self, record: LocalRecord) -> str:
        text = super().status(record)
        if self._is_unrecorded(record) and self._sent_identity(record) is None:
            return f"{text} (no registrado)"
        return text

    def _render(self) -> None:
        super()._render()
        table = self.table
        # La tabla solo dibuja las filas del servidor activo; la misma ruta
        # puede existir en otro servidor con otro historial y no debe sustituir
        # a la fila visible al buscar por ruta.
        records = {
            record.source: record for record in self._records
            if record.server == self._server()
        }
        sorting_enabled = table.isSortingEnabled()
        table.setSortingEnabled(False)
        # Cambiar el texto de una celda no debe disparar el editor ni reordenar
        # las filas mientras se recorren.
        table.blockSignals(True)
        try:
            for row in range(table.rowCount()):
                source_item = table.item(row, 0)
                if source_item is None:
                    continue
                record = records.get(source_item.data(Qt.ItemDataRole.UserRole))
                if record is None:
                    continue
                sent = self._sent_identity(record)
                destination = table.cellWidget(row, 5)
                if isinstance(destination, QComboBox):
                    # La celda enseña el catálogo actualizado, nunca una ruta
                    # histórica que oculte movimientos observados después.
                    if sent is not None:
                        lines = [
                            "Destino del envío registrado: "
                            + _display_text(sent.destination, limit=None)
                        ]
                        if record.destination and record.confidence == "servidor":
                            lines.append(
                                "Última ubicación observada: "
                                + _display_text(record.destination, limit=None)
                            )
                        elif record.destination and record.confidence == "archivo":
                            lines.append("Propuesta por nombre y tamaño; integridad no comprobada.")
                        elif record.destination:
                            lines.append(
                                "Última ubicación guardada: "
                                + _display_text(record.destination, limit=None)
                            )
                        else:
                            lines.append(
                                "Sin ubicación observada: el destino del envío "
                                "no acredita dónde está hoy el torrent."
                            )
                        lines.append(
                            "Actualizar consulta la ubicación declarada por qBitTorrent; "
                            "no comprueba la existencia ni la integridad de sus archivos. "
                            "La edición local no mueve descargas."
                        )
                        note = "\n".join(lines)
                    else:
                        note = _display_text(record.destination, limit=None)
                    if self._remote_present(record) is True:
                        matches = self._remote_snapshot.matching(
                            record.info_hash_v1, record.info_hash_v2,
                        )
                        content = (matches[0].get("content_path")
                                   if len(matches) == 1 and not is_moving(matches[0]) else None)
                        if isinstance(content, str) and content:
                            note += (
                                "\nUbicación del contenido declarada por qBitTorrent: "
                                + _display_text(content, limit=None)
                            )
                    if record.confidence == "archivo":
                        note += "\nCaché: estructura y tamaños coincidentes; integridad no comprobada."
                    if record.confidence == "servidor":
                        note += "\nIdentidad coincidente en el inventario de torrents."
                    elif record.confidence == "manual":
                        note += "\nDestino elegido manualmente."
                    elif record.confidence != "archivo":
                        path, reason = self._proposal_notes.get((record.server, record.source), (None, ""))
                        if path == record.destination and path:
                            note += "\n" + reason
                        elif not record.destination:
                            note += "\nSin propuesta segura. Revise las ubicaciones y la cobertura."
                    if not self._remote_checked and "Lectura anterior" not in note:
                        note += "\nLectura anterior o sin comprobar. Pulse Actualizar."
                    destination.setToolTip(note)
                    editor = destination.lineEdit()
                    if editor is not None:
                        editor.setToolTip(note)
                if sent is None and self._is_unrecorded(record):
                    # El estado es la columna 6 tras mover «Estado» antes de
                    # «Incluir»; la 8 es «Avisos».
                    status_item = table.item(row, 6)
                    if status_item is not None:
                        status_item.setToolTip(
                            "El servidor aceptó el envío, pero no se pudo guardar "
                            "su historial; no consta como envío auditado."
                        )
        finally:
            table.blockSignals(False)
            table.setSortingEnabled(sorting_enabled)


class MainWindow(QMainWindow):
    def __init__(self, settings: QSettings | None = None, catalog_path=None) -> None:
        super().__init__()
        self._settings = settings if settings is not None else _create_settings()
        self._import_log_path = import_log_path_for(self._settings, catalog_path)
        self._config_path: Path | None = None
        self._catalog_path = _catalog_path_for(self._settings, catalog_path)
        self._app_config = AppConfig()
        self._config_load_error = ""
        self._setup_dialog: ConnectionDialog | None = None
        # Una solicitud de restauración preparada bloquea guardar el borrador,
        # consultar y enviar: el catálogo vigente será sustituido al arrancar.
        # Se detecta también en disco por si otra sesión la dejó pendiente.
        self._restore_pending = False
        if hasattr(self._settings, "fileName"):
            try:
                self._restore_pending = (
                    pending_restore(self._settings.fileName()) is not None
                )
            except (RestoreError, OSError):
                # Solicitud ilegible: se falla cerrado y no se toca nada.
                self._restore_pending = True
        self._client: QBittorrentClient | None = None
        self._capabilities = None
        self._setup_client: QBittorrentClient | None = None
        self._setup_capabilities = None
        if hasattr(self._settings, "fileName"):
            self._config_path = Path(self._settings.fileName()).with_suffix(".json")
            if self._config_path.exists():
                try:
                    self._app_config = load_config(self._config_path)
                except ConfigError as exc:
                    self._config_load_error = str(exc)
        initial_url = ""
        if self._app_config.base_url and self._app_config.connection_mode != "offline":
            try:
                initial_url = validate_base_url(self._app_config.base_url)
            except ValueError as exc:
                self._config_load_error = str(exc)
                self._app_config = AppConfig()
        self.setWindowTitle("")
        self.setWindowIcon(_load_app_icon())
        self.resize(1000, 780)
        self.busy = False
        self._closing = False
        self._cancel_requested = False
        self._active_id: int | None = None
        self._active_context: str | None = None
        self._storage_commit = Future()
        self._active_server = ""
        self._sync_at = None
        self._request_id = 0
        self._tasks: dict[int, _QueryTask] = {}
        self._batch = False
        self._pending: list[tuple] = []
        self._batch_outcomes: list[tuple] = []
        self._batch_dialog: BatchProgressDialog | None = None
        self._batch_total = 0
        self._batch_title = ""
        # Cancelar durante un lote de envío no interrumpe el POST ya iniciado:
        # se detiene el resto y el resultado en curso se audita al terminar.
        self._send_cancelled = False
        self._directory_cache: dict[str, list[dict]] = {}
        # Índice recursivo de solo lectura para el servidor activo. No sustituye
        # al caché del nivel inmediato: lo complementa como segunda evidencia.
        self._recursive_index: DirectoryIndex | None = None
        self._index_limits = DEFAULT_INDEX_LIMITS
        self._index_task: _DirectoryIndexTask | None = None
        self._index_request_id = 0
        self._indexing = False
        # Último detalle de error mostrado (título, resumen, detalle). Facilita
        # trazabilidad y pruebas sin depender del ciclo de vida del diálogo Qt.
        self._last_issue: tuple[str, str, str] | None = None
        self._issue_dialog: ErrorDetailsDialog | None = None
        # Registros del lote de envío activo (clave: ruta de origen), para
        # poder registrar el historial cuando llega el resultado de cada uno.
        self._review_cancel = threading.Event()
        self._review_result = None
        self._send_records: dict[str, LocalRecord] = {}
        self._recoveries = {}
        # Valor de «Forzar inicio» aprobado en la confirmación del lote activo.
        # Se congela al confirmar: cambiar la preferencia mientras se envía no
        # altera los envíos ya aprobados.
        self._send_force_start = False
        self._send_force_start_warning = False
        # Grupo propio (no el global) para que la ventana no arrastre trabajos
        # ajenos y para que el cierre no dependa de un waitForDone global.
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)

        central = QWidget()
        root = QVBoxLayout(central)

        header = QHBoxLayout()
        header.setSpacing(10)
        self.header_logo = QLabel()
        self.header_logo.setPixmap(_load_app_icon().pixmap(40, 40))
        self.header_logo.setAccessibleName("Logo de la aplicación")
        header.addWidget(self.header_logo)
        self.header_title = QLabel(f"Gestor archivos qBitTorrent — v{__version__}")
        header_font = self.header_title.font()
        header_font.setPointSizeF(header_font.pointSizeF() + 2)
        header_font.setBold(True)
        self.header_title.setFont(header_font)
        header.addWidget(self.header_title)
        header.addStretch(1)
        root.addLayout(header)

        local_group = _HistoryAwareReviewPanel(
            self._settings, self._directories, self._dir_cache, catalog_path,
            self._current_server, browser_opener=self._open_directory_browser,
            send_callback=self._preflight,
            restore_locked=self._restore_pending,
            force_start=self._app_config.force_start,
        )
        self.local_group = local_group
        local_group.force_start_check.toggled.connect(self._on_force_start_toggled)
        # Con una restauración preparada no se escribe en el catálogo local: se
        # sustituirá al arrancar y cualquier cambio de esta sesión se perdería.
        local_group.set_restore_locked(self._restore_pending)
        self.local_status_label = local_group.status_label
        self.send_button = local_group.send_button
        self.local_table = local_group.table
        self.local_table.horizontalHeader().setStretchLastSection(False)
        self.local_table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.local_table.setSortingEnabled(True)
        self.local_table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        for column, width in enumerate(DEFAULT_COLUMN_WIDTHS["local"]):
            self.local_table.setColumnWidth(column, width)

        # Barra de acciones consolidada en una sola fila dentro de la revisión
        # local: «Añadir archivos .torrent» y «Eliminar seleccionados» a la
        # izquierda, y tras el hueco flexible «Configurar» → «Actualizar» →
        # «Enviar a qBitTorrent» con «Forzar inicio». El panel ya no muestra
        # rótulo de sección: la barra abre el área. La actualización es única y
        # consulta torrents y todas las carpetas del servidor activo.
        self.main_actions_frame = local_group.actions_frame
        self.main_actions_row = local_group.button_row
        self.directory_config_button = QPushButton("Configurar")
        self.directory_config_button.setToolTip(
            "Conexión, copias de seguridad y carpetas de descarga.\n"
            + str(self._config_path or "Configuración en memoria")
        )
        self.directory_config_button.setAccessibleName("Configurar qBitTorrent, copias y carpetas")
        # Diseño solicitado: «Configurar» es el paso previo al envío y se
        # resalta con el mismo estilo que «Actualizar» y «Enviar».
        self.directory_config_button.setStyleSheet(HIGHLIGHTED_ACTION_QSS)
        self.directory_config_button.clicked.connect(self._open_connection_config)
        self.refresh_button = QPushButton("Actualizar")
        self.refresh_button.setStyleSheet(HIGHLIGHTED_ACTION_QSS)
        self.refresh_button.setToolTip(
            "Actualiza los torrents y todas las carpetas configuradas del "
            "servidor activo. Solo lectura."
        )
        self.refresh_button.setAccessibleName("Actualizar torrents y carpetas")
        self.refresh_button.clicked.connect(self.refresh_all)
        # Se insertan justo antes del envío para conservar el orden visual
        # aunque el panel cree sus botones primero; el índice se busca en la
        # fila en vez de fijarlo, para no depender del número de elementos.
        send_index = self.main_actions_row.indexOf(self.send_button)
        self.main_actions_row.insertWidget(send_index, self.directory_config_button)
        self.main_actions_row.insertWidget(send_index + 1, self.refresh_button)
        # El orden de tabulación sigue el orden visual de la fila: sin esto,
        # Qt usaría el orden de creación (envío antes que Configurar).
        QWidget.setTabOrder(local_group.add_button, local_group.remove_button)
        QWidget.setTabOrder(local_group.remove_button, self.directory_config_button)
        QWidget.setTabOrder(self.directory_config_button, self.refresh_button)
        QWidget.setTabOrder(self.refresh_button, self.send_button)
        QWidget.setTabOrder(self.send_button, local_group.force_start_check)
        root.addWidget(local_group, 1)

        remote_group = QGroupBox("Servidor qBitTorrent")
        self.remote_group = remote_group
        remote_layout = QVBoxLayout(remote_group)

        url_row = QHBoxLayout()
        url_row.addWidget(QLabel("URL de la WebUI:"))
        self.url_edit = QLineEdit(initial_url)
        self.url_edit.setPlaceholderText(URL_PLACEHOLDER)
        self.url_edit.textChanged.connect(self._on_url_changed)
        url_row.addWidget(self.url_edit, 1)
        self.version_button = QPushButton("Test conexión")
        self.version_button.clicked.connect(self.query_version)
        url_row.addWidget(self.version_button)
        self.cancel_button = QPushButton("Cancelar Test")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self.cancel_query)
        url_row.addWidget(self.cancel_button)
        remote_layout.addLayout(url_row)

        # Cabecera común: URL, versión y mensajes de conexión/validación de URL.
        self.connection_label = QLabel(_connection_mode_text(self._app_config.connection_mode))
        self.connection_label.setWordWrap(True)
        # Las rutas remotas pueden contener "<" o "&": nunca interpretar HTML.
        self.connection_label.setTextFormat(Qt.TextFormat.PlainText)
        remote_layout.addWidget(self.connection_label)
        self.config_status_label = QLabel()
        self.config_status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.config_status_label.setWordWrap(True)
        self.config_status_label.setToolTip(str(self._config_path or "Configuración en memoria"))
        self.config_status_label.hide()
        remote_layout.addWidget(self.config_status_label)
        if self._config_load_error:
            self._show_config_error(
                "No se pudo cargar la configuración. Se conserva el archivo sin modificar. "
                "Corrija o restaure una copia compatible y reinicie la aplicación. "
                + self._config_load_error
            )
        remote_layout.addSpacing(12)

        self.remote_tabs = QTabWidget()
        self.remote_tabs.setObjectName("remoteTabs")
        tab_font = self.remote_tabs.tabBar().font()
        tab_font.setPointSizeF(tab_font.pointSizeF() + 1.5)
        self.remote_tabs.tabBar().setFont(tab_font)
        self.remote_tabs.setStyleSheet(
            "QTabWidget#remoteTabs::pane {"
            " border: 1px solid palette(mid); border-radius: 4px; }"
            "QTabWidget#remoteTabs > QTabBar {"
            f" font-size: {tab_font.pointSizeF():g}pt; }}"
            "QTabWidget#remoteTabs > QTabBar::tab { padding: 8px 16px; }"
            "QTabWidget#remoteTabs > QTabBar::tab:selected {"
            " background: palette(highlight); color: palette(highlighted-text);"
            " font-weight: bold; }"
        )
        remote_layout.addWidget(self.remote_tabs, 1)

        torrents_page = QWidget()
        torrents_layout = QVBoxLayout(torrents_page)
        self._cached_torrents_note = ""
        self.torrents_status_label = QLabel(IDLE_TORRENTS_TEXT)
        self.torrents_status_label.setWordWrap(True)
        self.torrents_status_label.setTextFormat(Qt.TextFormat.PlainText)
        torrents_layout.addWidget(self.torrents_status_label)
        self.torrents_table = QTableWidget(0, 4)
        self.torrents_table.setHorizontalHeaderLabels(["Nombre", "Estado", "Progreso", "Destino"])
        self.torrents_table.horizontalHeader().setStretchLastSection(False)
        self.torrents_table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.torrents_table.setSortingEnabled(True)
        self.torrents_table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        for column, width in enumerate(DEFAULT_COLUMN_WIDTHS["torrents"]):
            self.torrents_table.setColumnWidth(column, width)
        self.torrents_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.torrents_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.torrents_table.setStyleSheet(TABLE_SELECTION_QSS)
        torrents_layout.addWidget(self.torrents_table, 1)
        self.remote_tabs.addTab(torrents_page, "Archivos .torrent")

        directory_page = QWidget()
        directory_layout = QVBoxLayout(directory_page)
        directory_row = QHBoxLayout()
        self.directory_buttons_row = directory_row
        # Las consultas de carpetas comparten el botón «Actualizar» superior.
        # Aquí quedan solo las acciones específicas del índice recursivo.
        directory_row.addStretch(1)
        # Acción expresa: el listado normal sigue siendo de un solo nivel. Este
        # botón lanza una lectura recursiva acotada, cancelable y de solo lectura.
        self.directory_index_button = QPushButton(
            "Consultar/Actualizar (recursiva tres niveles)"
        )
        self.directory_index_button.setToolTip(
            "Lee en segundo plano las carpetas y archivos del servidor desde las "
            f"rutas configuradas, con profundidad {self._index_limits.max_depth} "
            f"y hasta {format(self._index_limits.max_entries, ',').replace(',', ' ')} entradas. "
            "Sin límite específico de carpetas; "
            + (f"presupuesto de {self._index_limits.max_seconds:g} s entre peticiones. "
               if self._index_limits.max_seconds is not None else "sin límite global de tiempo. ")
            +
            "No crea, mueve ni borra nada. La cancelación se aplica entre "
            "peticiones y no interrumpe la petición HTTP ya iniciada."
        )
        self.directory_index_button.clicked.connect(self.query_directory_index)
        directory_row.addWidget(self.directory_index_button)
        self.index_cancel_button = QPushButton("Cancelar consulta")
        self.index_cancel_button.setToolTip(
            "Solicita cancelar entre peticiones; no interrumpe la petición HTTP "
            "en curso, que puede tardar hasta el timeout de la conexión."
        )
        self.index_cancel_button.clicked.connect(self.cancel_query)
        directory_row.addWidget(self.index_cancel_button)
        directory_layout.addLayout(directory_row)

        self.directory_status_label = QLabel(IDLE_DIRECTORY_TEXT)
        self.directory_status_label.setWordWrap(True)
        self.directory_status_label.setTextFormat(Qt.TextFormat.PlainText)
        directory_layout.addWidget(self.directory_status_label)

        # Estado propio del índice: sobrevive a las consultas de un nivel y deja
        # claro si es completo o parcial.
        self.directory_index_label = QLabel()
        self.directory_index_label.setWordWrap(True)
        self.directory_index_label.setTextFormat(Qt.TextFormat.PlainText)
        self.directory_index_label.hide()
        directory_layout.addWidget(self.directory_index_label)

        self.directory_cache_label = QLabel()
        self.directory_cache_label.setTextFormat(Qt.TextFormat.PlainText)
        self.directory_cache_label.hide()
        directory_layout.addWidget(self.directory_cache_label)
        self.directory_tabs = QTabWidget()
        self.directory_tabs.currentChanged.connect(self._directory_cache_note)
        self.directory_tabs.setObjectName("directoryTabs")
        # Las pestañas de cada carpeta pueden recolocarse arrastrándolas.
        self.directory_tabs.setMovable(True)
        self.directory_tables: dict[str, QTableWidget] = {}
        directory_layout.addWidget(self.directory_tabs, 1)
        self.remote_tabs.addTab(directory_page, "Archivos descargados")
        self._rebuild_directory_tabs()

        root.addWidget(remote_group, 1)
        self.setCentralWidget(central)
        self.table = self.local_table  # compatibilidad con la etapa anterior
        self._restore_column_widths()
        self._set_busy(False)
        self._show_cached_inventory()
        _hide_windows_caption_icon(self)

    def showEvent(self, event):
        super().showEvent(event)
        # Qt reaplica su icono al mostrar; el marco se vuelve a limpiar para
        # que no reaparezca el icono del título. La barra de tareas no cambia.
        if _windows_caption_supported():
            QTimer.singleShot(0, self._refresh_windows_caption)

    def _refresh_windows_caption(self):
        if self.isVisible():
            _hide_windows_caption_icon(self)

    # --- anchos de columna persistidos ----------------------------------

    def _table_groups(self) -> dict[str, list[QTableWidget]]:
        return {
            "local": [self.local_table],
            "torrents": [self.torrents_table],
            "directory": list(self.directory_tables.values()),
        }

    def _restore_column_widths(self) -> None:
        """Aplica los anchos guardados; si faltan o no son válidos, los de fábrica."""
        for name, tables in self._table_groups().items():
            defaults = DEFAULT_COLUMN_WIDTHS[name]
            raw = self._settings.value(f"{COLUMN_WIDTHS_GROUP}/{name}")
            if name == "local":
                raw = self._migrate_local_widths(raw, defaults)
            stored = _valid_stored_widths(raw, defaults)
            for table in tables:
                for column, width in enumerate(stored):
                    table.setColumnWidth(column, width)

    def _migrate_local_widths(self, raw, defaults) -> object:
        """Adapta anchos de órdenes anteriores al orden actual.

        Versiones previas tenían 5 columnas (sin Destino…Avisos), 8 (sin
        Estado) o 9 con Estado al final. Ahora Estado va entre Destino e
        Incluir; se reubica el ancho guardado en vez de descartarlo. La lista
        más larga que la actual no es una versión anterior y se deja intacta
        para que la validación la descarte.
        """
        if not isinstance(raw, (list, tuple)):
            return raw
        if len(raw) == 5:
            # 5 columnas: Archivo…Confianza; el resto son columnas nuevas.
            return list(raw) + list(defaults[5:])
        if len(raw) == 8:
            # Falta Estado y la nueva columna Orden.
            return list(raw[:6]) + [defaults[6]] + list(raw[6:]) + [defaults[9]]
        if len(raw) == 9:
            version_value = self._settings.value(LOCAL_LAYOUT_KEY, 1)
            if isinstance(version_value, str):
                try:
                    version = int(version_value.strip())
                except ValueError:
                    version = 1
            elif isinstance(version_value, int):
                version = version_value
            else:
                version = 1
            if version < 2:
                # Orden antiguo: … Destino, Incluir, Avisos, Estado.
                return [raw[0], raw[1], raw[2], raw[3], raw[4], raw[5],
                        raw[8], raw[6], raw[7], defaults[9]]
            return list(raw) + [defaults[9]]
        return raw

    def _save_column_widths(self) -> bool:
        """Guarda los anchos de las tres tablas y hace visible cualquier fallo.

        No silencia errores: si el fichero no se puede escribir, avisa con un
        diálogo modal y aun así permite cerrar la ventana.
        """
        failed = False
        try:
            for name, tables in self._table_groups().items():
                if not tables:
                    continue
                header = tables[0].horizontalHeader()
                self._settings.setValue(
                    f"{COLUMN_WIDTHS_GROUP}/{name}",
                    [header.sectionSize(column) for column in range(tables[0].columnCount())],
                )
            self._settings.setValue(LOCAL_LAYOUT_KEY, LOCAL_LAYOUT_VERSION)
            # sync() es quien escribe de verdad; el estado se consulta después.
            self._settings.sync()
            failed = self._settings.status() != QSettings.Status.NoError
        except Exception:
            # Nunca dejar el cierre a medias por un fallo inesperado del backend.
            failed = True
        if failed:
            QMessageBox.warning(
                self,
                "Anchos de columna no guardados",
                "No se pudieron guardar los anchos de las columnas. La revisión "
                "local y las consultas no se ven afectadas; la ventana se cerrará "
                "igualmente.",
            )
        return not failed

    # --- revisión local -------------------------------------------------

    def _current_server(self) -> str:
        """Servidor activo (URL base normalizada) o '' si no hay conexión.

        Es la clave con la que se asocian directorios y destinos del catálogo;
        cambiar de URL cambia la clave y deja de ofrecer los del servidor anterior.
        """
        if self._app_config.connection_mode == "offline" or not self._app_config.base_url:
            return ""
        try:
            return validate_base_url(self._app_config.base_url)
        except ValueError:
            return ""

    def _directories(self) -> list[DirectoryConfig]:
        """Directorios del servidor activo; los de otros servidores se ocultan."""
        server = self._current_server()
        return [directory for directory in self._app_config.directories
                if directory.server == server]

    def _dir_cache(self) -> object:
        """Caché de propuestas: índice recursivo vigente o nivel inmediato.

        El índice solo se usa si pertenece al servidor activo y a las mismas
        raíces configuradas; un cambio de URL o de carpetas lo invalida.
        """
        index = self._recursive_index
        if index is not None:
            roots = tuple(directory.path for directory in self._directories())
            if index.valid_for(self._current_server(), roots):
                return index
        return self._directory_cache

    def _make_directory_table(self) -> QTableWidget:
        table = QTableWidget(0, 3)
        table.setHorizontalHeaderLabels(["Nombre", "Tipo", "Tamaño"])
        table.horizontalHeader().setStretchLastSection(False)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        table.setSortingEnabled(True)
        table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        for column, width in enumerate(DEFAULT_COLUMN_WIDTHS["directory"]):
            table.setColumnWidth(column, width)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setStyleSheet(TABLE_SELECTION_QSS)
        return table

    def _rebuild_directory_tabs(self) -> None:
        self.directory_tabs.clear()
        self.directory_tables = {}
        for directory in self._directories():
            table = self._make_directory_table()
            self.directory_tables[directory.path] = table
            self.directory_tabs.addTab(table, directory.path)
        if not self._directories():
            self._show_neutral(
                "No hay directorios configurados para este servidor. "
                "Abra «Configurar».", DIRECTORY_CONTEXT
            )

    def _show_config_error(self, message: str) -> None:
        self.config_status_label.setText(message)
        self.config_status_label.show()

    def _store_config(self, updated: AppConfig) -> bool:
        if self._config_load_error:
            self._show_config_error(
                "No se puede guardar la configuración: se conserva el archivo original. "
                "Corríjalo o restaure una copia compatible y reinicie la aplicación."
            )
            return False
        if self._config_path is not None:
            try:
                save_config(updated, self._config_path)
            except ConfigError as exc:
                self._show_config_error(f"No se pudo guardar la configuración: {exc}")
                return False
        self._app_config = updated
        self.config_status_label.clear()
        self.config_status_label.hide()
        return True

    def _on_force_start_toggled(self, enabled: bool) -> None:
        """Persiste la preferencia al cambiarla desde la revisión local."""
        if enabled == self._app_config.force_start:
            return
        checkbox = self.local_group.force_start_check
        if self._restore_pending:
            self._show_config_error(
                "No se puede cambiar «Forzar inicio» mientras haya una "
                "restauración preparada."
            )
            checkbox.blockSignals(True)
            checkbox.setChecked(self._app_config.force_start)
            checkbox.blockSignals(False)
            return
        updated = replace(self._app_config, force_start=enabled)
        if not self._store_config(updated):
            checkbox.blockSignals(True)
            checkbox.setChecked(self._app_config.force_start)
            checkbox.blockSignals(False)

    def _folder_tab_changed(self, index: int) -> None:
        dialog = self._setup_dialog
        if dialog is None or dialog.tabs.widget(index) is not dialog.folders:
            return
        try:
            url = ("" if dialog.mode_combo.currentData() == "offline"
                   else validate_base_url(dialog.url_edit.text()))
            self._check_folder_server(dialog, url)
        except ValueError as exc:
            dialog.tabs.setCurrentIndex(0)
            dialog.status_label.setText(str(exc))
            return
        editor = dialog.directory_editor
        if editor is not None:
            if editor.server == url:
                return
            dialog.folder_layout.removeWidget(editor)
            editor.hide()
            editor.deleteLater()
        dialog.folder_error.clear()
        dialog.directory_editor = DirectoryConfigDialog(
            [item for item in self._app_config.directories if item.server == url],
            dialog.folders, server=url, embedded=True,
            browser_opener=self._browse_setup_folder if url else None,
        )
        dialog.folder_layout.addWidget(dialog.directory_editor, 1)

    def _check_folder_server(self, dialog: ConnectionDialog, url: str) -> None:
        editor = dialog.directory_editor
        if editor is not None and editor.server != url:
            original = tuple(d for d in self._app_config.directories if d.server == editor.server)
            if editor.draft() != original:
                raise ValueError(
                    "Hay cambios de carpetas de otro servidor. Vuelva a la conexión anterior "
                    "para guardarlos o cierre sin guardar antes de cambiar de servidor."
                )

    def _browse_setup_folder(self, initial_path: str) -> str | None:
        dialog = self._setup_dialog
        if dialog is None or dialog.directory_editor is None or self.busy or self._closing:
            return None
        server = dialog.directory_editor.server
        if not server:
            return None
        if (self._setup_client is not None and self._setup_capabilities is not None
                and self._setup_client.base_url == server):
            client = self._setup_client
        elif dialog.auth_check.isChecked():
            dialog.tabs.setCurrentIndex(0)
            dialog.status_label.setText("Compruebe el acceso antes de examinar las carpetas.")
            return None
        elif self._client is not None and self._client.base_url == server:
            client = self._client
        else:
            # Un borrador no sustituye ni invalida la sesión activa.
            client = QBittorrentClient(server, timeout=QUERY_TIMEOUT)
        return self._browse_with_client(client, dialog, initial_path)

    def _open_directory_browser(self, initial_path: str = "") -> str | None:
        """Abre el navegador de carpetas del servidor activo y devuelve la ruta elegida."""
        if self.busy or self._closing:
            return None
        server = self._current_server()
        if not server:
            QMessageBox.information(
                self,
                "Sin conexión",
                "Configure una conexión a qBitTorrent para examinar las carpetas del servidor.",
            )
            return None
        client = self._client_for_url(server)
        return self._browse_with_client(client, self, initial_path)

    @staticmethod
    def _browse_with_client(client, parent, initial_path: str) -> str | None:
        dialog = DirectoryBrowserDialog(client, parent, initial_path=initial_path)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            chosen = dialog.selected_path()
        else:
            chosen = None
        dialog.deleteLater()
        return chosen

    def add_files(self) -> None:
        self.local_group.choose_files()

    def import_files(self, files: list[str]) -> None:
        if self._restore_pending:
            QMessageBox.warning(
                self,
                RESTORE_TITLE,
                "Hay una restauración preparada. No se añaden archivos ni se "
                "modifica el catálogo hasta aplicarla o cancelarla: esos "
                "cambios se perderían al sustituirlo en el siguiente arranque.",
            )
            return
        self.local_group.import_files(files)

    # --- consultas remotas ---------------------------------------------

    def _label_for_context(self, context: str) -> QLabel:
        """Etiqueta de origen de la consulta, no la pestaña visible al responder."""
        if context == "preflight":
            return self.local_status_label
        if context == "setup_access" and self._setup_dialog is not None:
            return self._setup_dialog.status_label
        if context == "torrents":
            return self.torrents_status_label
        if context.startswith("directory:"):
            return self.directory_status_label
        if context.startswith("send:"):
            return self.local_status_label
        return self.connection_label

    def _show(self, label: QLabel, style: str, message: str) -> None:
        if label is self.torrents_status_label and self._cached_torrents_note:
            message = (message + " " + self._cached_torrents_note).strip()
        label.setStyleSheet(style)
        label.setText(message)

    def _show_error(self, message: str, context: str = "version") -> None:
        self._show(self._label_for_context(context), "color: #b00020;", f"Error: {message}")

    def _show_status(self, message: str, context: str = "version") -> None:
        self._show(self._label_for_context(context), "color: #1a7f37;", message)

    def _show_neutral(self, message: str, context: str = "version") -> None:
        self._show(self._label_for_context(context), "", message)

    def _show_warning(self, message: str, context: str = "version") -> None:
        """Aviso no destructivo: algo se omitió y el usuario debe saberlo."""
        self._show(self._label_for_context(context), "color: #9a6700;", message)

    def _set_index_label(self, message: str, style: str = "") -> None:
        """Estado del índice recursivo, separado de las consultas de un nivel."""
        label = self.directory_index_label
        label.setStyleSheet(style)
        label.setText(message)
        label.setVisible(bool(message))

    def _index_message(self, index: DirectoryIndex) -> str:
        """Resumen breve y honesto: un índice truncado nunca se llama completo."""
        state = "completo" if index.complete else "parcial"
        text = (
            f"Índice {state}: {index.directories_read} carpeta(s), "
            f"{index.folder_count} subcarpeta(s) y {index.file_count} archivo(s)."
        )
        if not index.complete:
            text += " " + "; ".join(index.incomplete_reasons) + "."
        text += f" Duración de la última pasada: {index.elapsed_seconds:.1f} s."
        return text

    def _show_issue_dialog(self, title: str, summary: str, details: str) -> None:
        """Muestra un error accionable en una ventana modal propia."""
        self._last_issue = (title, summary, details)
        if self._closing:
            return
        dialog = ErrorDetailsDialog(title, summary, details, self)
        self._issue_dialog = dialog
        try:
            dialog.exec()
        finally:
            self._issue_dialog = None
            dialog.deleteLater()

    def _index_issue_details(self, index: DirectoryIndex) -> str:
        """Detalle con la ruta y el mensaje real de cada carpeta fallida."""
        lines = [
            f"Servidor: {_display_text(index.server or '(sin conexión)', limit=None)}",
            "Rutas configuradas: " + (", ".join(_display_text(root, limit=None) for root in index.roots) or "(ninguna)"),
        ]
        if index.failures:
            lines.extend(("", "Carpetas que no se pudieron leer:"))
            for path, error in index.failures:
                lines.extend((
                    _display_text(path, limit=None),
                    f"  {_display_text(error, limit=4096)}",
                ))
        extras = []
        if index.unsafe_names:
            shown = ", ".join(
                _display_text(name) for name in index.unsafe_names[:10]
            )
            remaining = len(index.unsafe_names) - 10
            if remaining > 0:
                shown += f" … (+{remaining} más)"
            extras.append(
                f"Nombres omitidos por seguridad ({len(index.unsafe_names)}): "
                + shown
            )
        if index.invalid_entries:
            extras.append(
                f"Entradas no válidas omitidas: {index.invalid_entries}"
            )
        if extras:
            lines.extend(("", *extras))
        return "\n".join(lines)

    def _show_index_failures(self, index: DirectoryIndex) -> None:
        """Un fallo de rama es interesante: se detalla sin confundirlo con un límite."""
        if not index.failures or self._closing:
            return
        count = len(index.failures)
        summary = (
            f"{count} carpeta(s) no se pudieron leer; el resto del índice sí se "
            "conserva. Revisa las rutas y el error para decidir si reintentar."
        )
        self._show_issue_dialog(
            "Errores al leer carpetas del índice",
            summary,
            self._index_issue_details(index),
        )

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        offline = self._app_config.connection_mode == "offline"
        remote_available = (
            self._capabilities is None
            or self._capabilities.torrents
            or self._capabilities.directories
        )
        self.refresh_button.setEnabled(not busy and not offline and remote_available)
        for button in (self.version_button, self.directory_index_button):
            button.setEnabled(not busy and not offline)
        if self._capabilities is not None:
            self.directory_index_button.setEnabled(
                not busy and not offline and self._capabilities.directories
            )
        self.directory_config_button.setEnabled(not busy)
        # Tras pedir la cancelación el botón se apaga, pero la ventana sigue
        # ocupada hasta que el hilo termina: nunca hay dos trabajos a la vez.
        self.cancel_button.setEnabled(busy and not self._cancel_requested)
        self.index_cancel_button.setEnabled(
            self._indexing and not self._cancel_requested
        )
        self.url_edit.setEnabled(not busy and not offline)
        # El envío necesita el catálogo (para leer revisiones y auditar) además
        # de una conexión; sin catálogo el panel ya dejó el botón deshabilitado.
        self.send_button.setEnabled(
            not busy and not offline and self.local_group._catalog is not None
        )
        self.local_group.add_button.setEnabled(
            not busy and not self._restore_pending and self.local_group._catalog is not None
        )
        if self._setup_dialog is not None:
            self._setup_dialog.set_busy(busy)

    def _persist_url(self, raw: str) -> bool:
        """Guarda la URL si es válida; una URL incompleta o inválida no se escribe."""
        try:
            normalized = validate_base_url(raw)
        except ValueError:
            return False
        if normalized == self._app_config.base_url:
            return True
        updated = replace(self._app_config, base_url=normalized)
        return self._store_config(updated)

    def _reset_connection(self) -> None:
        if self._client is not None:
            self._client.clear_session()
        self._client = None
        self._capabilities = None
        self._recursive_index = None
        self._set_index_label("")
        self.local_group.set_remote_torrents(None)
        self._cached_torrents_note = ""
        self.torrents_table.setRowCount(0)
        self._directory_cache.clear()
        for table in self.directory_tables.values():
            table.setRowCount(0)
        self._show_neutral(IDLE_TORRENTS_TEXT, "torrents")
        self._show_neutral(IDLE_DIRECTORY_TEXT, DIRECTORY_CONTEXT)

    def _on_url_changed(self, text: str) -> None:
        """Cambiar de servidor invalida los datos del anterior."""
        if self._closing:
            return
        had_rows = bool(self.torrents_table.rowCount() or any(
            table.rowCount() for table in self.directory_tables.values()
        ))
        had_index = self._recursive_index is not None
        self._persist_url(text)
        self._reset_connection()
        self._rebuild_directory_tabs()
        self._restore_column_widths()
        self._set_busy(self.busy)
        if self.busy:
            self.cancel_query()
            return
        if had_rows or had_index:
            message = (
                "URL cambiada: se han descartado los resultados del servidor anterior."
            )
            if had_index:
                message += " También se descartó su índice recursivo."
            self._show_neutral(message + " Consulte de nuevo en la pestaña correspondiente.")
        else:
            self._show_neutral(_connection_mode_text(self._app_config.connection_mode))

    def _client_for_url(self, base_url: str) -> QBittorrentClient:
        if self._client is None or self._client.base_url != base_url:
            if self._client is not None:
                self._client.clear_session()
            self._client = QBittorrentClient(base_url, timeout=QUERY_TIMEOUT)
            self._capabilities = None
        return self._client

    def _discard_setup_session(self) -> None:
        if self._setup_client is not None:
            self._setup_client.clear_session()
        self._setup_client = None
        self._setup_capabilities = None

    def _check_access(self) -> None:
        dialog = self._setup_dialog
        if (dialog is None or self.busy or self._closing
                or dialog.mode_combo.currentData() == "offline"):
            return
        self._discard_setup_session()
        try:
            url = validate_base_url(dialog.url_edit.text())
        except ValueError as exc:
            dialog.status_label.setText(str(exc))
            return
        use_auth = dialog.auth_check.isChecked()
        username, password = dialog.username_edit.text(), dialog.password_edit.text()
        if use_auth and (not username or not password):
            dialog.status_label.setText("Indique usuario y contraseña para comprobar el acceso.")
            return
        candidate = QBittorrentClient(url, timeout=QUERY_TIMEOUT)
        self._setup_client = candidate
        # El formulario no retiene la contraseña tras iniciar la petición.
        dialog.password_edit.blockSignals(True)
        try:
            dialog.password_edit.clear()
        finally:
            dialog.password_edit.blockSignals(False)

        def check(client):
            if use_auth:
                client.login(username, password)
            return client.capabilities()

        self._dispatch_query(check, "setup_access", "Comprobando acceso y funciones…", candidate)

    def _start_query(self, operation, context: str, busy_text: str) -> None:
        if self.busy or self._closing or self._app_config.connection_mode == "offline":
            return
        if self._restore_pending:
            self._show_neutral(
                "Hay una restauración preparada; no se consultan datos hasta "
                "aplicarla o cancelarla."
            )
            return
        try:
            base_url = validate_base_url(self.url_edit.text())
        except ValueError as exc:
            self._show_error(str(exc), context)
            return
        client = self._client_for_url(base_url)
        self._dispatch_query(operation, context, busy_text, client)

    def _dispatch_query(self, operation, context: str, busy_text: str,
                        client: QBittorrentClient) -> None:
        self._request_id += 1
        request_id = self._request_id
        signals = _QuerySignals()
        signals.succeeded.connect(self._on_success)
        signals.failed.connect(self._on_failure)
        signals.finished.connect(self._on_finished)
        if context == DIRECTORY_CONTEXT:
            signals.storage_progress.connect(self._storage_progress)
            commit = self._storage_commit = Future()
            at = self._sync_at
            torrents = self.local_group._remote_torrents if at else None
            catalog = self.local_group._catalog
            path = catalog.path if catalog and not self._restore_pending else None
            cancel = self._review_cancel
            records = self.local_group._visible_records()
            reviewed = [r for r in records if self.local_group._review_note(r) is not None]

            def progress(_path, folders, entries):
                if folders == 1 or folders % 10 == 0:
                    signals.storage_progress.emit(request_id, folders, entries)

            def work():
                index = operation(client, progress)
                if cancel.is_set() or index.cancelled:
                    return None
                scan = associate(index, torrents, at)
                notes, locations = _review_findings(records, reviewed, torrents, scan.index) if reviewed else ({}, {})
                if not path or _is_memory(path):
                    return scan, reviewed, notes, locations
                try:
                    worker = Catalog(path)
                    try:
                        scan = worker.inventory.publish_storage(
                            scan, cancelled=cancel.is_set, begin_commit=commit.set_running_or_notify_cancel,
                        )
                        return scan, reviewed, notes, locations
                    finally:
                        worker.close()
                except (CatalogError, ValueError, sqlite3.Error, OverflowError) as exc:
                    raise QBittorrentError("No se pudo guardar el inventario físico.") from exc
        else:
            def work():
                return operation(client)
        task = _QueryTask(request_id, work, context, signals)
        self._tasks[request_id] = task
        self._active_id = request_id
        # El contexto se captura al iniciar: los mensajes posteriores vuelven a
        # la pestaña de origen aunque el usuario cambie de pestaña entretanto.
        self._active_context = context
        self._active_server = client.base_url
        self._cancel_requested = False
        self._set_busy(True)
        self._show_status(busy_text, context)
        self._pool.start(task)

    def query_version(self) -> None:
        self._start_query(
            lambda client: client.version(), "version", "Consultando versión de qBitTorrent…"
        )

    def query_torrents(self) -> None:
        if self._capabilities is not None and not self._capabilities.torrents:
            self._show_error("La Web API no es compatible con esta consulta.", "torrents")
            return
        self._start_query(
            lambda client: client.torrents_info(include_files=False),
            "torrents",
            "Consultando torrents (solo lectura)…",
        )

    def _refresh_items(self) -> list[tuple]:
        """Consultas de la actualización unificada, según capacidades.

        Un recorrido compartido por todas las raíces mantiene el presupuesto
        global y evita volver a consultar el primer nivel.
        """
        capabilities = self._capabilities
        items = []
        self._sync_at = None
        cancel = self._review_cancel = threading.Event()
        if capabilities is None or capabilities.torrents:
            items.append((
                "torrents",
                lambda client: synchronize(client, cancel.is_set),
                "Consultando torrents (solo lectura)…",
            ))
        roots = tuple(d.path for d in self._directories())
        if roots and (capabilities is None or capabilities.directories):
            # El botón manual conserva sus tres niveles. La sincronización
            # alcanza árboles profundos con el mismo presupuesto de tiempo y filas.
            limits = replace(self._index_limits, max_depth=32)

            def scan(client, progress):
                return build_directory_index(
                    client, roots, server=client.base_url, limits=limits,
                    is_cancelled=cancel.is_set, on_progress=progress, max_workers=MAX_INDEX_WORKERS,
                )

            items.append((DIRECTORY_CONTEXT, scan, "Consultando almacenamiento…"))
        return items

    def _report_no_refresh_items(self) -> None:
        """Informa de un lote vacío en vez de lanzarlo en silencio.

        ``_refresh_items`` solo queda vacío cuando la lista de torrents no es
        compatible y, además, o las carpetas tampoco lo son o no hay ninguna
        configurada. Sin este aviso, el diálogo de progreso se abriría con un
        total de cero y terminaría sin decir nada al usuario.
        """
        capabilities = self._capabilities
        directories_supported = capabilities is None or capabilities.directories
        if directories_supported and not self._directories():
            # La API admite directorios: la falta de carpetas es una decisión
            # del usuario, no una carencia del servidor.
            self._show_warning(
                "La Web API no es compatible con la lista de torrents y no "
                "hay carpetas configuradas que actualizar. Abra «Configurar» "
                "para añadir una carpeta.",
                "torrents",
            )
            return
        self._show_error(
            "La Web API no es compatible con las consultas de torrents ni de "
            "directorios.",
            "torrents",
        )

    def refresh_all(self) -> None:
        self._refresh("Actualizar")

    def _refresh(self, title: str) -> None:
        """Actualiza torrents y todas las carpetas del servidor activo.

        Sustituye a los dos botones de consulta de las pestañas. Un único lote
        de solo lectura mantiene el orden y comparte la sesión y la
        cancelación. Si no hay carpetas configuradas, actualiza los torrents.
        Si además la lista de torrents no es compatible, avisa de que no hay
        nada que actualizar sin atribuir la falta de carpetas a la API.
        """
        if self.busy or self._closing or self._app_config.connection_mode == "offline":
            return
        if self._restore_pending:
            self._show_neutral(
                "Hay una restauración preparada; no se consultan datos hasta "
                "aplicarla o cancelarla."
            )
            return
        try:
            validate_base_url(self.url_edit.text())
        except ValueError as exc:
            self._show_error(str(exc), "torrents")
            return
        items = self._refresh_items()
        if not items:
            self._report_no_refresh_items()
            return
        if self._capabilities is not None:
            if not self._capabilities.directories:
                self._show_warning(
                    "La Web API no es compatible con el listado de directorios: "
                    "se actualizan solo los torrents.",
                    DIRECTORY_CONTEXT,
                )
            if not self._capabilities.torrents:
                self._show_warning(
                    "La Web API no es compatible con la lista de torrents: se "
                    "actualizan solo las carpetas.",
                    "torrents",
                )
        self._run_batch(items, title)

    def query_directories(self) -> None:
        if self._capabilities is not None and not self._capabilities.directories:
            self._show_error(
                "La Web API no es compatible con el listado de directorios con metadatos.",
                DIRECTORY_CONTEXT,
            )
            return
        if self.busy or self._closing or self._app_config.connection_mode == "offline":
            return
        try:
            validate_base_url(self.url_edit.text())
        except ValueError as exc:
            self._show_error(str(exc), DIRECTORY_CONTEXT)
            return
        paths = [directory.path for directory in self._directories()]
        if not paths:
            self._show_error(
                "No hay directorios configurados para este servidor. "
                "Abra «Configurar».", DIRECTORY_CONTEXT
            )
            return
        items = [
            (f"directory:{path}",
             (lambda client, path=path: client.directory_content(path, with_metadata=True)),
             f"Consultando el nivel inmediato de {path}…")
            for path in paths
        ]
        self._run_batch(items, "Consultar directorios")

    def query_directory_index(self) -> None:
        """Construye el índice recursivo acotado del servidor activo.

        Es una acción expresa distinta de «Consultar/Actualizar», que sigue
        listando un solo nivel. El recorrido ocurre en el hilo de consultas, así
        que la interfaz sigue respondiendo y el botón de cancelar queda activo.
        """
        if self._capabilities is not None and not self._capabilities.directories:
            self._show_error(
                "La Web API no es compatible con el listado de directorios con metadatos.",
                DIRECTORY_CONTEXT,
            )
            return
        if self.busy or self._closing or self._indexing:
            return
        if self._app_config.connection_mode == "offline":
            return
        try:
            validate_base_url(self.url_edit.text())
        except ValueError as exc:
            self._show_error(str(exc), DIRECTORY_CONTEXT)
            return
        server = self._current_server()
        roots = tuple(directory.path for directory in self._directories())
        if not roots:
            self._show_error(
                "No hay directorios configurados para este servidor. "
                "Abra «Configurar».",
                DIRECTORY_CONTEXT,
            )
            return
        client = self._client_for_url(server)
        self._last_issue = None
        self._index_request_id += 1
        request_id = self._index_request_id
        signals = _IndexSignals()
        signals.progress.connect(self._on_index_progress)
        signals.succeeded.connect(self._on_index_success)
        signals.failed.connect(self._on_index_failure)
        signals.finished.connect(self._on_index_finished)
        limits = self._index_limits

        def operation(is_cancelled, progress):
            # Sin caché: el índice debe reflejar el estado actual del servidor.
            return build_directory_index(
                client, roots, server=server, limits=limits,
                is_cancelled=is_cancelled, on_progress=progress,
            )

        task = _DirectoryIndexTask(request_id, operation, signals)
        self._index_task = task
        self._indexing = True
        self._cancel_requested = False
        self._set_busy(True)
        self._set_index_label(
            f"Creando índice recursivo de {len(roots)} ruta(s)… "
            f"Profundidad {limits.max_depth}, máximo {format(limits.max_entries, ',').replace(',', ' ')} "
            "entradas. "
            + (f"Presupuesto: {limits.max_seconds:g} s entre peticiones. "
               if limits.max_seconds is not None else "Sin límite global de tiempo. ")
            +
            "La cancelación se aplica entre peticiones: no interrumpe la "
            "petición en curso."
        )
        self._pool.start(task)

    def _on_index_progress(self, request_id: int, directories_read: int,
                           entry_count: int, path: str) -> None:
        if (
            request_id != self._index_request_id
            or not self._indexing
            or self._cancel_requested
        ):
            return
        self._set_index_label(
            f"Indexando… {directories_read} carpeta(s), {entry_count} entrada(s). "
            f"Última: {path}"
        )

    def _on_index_success(self, request_id: int, index: DirectoryIndex) -> None:
        if request_id != self._index_request_id:
            return
        if self._cancel_requested or index.cancelled:
            self._set_index_label(
                f"Índice cancelado tras leer {index.directories_read} carpeta(s). "
                "La cancelación se aplicó entre peticiones; la petición activa "
                "terminó sin interrumpirse. No se actualizó el índice anterior: "
                "los destinos siguen usando la evidencia previa.",
                "color: #9a6700;",
            )
            return
        # Los fallos que interesan al usuario son los de esta pasada; los del
        # índice anterior se conservan para búsquedas, pero no deben reabrir un
        # modal cuando la pasada nueva solo alcanzó un límite.
        fresh = index
        roots = tuple(directory.path for directory in self._directories())
        if index.server != self._current_server() or index.roots != roots:
            self._set_index_label(
                "Índice descartado: el servidor o las rutas configuradas cambiaron "
                "durante la lectura.",
                "color: #9a6700;",
            )
            return
        if not index.complete:
            # Un resultado parcial no debe borrar la evidencia anterior: se
            # combina, conservando las rutas que esta pasada no releyó.
            previous = self._recursive_index
            if previous is not None and previous.valid_for(
                self._current_server(), roots
            ):
                index = merge_indexes(previous, index)
            index = merge_cached_entries(index, self._directory_cache)
        self._recursive_index = index
        style = "" if index.complete else "color: #9a6700;"
        self._set_index_label(self._index_message(index), style)
        self._show_index_failures(fresh)

    def _on_index_failure(self, request_id: int, error) -> None:
        if request_id != self._index_request_id or self._cancel_requested:
            return
        message = _display_text(error, limit=400)
        if _is_auth_error(error):
            if self._client is not None:
                self._client.clear_session()
            self._capabilities = None
            message += (
                " Abra «Configurar» para comprobar el acceso o iniciar sesión "
                "de nuevo. No se reintenta automáticamente."
            )
        if self._recursive_index is not None:
            message += " Se conserva el índice anterior."
        self._set_index_label(
            f"Error al crear el índice recursivo: {message}",
            "color: #b00020;",
        )
        roots = tuple(directory.path for directory in self._directories())
        details = "\n".join((
            f"Servidor: {_display_text(self._current_server() or '(sin conexión)', limit=None)}",
            "Rutas configuradas: " + (", ".join(_display_text(root, limit=None) for root in roots) or "(ninguna)"),
            "",
            f"Error real: {_display_text(error, limit=800)}",
        ))
        self._show_issue_dialog(
            "Error al crear el índice recursivo",
            "No se pudo completar la consulta recursiva. Se conserva el índice "
            "anterior si existía.",
            details,
        )

    def _on_index_finished(self, request_id: int) -> None:
        if request_id != self._index_request_id:
            return
        self._index_task = None
        self._indexing = False
        cancelled = self._cancel_requested
        self._cancel_requested = False
        self._set_busy(False)
        if cancelled and not self.directory_index_label.text().startswith(
            ("Índice cancelado", "Error al crear")
        ):
            self._set_index_label(
                "Índice cancelado entre peticiones; no se actualizó el índice "
                "anterior.",
                "color: #9a6700;",
            )
        if self._closing:
            if self._batch_dialog is not None:
                self._batch_dialog.hide()
                self._batch_dialog.deleteLater()
                self._batch_dialog = None
            self._show_neutral("Índice finalizado; cerrando la ventana.")
            if not self._tasks:
                self.close()

    def _preflight(self) -> None:
        panel = self.local_group
        if self.busy or self._closing or self._restore_pending or not panel.commit_edits():
            return
        marked = panel.included_records()
        if not marked:
            panel._reject("No hay torrents marcados para enviar.")
            return
        server = self._current_server()
        if not server or self.url_edit.text().rstrip("/") != server:
            panel._reject("Revise el servidor antes de enviar.")
            return
        self._start_review(marked)

    def _start_review(self, marked):
        panel = self.local_group
        server = self._current_server()
        self._review_result = None
        self._review_targets = marked
        records = panel._visible_records()
        roots = tuple(d.path for d in self._directories())
        limits = self._index_limits
        cancel = self._review_cancel = threading.Event()

        def review(client):
            torrents = client.torrents_info(include_files=True)
            if torrents is not None and len(torrents) > MAX_REMOTE_TORRENTS:
                raise QBittorrentError("Lista de torrents incompleta")
            index = build_directory_index(
                client, roots, server=server, limits=limits, is_cancelled=cancel.is_set,
                max_workers=MAX_INDEX_WORKERS,
            )
            if cancel.is_set():
                return None
            notes, locations = _review_findings(records, marked, torrents, index)
            return server, marked, torrents, notes, roots, locations, index.complete

        self._start_query(review, "preflight", "Comprobando posibles duplicados…")

    def _row_notes(self, marked, notes):
        panel = self.local_group
        panel.review_notes = dict(panel.review_notes or {})
        for r in marked:
            panel.review_notes[r.server, r.source] = (
                (r.info_hash_v1, r.info_hash_v2), notes.get(r.source, ""),
            )
        panel._warning_snapshot = None

    def _apply_locations(self, marked, locations):
        panel = self.local_group
        if not panel._catalog or self._restore_pending:
            return
        try:
            with panel._catalog.batch():
                if not panel._reload_records() or not panel._reload_sends():
                    return
                current = {r.source: r for r in panel._visible_records()}
                for record in marked:
                    if current.get(record.source) != record or panel._remote_present(record) is not False:
                        continue
                    paths = locations.get(record.source, () if record.confidence == "archivo" else None)
                    if paths is None and not panel._is_sent(record):
                        continue
                    changes = {"included": False}
                    if paths is not None and record.confidence != "manual":
                        path = next(iter(paths)) if len(paths) == 1 else ""
                        roots = panel._compatible_roots(record.kind, record.server)
                        if path and not _has_parent_reference(path) and any(
                            _path_within(root, path) for root in roots
                        ):
                            changes.update(destination=path, confidence="archivo")
                        elif record.confidence != "servidor":
                            changes.update(destination="", confidence="baja")
                    updated = replace(record, **changes)
                    if updated != record:
                        panel._catalog.save(updated)
        except CatalogError as exc:
            panel._reject(f"No se pudieron guardar las propuestas: {exc}")
        panel._reload_records()
        panel._render()

    def _finish_review(self, server, marked, torrents, notes, roots, locations, complete=True):
        if server != self._current_server() or roots != tuple(d.path for d in self._directories()):
            return
        panel = self.local_group
        self._row_notes(marked, notes)
        # Los hallazgos parciales sirven para elegir, no para aprobar una ruta.
        verified = locations if complete else dict.fromkeys(locations, ())

        panel.set_remote_torrents(torrents)
        if any(panel._remote_present(r) is None for r in marked):
            panel._reject("Servidor no comprobado: faltan identidades fiables. No se envió nada.")
            return
        if panel.included_records() != marked:
            panel._reject("Hay torrents ya presentes o cambios en la selección. Revise las filas.")
            return
        changed = [r for r in marked if r.confidence == "archivo"
                   and verified.get(r.source) != {r.destination}]
        if changed:
            self._apply_locations(changed, verified)
            panel._reject("Cambió la ubicación propuesta o no se pudo comprobar. Revise el destino.")
            return
        self._send_torrents(notes)

    def _valid_recovery_path(self, record):
        path = record.destination
        return (bool(path) and not _has_parent_reference(path)
                and not any(ord(c) < 32 or ord(c) == 127 for c in path)
                and any(_path_within(root, path) for root in
                        self.local_group._compatible_roots(record.kind, record.server)))

    def _send_torrents(self, notes=None) -> None:
        """Aprueba y envía los torrents marcados «Incluir» en un lote."""
        if self._restore_pending:
            QMessageBox.warning(
                self,
                RESTORE_TITLE,
                "Hay una restauración preparada. No se envían torrents ni se "
                "modifica el catálogo hasta aplicarla o cancelarla: la "
                "restauración sustituirá el catálogo al arrancar y el "
                "historial de envíos debe conservarse íntegro. Cancele la "
                "restauración desde Configurar qBitTorrent si desea enviar "
                "antes.",
            )
            return
        if self.busy or self._closing or self._app_config.connection_mode == "offline":
            return
        if not self.local_group.commit_edits():
            return
        try:
            validate_base_url(self.url_edit.text())
        except ValueError as exc:
            self.local_group._error(str(exc))
            return
        records = self.local_group.included_records()
        if not records:
            self.local_group._reject(
                "No hay torrents marcados para enviar. "
                "Marque «Incluir» en las filas que desee aprobar."
            )
            return
        if any(not record.destination for record in records):
            self.local_group._reject(
                "Hay torrents marcados sin destino elegido. Elija un destino antes de enviar."
            )
            return
        # Preferencia global de envío, congelada ahora: la confirmación y el
        # despacho usan el mismo valor aunque se cambie la configuración con el
        # lote en curso. Solo se aplica a torrents nuevos, nunca a los ya
        # existentes en el servidor. El soporte del servidor no se decide con
        # las capacidades cacheadas de la ventana: el cliente vuelve a leer
        # app/webapiVersion antes de cada POST forzado, porque el mismo URL
        # puede haberse actualizado o degradado desde la última comprobación.
        recoveries = {r.source: self.local_group._sent_identity(r) for r in records
                      if self.local_group._is_sent(r)}
        if any(r.source in recoveries and not self._valid_recovery_path(r) for r in records):
            self.local_group._reject("El destino de recuperación debe estar en una carpeta compatible.")
            return
        force_start = self._app_config.force_start and len(recoveries) < len(records)
        details = "\n".join(
            ("• Reenvío detenido: " if record.source in recoveries else "• ")
            + f"{_display_text(record.title, limit=None)} → {_display_text(record.destination, limit=None)}"
            + (f"\n  {notes[record.source]}" if notes and notes.get(record.source) else "")
            for record in records
        )
        if recoveries:
            details += ("\nEnvío anterior registrado. Los reenvíos se añadirán detenidos, sin "
                        "forzar inicio. Compruebe los datos en qBitTorrent antes de iniciar.")
        if notes is not None:
            if "Integridad no comprobada" not in details:
                details += "\nIntegridad no comprobada."
            if len(recoveries) < len(records):
                details += " El envío normal puede iniciar la descarga."
        hidden = self.local_group.included_outside_filters(records)
        hidden_note = ""
        if hidden:
            stays = "queda" if hidden == 1 else "quedan"
            sends = "se enviará" if hidden == 1 else "se enviarán"
            hidden_note = (
                f"\n{hidden} de las marcadas {stays} fuera de los filtros "
                f"actuales y también {sends}."
            )
        force_note = ""
        if force_start:
            force_note = (
                "\n«Forzar inicio» está activado.\n\n"
                "qBitTorrent ignorará la cola y los límites de ratio y de tiempo "
                "de siembra, por lo que pueden compartir indefinidamente; no "
                "ignora los límites de velocidad."
            )
        answer = QMessageBox.question(
            self,
            self.send_button.text(),
            f"{'Se enviará' if len(records) == 1 else 'Se enviarán'} "
            f"{len(records)} {'torrent' if len(records) == 1 else 'torrents'} "
            f"al servidor:\n\n{details}\n"
            f"{hidden_note}{force_note}\n"
            "Solo se envían los marcados «Incluir». ¿Confirmar el envío?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        # Se congela el valor tal como se mostró en la confirmación. Cambiar la
        # casilla o la configuración durante el lote no altera los envíos ya
        # aprobados, y desmarcarla tampoco los convierte en envíos forzados.
        self._recoveries = recoveries
        self._send_force_start = force_start
        self._send_force_start_warning = False
        # Entre abrir el diálogo y confirmar, otra ventana o proceso pudo
        # enviar alguno de estos torrents, desmarcarlo, quitarlo o cambiar sus
        # datos. Se relee el catálogo solo para descartar filas que ya no
        # pueden enviarse; la copia mostrada en el diálogo se conserva como la
        # versión aprobada. El despacho la comparará con la vigente y omitirá
        # cualquier cambio crítico en vez de enviar algo no aprobado.
        fresh = {
            (record.source, record.server)
            for record in self.local_group.included_records()
        }
        approved_records = []
        dropped = []
        for record in records:
            if record.server != self._current_server():
                # La URL identifica la instalación de destino: si cambió, la
                # fila aprobada pertenece a otro servidor y no se envía aquí.
                dropped.append((
                    None,
                    f"send:{record.source}",
                    f"No se envió {_display_text(Path(record.source).name)}: "
                    "el servidor activo cambió después de la confirmación. "
                    "Revise la revisión en el servidor correspondiente.",
                ))
                continue
            if (record.source, record.server) in fresh:
                approved_records.append(record)
                continue
            # Una fila que ya no es enviable puede seguir existiendo con otra
            # identidad: entra en el lote para registrar el fallo y pedir una
            # nueva confirmación en vez de desaparecer en silencio.
            current = self.local_group.current_record(record.source, record.server)
            if current is not None and _send_approval_changes(record, current):
                approved_records.append(record)
                continue
            # Tampoco se silencia la fila que dejó de estar marcada o pasó a
            # estar presente: se informa como omisión del lote.
            dropped.append((
                None,
                f"send:{record.source}",
                self._send_omission_message(record.source, current),
            ))
        records, duplicates = self._unique_send_records(approved_records)
        for duplicate, original in duplicates:
            dropped.append((
                None,
                f"send:{duplicate.source}",
                f"No se envió {_display_text(Path(duplicate.source).name)}: tiene "
                f"la misma identidad que {_display_text(Path(original.source).name)}, "
                "ya incluido en el lote.",
            ))
        if not records:
            if dropped:
                # Ninguna fila llegó al lote: los motivos concretos siguen
                # siendo visibles, no solo un «no se envió ninguno» genérico.
                reasons = " ".join(
                    message for _ok, _context, message in dropped[:3]
                )
                remaining = len(dropped) - 3
                if remaining > 0:
                    reasons += f" (+{remaining} más)"
                self.local_group._reject(f"No se envió ninguno. {reasons}")
            else:
                self.local_group._reject(
                    "Los torrents seleccionados ya se enviaron o dejaron de estar "
                    "marcados; no se envió ninguno."
                )
            return
        self._send_cancelled = False
        self._send_records = {record.source: record for record in records}
        items = [
            (
                f"send:{record.source}",
                (lambda client, source=record.source: self._send_one(client, source)),
                f"Enviando {Path(record.source).name}…",
            )
            for record in records
        ]
        self._run_batch(items, self.send_button.text(), skipped=dropped)

    @staticmethod
    def _unique_send_records(records):
        """Separa duplicados de identidad completa antes de enviar el lote.

        Dos rutas locales distintas pueden contener el mismo torrent; enviar
        ambas multiplicaría el POST. Una identidad incompleta no se considera
        duplicado: no prueba que sean el mismo contenido. Devuelve también los
        duplicados para informarlos como omisiones del lote, no para perderlos.
        """
        unique = []
        duplicates = []
        for record in records:
            match = next((
                other for other in unique
                if identities_match(record.info_hash_v1, record.info_hash_v2,
                                     other.info_hash_v1, other.info_hash_v2)
            ), None)
            if match is not None:
                duplicates.append((record, match))
                continue
            unique.append(record)
        return unique, duplicates

    def _send_one(self, client, source) -> _SendOutcome:
        """Lee y sube el archivo, verificando después el alta por identidad.

        ``_send_records`` conserva la copia que el usuario aprobó. Antes de
        llamar aquí, ``_start_next_batch_query`` la compara con la versión
        vigente del catálogo y omite el envío si cambió un campo crítico; por
        eso nunca se sube una versión distinta de la confirmada. Antes del
        POST se descarta un duplicado exacto con una consulta filtrada por
        identidad; después se comprueba el alta y se devuelve la ruta efectiva.
        """
        record = self._send_records.get(source)
        if record is None:
            raise QBittorrentError(
                "La revisión ya no está disponible; no se envió el torrent"
            )
        if record.server != client.base_url:
            raise QBittorrentError(
                "El servidor activo cambió y no coincide con la revisión "
                "aprobada; no se envió el torrent"
            )
        if source in self._recoveries:
            from .recovery import recover
            verified = recover(client, record)
            return _SendOutcome(
                None, True, True,
                verified.get("save_path") if isinstance(verified, dict) else None,
                verified.get("state") if isinstance(verified, dict) else None,
                verified if isinstance(verified, dict) else None,
            )
        path = Path(record.source)
        try:
            content = path.read_bytes()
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
            record.info_hash_v1, record.info_hash_v2
        ):
            raise QBittorrentError(
                f"La identidad de {path.name} ya no coincide con la revisión "
                "guardada; vuelva a añadir el archivo antes de enviarlo"
            )
        from .recovery import ensure_not_present, verify_add
        ensure_not_present(client, record)
        force_start_applied = client.add_torrent(
            content, path.name, record.destination,
            force_start=self._send_force_start,
        )
        verification = verify_add(client, record)
        if verification.confirmed and isinstance(verification.torrent, dict):
            return _SendOutcome(
                force_start_applied, False, True,
                verification.torrent.get("save_path"),
                verification.torrent.get("state"),
                verification.torrent,
            )
        return _SendOutcome(
            force_start_applied, False, False, None, None, None,
            verification.reason,
        )

    def _record_send(self, record, result: str, message: str = "") -> bool:
        """Escribe una entrada en el historial de envíos (solo hilo principal).

        Devuelve ``False`` si no se pudo auditar. El llamador no debe presentar
        entonces el envío como registrado ni desbloquear la fila.
        """
        sent_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        # El envío pertenece al servidor con el que se añadió la revisión. La
        # URL activa solo es el respaldo de un registro heredado sin servidor.
        server = record.server or self._current_server()
        try:
            self.local_group.record_send(record, server, sent_at, result, message)
        except CatalogError as exc:
            self.local_group._error(f"No se guardó el historial del envío. {exc}")
            return False
        return True

    def _record_verified_add(self, record: LocalRecord, outcome: _SendOutcome) -> str:
        """Registra un alta comprobada: ruta efectiva, observación e inventario.

        Actualiza únicamente los datos de esta identidad: la ubicación
        observada, la foto remota en memoria y la fila de caché del inventario.
        Devuelve un aviso cuando la ruta efectiva difiere de la aprobada; vacío
        si coinciden o si la ruta efectiva no viene declarada. Un fallo de
        caché no deshace el alta ya auditada.
        """
        effective = outcome.path
        if isinstance(effective, str) and effective:
            server = record.server or self._current_server()
            catalog = self.local_group._catalog
            if catalog is not None:
                try:
                    catalog.remember_observed_location(
                        server, record.info_hash_v1, record.info_hash_v2, effective,
                    )
                except CatalogError:
                    pass
        self._cache_verified_torrent(record, outcome)
        if (
            isinstance(effective, str) and effective and record.destination
            and effective.rstrip("/\\") != record.destination.rstrip("/\\")
        ):
            return (
                "La ruta efectiva del servidor difiere de la aprobada: "
                f"{_display_text(effective, limit=None)}."
            )
        return ""

    def _cache_verified_torrent(self, record: LocalRecord, outcome: _SendOutcome) -> None:
        """Funde el torrent comprobado en el inventario y en la foto en memoria.

        El inventario persistente se actualiza con una sola fila (sin mover la
        fecha de la última sincronización) y la foto remota en memoria recibe
        el torrent, de modo que la siguiente propuesta lo usa sin esperar a
        «Actualizar». Un fallo de caché no deshace el alta ya auditada.
        """
        torrent = outcome.torrent
        if not isinstance(torrent, dict):
            return
        server = record.server or self._current_server()
        self.local_group.note_verified_torrent(server, torrent)
        catalog = self.local_group._catalog
        if catalog is not None and isinstance(torrent.get("save_path"), str) and torrent["save_path"]:
            try:
                catalog.inventory.upsert_remote(server, torrent)
            except (CatalogError, sqlite3.Error, ValueError, OverflowError):
                pass

    def _open_connection_config(self) -> None:
        if self.busy or self._closing:
            return
        if self._setup_dialog is None or not self._setup_dialog.isVisible():
            if self._setup_dialog is not None:
                self._setup_dialog.deleteLater()
            self._setup_dialog = ConnectionDialog(
                self._app_config, self, import_log_path=self._import_log_path,
                backup_sources=BackupSources(
                    config_path=self._config_path,
                    catalog_path=self._catalog_path,
                    app_version=__version__,
                ),
            )
            self._setup_dialog.tabs.setTabEnabled(2, not self._config_load_error)
            self._setup_dialog.tabs.currentChanged.connect(self._folder_tab_changed)
            self._setup_dialog.save_button.clicked.connect(self._save_connection_config)
            self._setup_dialog.access_button.clicked.connect(self._check_access)
            self._setup_dialog.restore_requested.connect(self._restore_from_folder)
            self._setup_dialog.restore_cancel_requested.connect(
                self._cancel_prepared_restore
            )
            for signal in (
                self._setup_dialog.url_edit.textChanged,
                self._setup_dialog.mode_combo.currentIndexChanged,
                self._setup_dialog.auth_check.toggled,
                self._setup_dialog.username_edit.textChanged,
                self._setup_dialog.password_edit.textChanged,
            ):
                signal.connect(self._discard_setup_session)
            self._setup_dialog.rejected.connect(self._cancel_connection_test)
            self._setup_dialog.set_restore_pending(self._restore_pending)
        self._setup_dialog.show()
        self._setup_dialog.raise_()

    def _cancel_connection_test(self) -> None:
        if self._active_context == "setup_access":
            self.cancel_query()
        elif not self.busy:
            self._discard_setup_session()

    def _save_connection_config(self) -> None:
        dialog = self._setup_dialog
        if dialog is None or self.busy or self._closing:
            return
        if self._restore_pending:
            QMessageBox.information(
                self,
                RESTORE_TITLE,
                "Hay una restauración preparada. El borrador no se guarda para "
                "que la restauración no aplique datos no revisados. Cancele la "
                "restauración antes de guardar cambios de configuración.",
            )
            return
        mode = dialog.mode_combo.currentData()
        if (mode != "offline" and dialog.auth_check.isChecked()
                and self._setup_capabilities is None):
            dialog.tabs.setCurrentIndex(0)
            dialog.status_label.setText(
                "Debe comprobar el acceso con sus credenciales antes de guardar."
            )
            return
        try:
            url = ("" if mode == "offline"
                   else validate_base_url(dialog.url_edit.text()))
            self._check_folder_server(dialog, url)
        except ValueError as exc:
            dialog.tabs.setCurrentIndex(0)
            dialog.status_label.setText(str(exc))
            return
        directories = self._app_config.directories
        editor = dialog.directory_editor
        if editor is not None and editor.server == url:
            try:
                draft = validate_directories(editor.draft())
            except ConfigError as exc:
                dialog.tabs.setCurrentWidget(dialog.folders)
                dialog.folder_error.setText(str(exc))
                return
            if draft != tuple(d for d in directories if d.server == url):
                directories = tuple(d for d in directories if d.server != url) + draft
        folders_changed = directories != self._app_config.directories
        updated = replace(
            self._app_config, base_url=url, connection_mode=mode, directories=directories,
            setup_completed=True,
            query_on_startup=mode != "offline",
        )
        # El valor ajustado se recuerda como defecto de ese modo, para que
        # reaparezca la próxima vez que se elija.
        if mode == "local":
            updated = replace(updated, local_url=url)
        elif mode == "remote":
            updated = replace(updated, remote_url=url)
        if not self._store_config(updated):
            dialog.tabs.setCurrentIndex(0)
            dialog.status_label.setText(self.config_status_label.text())
            return
        reset = (url != self.url_edit.text() or mode == "offline"
                 or self._setup_capabilities is not None)
        if reset:
            self._reset_connection()
        elif folders_changed:
            self._directory_cache.clear()
            self._recursive_index = None
            self._set_index_label("")
        self._rebuild_directory_tabs()
        self.local_group.refresh()
        self._restore_column_widths()
        if reset:
            self._show_cached_inventory()
        if (self._setup_client is not None and self._setup_capabilities is not None
                and mode != "offline" and self._setup_client.base_url == url):
            self._client = self._setup_client
            self._capabilities = self._setup_capabilities
            self._setup_client = None
            self._setup_capabilities = None
        # Sincroniza la cabecera sin repetir el guardado ni los efectos de
        # cambio de servidor: la configuración ya quedó persistida.
        self.url_edit.blockSignals(True)
        try:
            self.url_edit.setText(url)
        finally:
            self.url_edit.blockSignals(False)
        self._set_busy(False)
        self._show_neutral(
            _connection_mode_text(mode) if mode == "offline" else
            "Configuración guardada. Consulte desde una pestaña cuando lo desee."
        )
        dialog.accept()

    def _restore_profile_paths(self) -> tuple[Path, Path | None, Path | None]:
        """Perfil, configuración y catálogo derivados de esta ventana."""
        if not hasattr(self._settings, "fileName"):
            raise RestoreError(
                "Esta ventana no tiene un perfil en disco donde preparar la "
                "restauración."
            )
        profile = Path(self._settings.fileName()).expanduser()
        return (
            profile,
            self._config_path,
            self._catalog_path,
        )

    def _restore_from_folder(self, folder) -> None:
        """Valida, confirma y prepara la restauración; no sustituye archivos."""
        dialog = self._setup_dialog
        if self.busy:
            QMessageBox.information(
                self,
                RESTORE_TITLE,
                "Hay una consulta o un envío en curso. Espere a que termine "
                "para preparar la restauración; no se sustituirá nada mientras "
                "la ventana siga abierta.",
            )
            return
        if self._closing or self._restore_pending:
            if self._restore_pending and dialog is not None:
                dialog.set_restore_pending(True)
            return
        try:
            settings_path, config_path, catalog_path = self._restore_profile_paths()
            inspection = inspect_backup(
                folder, work_root=settings_path.parent
            )
        except (RestoreError, OSError) as exc:
            QMessageBox.warning(
                self,
                RESTORE_TITLE,
                f"No se puede restaurar esa copia:\n{exc}\n\n"
                "No se ha modificado la configuración ni el catálogo.",
            )
            return
        try:
            text = restore_acceptance_text(inspection.folder)
            if not ask_restore_acceptance(self, text):
                return
            prepare_restore(
                settings_path,
                inspection,
                config_path=config_path,
                catalog_path=catalog_path,
            )
        except (RestoreError, OSError) as exc:
            QMessageBox.warning(
                self,
                RESTORE_TITLE,
                f"No se preparó la restauración:\n{exc}\n\n"
                "No se ha modificado la configuración ni el catálogo.",
            )
            return
        finally:
            inspection.discard()
        self._restore_pending = True
        self.local_group.set_restore_locked(True)
        if dialog is not None:
            dialog.set_restore_pending(True)
        if self.close():
            return
        answer = QMessageBox.question(
            self,
            RESTORE_TITLE,
            "No se pudo cerrar la aplicación. La restauración sigue pendiente. "
            "¿Desea cancelarla?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._cancel_prepared_restore()

    def _cancel_prepared_restore(self) -> None:
        """Cancela la solicitud pendiente; nunca toca los datos actuales."""
        try:
            cancelled = cancel_pending_restore(self._settings.fileName())
        except (RestoreError, OSError) as exc:
            QMessageBox.warning(self, RESTORE_TITLE, str(exc))
            # Refleja el estado real: quizá la solicitud ya no se aplica aunque
            # el borrado de restos haya fallado, o sigue pendiente.
            try:
                self._restore_pending = (
                    pending_restore(self._settings.fileName()) is not None
                )
            except (RestoreError, OSError):
                self._restore_pending = True
            if self._setup_dialog is not None:
                self._setup_dialog.set_restore_pending(self._restore_pending)
            return
        self._restore_pending = False
        if self._setup_dialog is not None:
            self._setup_dialog.set_restore_pending(False)
        self.local_group.set_restore_locked(False)
        QMessageBox.information(
            self,
            RESTORE_TITLE,
            "La restauración preparada se canceló."
            if cancelled else
            "No había una restauración preparada que cancelar.",
        )

    def startup_query(self) -> None:
        """Configura el primer inicio; solo consulta una conexión confirmada.

        Si las capacidades comprobadas no permiten ninguna consulta, informa
        del motivo en lugar de lanzar un lote vacío que terminaría en silencio.
        """
        if self.busy or self._closing:
            return
        if self._restore_pending:
            self._show_neutral(
                "Hay una restauración preparada; no se consultan datos hasta "
                "aplicarla o cancelarla."
            )
            return
        if self._config_load_error:
            return
        if not self._app_config.setup_completed:
            self._open_connection_config()
            return
        self._refresh("Consulta inicial")

    def _run_batch(self, items: list[tuple], title: str,
                   skipped: list[tuple] | None = None) -> None:
        self._last_issue = None
        self._batch = True
        self._pending = list(items)
        # Las omisiones conocidas antes de empezar también son resultados del
        # lote: sin esto desaparecerían sin dejar rastro en el informe final.
        self._batch_outcomes = list(skipped or ())
        self._batch_title = title
        self._batch_total = len(items) + len(skipped or ())
        dialog = BatchProgressDialog(title, self)
        dialog.set_range(self._batch_total)
        dialog.cancelled.connect(self.cancel_query)
        self._batch_dialog = dialog
        dialog.show()
        self._start_next_batch_query()

    def _start_next_batch_query(self) -> None:
        # Bucle, no recursión: un lote grande de envíos bloqueados u omitidos
        # no debe agotar la pila de Python.
        while True:
            if not self._pending:
                self._finish_batch()
                return
            context, operation, busy_text = self._pending[0]
            self._pending = self._pending[1:]
            if context.startswith("send:"):
                source = context.split(":", 1)[1]
                # La copia en ``_send_records`` es la que el usuario aprobó en
                # el diálogo. Otra ventana pudo cambiar identidad, título,
                # destino o servidor entre confirmar el lote y este despacho:
                # esa versión vigente nunca se envía sin una nueva
                # confirmación. El cambio ajeno tampoco se revierte.
                approved = self._send_records.get(source)
                if approved is None:
                    self._skip_batch_item(
                        context,
                        f"No se envió {_display_text(Path(source).name)}: falta "
                        "la copia aprobada de esta revisión; no se envía a ciegas.",
                    )
                    continue
                if approved.server != self._current_server():
                    # La URL activa identifica otra instalación: la copia
                    # aprobada no puede enviarse a un servidor distinto aunque
                    # la ruta local sea la misma.
                    self._skip_batch_item(
                        context,
                        f"No se envió {_display_text(Path(source).name)}: la "
                        "revisión pertenece a otro servidor y el servidor activo "
                        "cambió. No se envía a una instalación distinta.",
                    )
                    continue
                current = self.local_group.current_record(source, approved.server)
                if current is None:
                    self._skip_batch_item(
                        context,
                        f"No se envió {_display_text(Path(source).name)}: la "
                        "revisión ya no está en el catálogo o no se pudo leer; "
                        "no se envía a ciegas.",
                    )
                    continue
                changes = _send_approval_changes(approved, current)
                if changes:
                    message = (
                        f"No se envió {_display_text(Path(source).name)}: "
                        f"{changes} después de la confirmación. Revise la versión "
                        "actual y vuelva a confirmar el envío."
                    )
                    self._record_send(approved, "error", message)
                    self._show_error(message, context)
                    self._record_batch_outcome(False, context, message)
                    continue
                if self.local_group.send_blocked(source, approved.server):
                    self._skip_batch_item(
                        context, self._send_omission_message(source, current)
                    )
                    continue
                if (self.local_group._sent_identity(current) != self._recoveries.get(source)
                        or (source in self._recoveries and (
                            not self._valid_recovery_path(current) or current != approved))):
                    self._skip_batch_item(context, "Cambió el historial o el destino. Revise la fila.")
                    continue
            try:
                base_url = validate_base_url(self.url_edit.text())
            except ValueError as exc:
                self._record_batch_outcome(False, context, str(exc))
                self._pending = []
                self._finish_batch()
                return
            client = self._client_for_url(base_url)
            if self._capabilities is not None and (
                (context == "torrents" and not self._capabilities.torrents)
                or (context.startswith(DIRECTORY_CONTEXT) and not self._capabilities.directories)
            ):
                message = "Consulta omitida: función no compatible con la Web API comprobada."
                self._show_error(message, context)
                self._record_batch_outcome(False, context, message)
                continue
            if self._batch_dialog is not None:
                self._batch_dialog.set_text(busy_text)
            self._dispatch_query(operation, context, busy_text, client)
            return

    def _send_omission_message(self, source: str, record: LocalRecord | None) -> str:
        """Motivo visible por el que una revisión aprobada no se envió.

        Distingue los casos que el usuario puede corregir (desmarcada, ya
        enviada, ya presente) de una lectura fallida, sin inventar ninguno.
        """
        name = _display_text(Path(source).name)
        if record is None:
            return (
                f"No se envió {name}: la revisión ya no está en el catálogo "
                "o no se pudo leer."
            )
        if self.local_group._is_sent(record):
            return f"No se envió {name}: ya consta como enviado a este servidor."
        if self.local_group._remote_present(record) is True:
            return f"No se envió {name}: ya está presente en el servidor."
        if not record.included:
            return f"No se envió {name}: otra ventana lo desmarcó antes de empezar."
        # ``send_blocked`` falla cerrado también cuando no se pudo leer el
        # historial; en ese caso no se puede afirmar un motivo más concreto.
        return (
            f"No se envió {name}: no se pudo confirmar que siga siendo enviable "
            "(sin marcar, en otro servidor o con historial ilegible)."
        )

    def _skip_batch_item(self, context: str, message: str) -> None:
        """Registra una omisión del lote y la hace visible en su pestaña.

        Un elemento que no se puede procesar no desaparece en silencio: queda
        como resultado omitido para el informe final y actualiza el aviso.
        """
        self._record_batch_outcome(None, context, message)
        self._show_warning(message, context)

    def _record_batch_outcome(self, ok: bool | None, context: str, text: str) -> None:
        if self._batch:
            self._batch_outcomes.append((ok, context, text))

    def _batch_item_label(self, context: str) -> str:
        if context == DIRECTORY_CONTEXT:
            return "Almacenamiento"
        if context == "torrents":
            return "Torrents"
        if context.startswith("directory:"):
            return f"Directorio {_display_text(context.split(':', 1)[1], limit=None)}"
        if context.startswith("send:"):
            source = context.split(":", 1)[1]
            record = self._send_records.get(source)
            title = record.title if record is not None else Path(source).name
            label = _display_text(title or Path(source).name)
            # El nombre base no basta: dos torrents pueden llamarse igual y
            # venir de rutas distintas. La ruta es local, no una credencial.
            return f"{label} — {_display_text(source, limit=None)}"
        return context

    def _aggregate_batch_outcomes(self, outcomes: list[tuple]) -> list[str]:
        ok_lines = []
        error_contexts: dict[str, list[str]] = {}
        skip_contexts: dict[str, list[str]] = {}
        for ok, context, text in outcomes:
            if ok is True:
                ok_lines.append(f"{self._batch_item_label(context)}: {text}")
            elif ok is None:
                skip_contexts.setdefault(text, []).append(context)
            else:
                error_contexts.setdefault(text, []).append(context)

        def group_lines(groups: dict[str, list[str]]) -> list[str]:
            lines = []
            for text, contexts in groups.items():
                if len(contexts) == 1:
                    lines.append(f"{self._batch_item_label(contexts[0])}: {text}")
                else:
                    lines.append(f"{text} ({len(contexts)} elementos afectados)")
            return lines

        # Primero lo completado; después, las omisiones y los errores, para
        # que ninguna fila procesada desaparezca del informe.
        return ok_lines + group_lines(skip_contexts) + group_lines(error_contexts)

    def _finish_batch(self, cancelled: bool = False, context: str = "version",
                      notify: bool = True) -> None:
        dialog = self._batch_dialog
        self._batch_dialog = None
        self._batch = False
        self._pending = []
        self._set_busy(False)
        if dialog is not None:
            dialog.hide()
            dialog.deleteLater()
        total = self._batch_total
        outcomes = self._batch_outcomes
        self._batch_outcomes = []
        is_send = self._batch_title == self.send_button.text()
        noun = "envíos" if is_send else "consultas"
        if cancelled:
            if notify:
                attempted = len(outcomes)
                not_run = max(0, total - attempted)
                completed = sum(1 for outcome in outcomes if outcome[0] is True)
                text = f"Lote cancelado: {attempted} de {total} {noun} procesados"
                if completed:
                    text += f"; {completed} con éxito"
                if not_run:
                    text += f"; {not_run} sin intentar"
                text += ". No se presentan como completados."
                self._show_neutral(text, context)
            return
        if not outcomes:
            return
        errors = [outcome for outcome in outcomes if outcome[0] is False]
        skips = [outcome for outcome in outcomes if outcome[0] is None]
        omitted = max(0, total - len(outcomes))
        if errors:
            # Un solo diálogo con todas las rutas, sus errores reales y las
            # omisiones conocidas.
            if is_send:
                summary = (
                    f"No se pudieron enviar {len(errors)} de "
                    f"{max(total, len(outcomes))} archivos. "
                    + (f"Se omitieron {len(skips)}. " if skips else "")
                    + (f"Quedaron {omitted} sin intentar. " if omitted else "")
                    + (f"{FORCE_START_UNAVAILABLE_MESSAGE} "
                       if self._send_force_start_warning else "")
                    + "Comprueba la conexión y el acceso al servidor; consulta "
                    "los detalles antes de volver a intentarlo."
                )
                issue_title = "Error al enviar archivos"
            else:
                summary = (
                    f"{len(errors)} de {max(total, len(outcomes))} {noun} fallaron. "
                    + (f"{len(skips)} se omitieron. " if skips else "")
                    + (f"{omitted} sin intentar. " if omitted else "")
                    + "Revisa el detalle para decidir si reintentar."
                )
                issue_title = "Lote completado con errores"
            details = "\n\n".join(
                f"{self._batch_item_label(context)}\n  {_display_text(text, limit=4096)}"
                for _ok, context, text in errors
            )
            if skips:
                skipped_details = "\n".join(
                    f"{self._batch_item_label(context)}\n  {_display_text(text, limit=4096)}"
                    for _ok, context, text in skips
                )
                details = (details + "\n\n" if details else "") + (
                    "No se intentaron:\n" + skipped_details
                )
            self._show_issue_dialog(issue_title, summary, details)
            return
        lines = self._aggregate_batch_outcomes(outcomes)
        if skips:
            if is_send and self._send_force_start_warning:
                lines.append(FORCE_START_UNAVAILABLE_MESSAGE)
            QMessageBox.information(
                self, "Lote completado con omisiones", "\n".join(lines)
            )
            return
        if is_send:
            sent = [
                (context, self._send_records.get(context.split(":", 1)[1]))
                for ok, context, _text in outcomes
                if ok is True and context.startswith("send:")
            ]
            count = len(sent)
            noun = "archivo" if count == 1 else "archivos"
            verb = "enviado" if count == 1 else "enviados"
            titles = [
                ("- Reenvío detenido o en comprobación: " if record.source in self._recoveries else "- ")
                + _display_text(record.title or "Título no disponible")
                if record is not None
                else "- Título no disponible"
                for _context, record in sent
            ]
            text = f"{count} {noun} {verb}."
            if self._send_force_start_warning:
                text += "\n\n" + FORCE_START_UNAVAILABLE_MESSAGE
            if titles:
                text += "\n\n" + "\n".join(titles)
            QMessageBox.information(self, "Envío realizado", text)
            return
        QMessageBox.information(self, "Consulta completada", "\n".join(lines))

    def cancel_query(self) -> None:
        """Descarta el resultado sin liberar la ventana hasta que el hilo termine."""
        if not self.busy or self._cancel_requested:
            return
        # La cancelación y el comienzo del COMMIT compiten de forma atómica.
        # Si ganó SQLite, hay que recibir el resultado aunque la señal siga en cola.
        if self._active_context == DIRECTORY_CONTEXT and not self._storage_commit.cancel():
            if self._batch_dialog:
                self._batch_dialog.set_text("Finalizando el guardado del inventario…")
            return
        if (self._active_context or "").startswith("send:"):
            # El POST ya iniciado no se puede deshacer. Se detiene el resto del
            # lote y se espera su resultado para auditarlo antes de liberar.
            self._pending = []
            self._send_cancelled = True
            self.cancel_button.setEnabled(False)
            self._show_neutral(
                "Se detendrá el lote tras auditar el envío en curso. El POST ya "
                "iniciado no se interrumpe.",
                self._active_context or "send",
            )
            return
        if self._index_task is not None:
            self._index_task.cancel()
            self._cancel_requested = True
            self.cancel_button.setEnabled(False)
            self.index_cancel_button.setEnabled(False)
            self._set_index_label(
                "Cancelación solicitada: se descarta el índice en curso y se "
                "conserva el anterior. La petición HTTP ya iniciada no se "
                "interrumpe; la ventana sigue ocupada hasta que termine.",
                "color: #9a6700;",
            )
            return
        self._review_cancel.set()
        task = self._tasks.get(self._active_id) if self._active_id is not None else None
        if task is not None:
            task.cancel()
        self._cancel_requested = True
        self.cancel_button.setEnabled(False)
        self._show_neutral(
            "Cancelación solicitada: se descarta la respuesta. No se puede lanzar otra "
            "consulta hasta que termine la actual.",
            self._active_context or "version",
        )

    @Slot(int, str, object)
    def _on_success(self, request_id: int, context: str, payload) -> None:
        if request_id != self._active_id:
            return
        # Un envío ya iniciado se audita siempre, incluso tras cancelar o pedir
        # el cierre: descartar su éxito dejaría el POST sin historial y podría
        # reenviarse. El resto de consultas se descartan como hasta ahora.
        if (self._closing or self._cancel_requested) and not context.startswith("send:"):
            return
        if context == "preflight":
            self._review_result = payload
        elif context == "setup_access":
            self._setup_capabilities = payload
            access = "Sesión autenticada" if self._setup_client.authenticated else "Acceso sin credenciales"
            self._show_status(
                f"{access}. qBitTorrent {payload.version}; Web API {payload.webapi_version}. "
                f"Torrents: {'compatible' if payload.torrents else 'no compatible'}. "
                f"Directorios: {'compatible' if payload.directories else 'no compatible'}. "
                "Compatibilidad según versión; no comprueba permisos de carpetas ni de escritura. "
                "Pulse Guardar para aplicar esta conexión.", context,
            )
        elif context == "version":
            self._show_status(f"Conectado. Versión de qBitTorrent: {payload}", context)
        elif context == "torrents":
            # La identidad se captura al despachar, no al recibir: esta lectura
            # puede corregir rutas persistidas y nunca debe alcanzar otra URL.
            if self._active_server != self._current_server():
                return
            if self._batch:
                self._publish_sync(request_id, payload)
                return
            self._cached_torrents_note = ""
            self._fill_torrents(payload)
            self._show_status(f"{len(payload)} torrent(s) en modo solo lectura.", context)
        elif context.startswith("send:"):
            source = context.split(":", 1)[1]
            record = self._send_records.get(source)
            outcome = payload if isinstance(payload, _SendOutcome) else None
            if record is not None and outcome is not None:
                force_start_not_applied = (
                    not outcome.recovery and self._send_force_start
                    and outcome.force_start_applied is False
                )
                parts = []
                if force_start_not_applied:
                    parts.append(FORCE_START_UNAVAILABLE_MESSAGE)
                    self._send_force_start_warning = True
                # La verificación posterior distingue tres estados del alta:
                # «solicitud aceptada», «alta comprobada» y «resultado no
                # confirmado». Solo el comprobado registra ruta efectiva y
                # alimenta el inventario para la siguiente propuesta.
                if outcome.verified:
                    if outcome.recovery:
                        parts.append("Reenvío comprobado: detenido o en comprobación; integridad no comprobada.")
                    else:
                        parts.append("Alta comprobada.")
                    path_warning = self._record_verified_add(record, outcome)
                    if path_warning:
                        parts.append(path_warning)
                else:
                    reason = outcome.reason or "sin motivo conocido"
                    parts.append(
                        f"Solicitud aceptada; resultado no confirmado: {reason}."
                    )
                warning = " ".join(parts)
                audited = self._record_send(record, "ok", warning)
                if audited and outcome.verified and isinstance(outcome.torrent, dict):
                    # El alta comprobada ya está en la foto: se retira su
                    # invalidación para que el estado refleje presencia real.
                    self.local_group.note_verified_send(
                        record.server or self._current_server(), outcome.torrent
                    )
                if audited:
                    # Desmarcado dirigido: no reescribe otros campos ni
                    # recrea una fila que otra ventana quitó mientras el POST
                    # estaba en vuelo. Se acota al servidor de la revisión
                    # enviada, no al activo en este instante.
                    self.local_group._clear_included(record.source, record.server)
                    self.local_group._render()
                if audited and self.local_group._last_save_error is None:
                    prefix = (
                        f"Enviado. {warning}"
                        if force_start_not_applied else
                        warning if outcome.recovery else
                        "Enviado; inicio forzado solicitado"
                        if self._send_force_start else "Enviado"
                    )
                    self._show_status(
                        f"{prefix}: {record.title} → {record.destination}", context
                    )
                elif not audited:
                    # El POST llegó al servidor, pero sin historial no hay
                    # prueba persistente. Se bloquea en esta sesión y no se
                    # presenta como un envío auditado.
                    self.local_group.mark_send_unrecorded(
                        record, record.server or self._current_server()
                    )
                    self.local_group._reject(
                        "El envío llegó al servidor, pero no se pudo guardar su "
                        "historial; la fila queda bloqueada en esta sesión y no "
                        "se presentará como enviada. Revise el catálogo antes de "
                        "reintentar."
                    )
                self._record_batch_outcome(
                    audited, context,
                    f"{record.title} → {record.destination}" if audited
                    else "El envío llegó al servidor, pero no se pudo guardar "
                         "su historial",
                )
        elif context == DIRECTORY_CONTEXT:
            self._publish_storage(request_id, *payload)
        elif context.startswith("directory:"):
            path = context.split(":", 1)[1]
            if self._active_server != self._current_server():
                return
            warning = self._cache_result(context, payload)
            self._directory_cache[path] = payload
            self._fill_directory(path, payload)
            self._show_status(
                f"{len(payload)} entrada(s) en {path} (solo el nivel inmediato).{warning}", context
            )
            self._record_batch_outcome(True, context, f"{len(payload)} entrada(s)")

    @Slot(int, str, object)
    def _on_failure(self, request_id: int, context: str, error) -> None:
        if request_id != self._active_id:
            return
        # Un envío ya iniciado se audita también tras cancelar o cerrar: su
        # error forma parte del historial y no debe perderse.
        if (self._closing or self._cancel_requested) and not context.startswith("send:"):
            return
        message = str(error)
        if context == "torrents" or context.startswith(DIRECTORY_CONTEXT):
            reason = "Acceso rechazado" if _is_auth_error(error) else "Error de consulta"
            message += self._cache_result(context, reason=reason)
        if context == "setup_access":
            self._discard_setup_session()
        elif _is_auth_error(error):
            if self._client is not None:
                self._client.clear_session()
            self._capabilities = None
            self._pending = []
            message += (
                " Abra «Configurar» para comprobar el acceso o iniciar sesión de nuevo. "
                "No se reintenta automáticamente."
            )
            self._show_error(
                "Acceso rechazado o sesión caducada. " + message
            )
        if context.startswith("send:"):
            source = context.split(":", 1)[1]
            record = self._send_records.get(source)
            if record is not None:
                if source in self._recoveries:
                    message = "Reenvío no confirmado. Revise qBitTorrent antes de reintentar. " + message
                    self.local_group.set_remote_unreliable()
                self._record_send(record, "error", _display_text(message, limit=None))
        if context == "torrents":
            # Una consulta fallida no demuestra que falte ningún torrent.
            self.local_group.set_remote_unreliable()
        self._record_batch_outcome(False, context, message)
        rows = 0
        if context == "torrents":
            rows = self.torrents_table.rowCount()
        elif context.startswith("directory:"):
            path = context.split(":", 1)[1]
            table = self.directory_tables.get(path)
            rows = table.rowCount() if table is not None else 0
        if rows:
            message += " Se mantienen los últimos datos mostrados."
        self._show_error(message, context)
        if not self._batch and context == "torrents":
            QMessageBox.warning(self, "Error al consultar torrents", message)

    @Slot(int)
    def _on_finished(self, request_id: int) -> None:
        self._tasks.pop(request_id, None)
        if request_id != self._active_id:
            return
        send_stopped = self._send_cancelled
        cancelled = self._cancel_requested or send_stopped
        context = self._active_context or "version"
        if cancelled and context and (context == "torrents" or context.startswith(DIRECTORY_CONTEXT)):
            self._cache_result(context, reason="Consulta cancelada")
        if cancelled and context == "torrents":
            # El resultado descartado no puede sostener presencia ni ausencia,
            # tampoco cuando la consulta forma parte de un lote.
            self.local_group.set_remote_unreliable()
        self._active_id = None
        self._active_context = None
        self._active_server = ""
        self._cancel_requested = False
        self._send_cancelled = False
        self._set_busy(False)
        if context == "preflight" and not self._closing:
            result, self._review_result = self._review_result, None
            if not cancelled and result is not None:
                self._finish_review(*result)
            else:
                reason = "Consulta cancelada" if cancelled else self.local_status_label.text()
                self._row_notes(self._review_targets, {
                    r.source: "Servidor e inventario no comprobados" for r in self._review_targets
                })
                self.local_group.set_remote_unreliable()
                self.local_group._reject(f"Servidor no comprobado. No se ha enviado nada. {reason}")
            return
        if cancelled and context == "setup_access":
            self._discard_setup_session()
        if send_stopped:
            self._show_neutral(
                "Lote detenido. El envío que ya había comenzado se auditó; no "
                "se enviaron los torrents restantes.",
                context,
            )
        if self._closing:
            # Cierre diferido: aceptar ahora que no quedan trabajos.
            if self._batch_dialog is not None:
                self._batch_dialog.hide()
                self._batch_dialog.deleteLater()
                self._batch_dialog = None
            self._show_neutral("Consulta finalizada; cerrando la ventana.")
            if not self._tasks and self._index_task is None:
                self.close()
            return
        if self._batch:
            if cancelled:
                self._pending = []
            if self._batch_dialog is not None:
                self._batch_dialog.set_value(self._batch_total - len(self._pending))
            if self._pending:
                self._start_next_batch_query()
                return
            self._finish_batch(cancelled, context=context, notify=not send_stopped)
            return
        if cancelled:
            self._show_neutral(
                "Consulta cancelada; no se muestran datos de esa consulta.", context
            )

    @Slot(int, int, int)
    def _storage_progress(self, request_id, folders, entries):
        if request_id == self._active_id and self._batch_dialog and not self._cancel_requested:
            self._batch_dialog.set_text(f"Almacenamiento: {folders} carpetas, {entries} entradas…")

    def _publish_storage(self, request_id, scan: StorageScan, reviewed, notes, locations):
        index = scan.index
        roots = tuple(d.path for d in self._directories())
        if index.cancelled or not index.valid_for(self._current_server(), roots):
            return
        catalog = self.local_group._catalog
        try:
            if catalog is None or self._restore_pending:
                raise CatalogError("Catálogo no disponible")
            if _is_memory(catalog.path):
                scan = catalog.inventory.publish_storage(scan)
                index = scan.index
        except (CatalogError, ValueError, sqlite3.Error, OverflowError):
            self._on_failure(request_id, DIRECTORY_CONTEXT, "No se pudo guardar el inventario físico.")
            return
        self._recursive_index = index
        self._directory_cache.clear()
        if reviewed:
            self._row_notes(reviewed, notes)
            for record in reviewed:
                self.local_group.set_detected_paths(record, locations.get(record.source, ()))
            self.local_group._render()
        for path in roots:
            if path in index.entries:
                rows = list(index.entries[path])
                self._directory_cache[path] = rows
                self._fill_directory(path, rows)
            elif path in self.directory_tables:
                self.directory_tables[path].setProperty("cacheNote", "Lectura anterior · sin comprobar")
        self._directory_cache_note()
        self._set_index_label(self._index_message(index), "" if index.complete else "color: #9a6700;")
        message = scan.summary()
        (self._show_status if index.complete else self._show_warning)(message, DIRECTORY_CONTEXT)
        failures = "\n".join(f"{path}: {error}" for path, error in index.failures)
        self._record_batch_outcome(not failures, DIRECTORY_CONTEXT,
                                   failures or self._index_message(index) + " " + message)

    def _publish_sync(self, request_id, rows):
        catalog = self.local_group._catalog
        try:
            if catalog is None or self._restore_pending:
                raise CatalogError("Catálogo no disponible")
            at, added, changed, removed = catalog.inventory.publish(self._active_server, rows)
        except (CatalogError, ValueError, sqlite3.Error, OverflowError):
            self._on_failure(request_id, "torrents", "No se pudo guardar el inventario completo.")
            return
        self._sync_at = at
        self._cached_torrents_note = ""
        self._fill_torrents(rows)
        date = datetime.fromisoformat(at).astimezone()
        message = (f"{date:%Y-%m-%d %H:%M:%S} · {len(rows)} torrents · "
                   f"Altas: {added} · Cambios: {changed} · Bajas: {removed}")
        missing = sum(not row.get("files") for row in rows)
        if missing:
            message += f" · Sin manifiesto: {missing}. Comparación de archivos incompleta."
        (self._show_warning if missing else self._show_status)(message, "torrents")
        self._record_batch_outcome(True, "torrents", message)

    def _directory_cache_note(self) -> None:
        table = self.directory_tabs.currentWidget()
        note = table.property("cacheNote") if table is not None else ""
        self.directory_cache_label.setText(note or "")
        self.directory_cache_label.setVisible(bool(note))

    def _show_cached_inventory(self) -> None:
        # Solo presentación. Las propuestas leen SQLite por separado, sin
        # promover la caché a una comprobación de presencia para el envío.
        catalog = self.local_group._catalog
        server = self._current_server()
        if catalog is None or self._config_load_error:
            return
        offline = self._app_config.connection_mode == "offline"
        if offline:
            try:
                server = catalog.inventory.last_server({self._app_config.local_url,
                                                        self._app_config.remote_url})
            except (CatalogError, sqlite3.Error):
                server = None
            if not server:
                self._show_neutral("Sin conexión. No hay una lectura guardada.", "torrents")
                return
        if not server:
            return
        for root in (("",) if offline else ("", *self.directory_tables)):
            context = DIRECTORY_CONTEXT + root if root else "torrents"
            try:
                cached = catalog.inventory.load(server, root)
                if cached is None or not cached.succeeded_at:
                    continue
                date = datetime.fromisoformat(cached.succeeded_at).astimezone()
                note = f"Caché del {date:%Y-%m-%d %H:%M:%S} · pendiente de actualizar"
                if offline:
                    note = f"Sin conexión · {server} · {note}"
                if cached.failure:
                    note += " · última consulta incompleta o fallida"
                if root:
                    self._fill_directory(root, cached.rows)
                    table = self.directory_tables[root]
                    table.setProperty("cacheNote", note)
                    self._directory_cache_note()
                else:
                    self._render_torrents(cached.rows)
                    self._cached_torrents_note = note
                    self._show_neutral("", context)
            except (CatalogError, sqlite3.Error, ValueError, TypeError, OverflowError, OSError):
                self._show_warning("No se pudo leer la caché. Pulse Actualizar.", context)

    def _cache_result(self, context, payload=None, *, server=None, reason="Error de consulta"):
        catalog = self.local_group._catalog
        server = self._active_server if server is None else server
        if not catalog or self._restore_pending or not server or server != self._current_server():
            return ""
        if context == DIRECTORY_CONTEXT:
            return ""
        root = context.removeprefix(DIRECTORY_CONTEXT) if context != "torrents" else ""
        try:
            if payload is None:
                catalog.inventory.fail(server, reason, root)
            elif not catalog.inventory.store(server, payload, root):
                return " Lectura incompleta o ambigua; caché no actualizada."
        except (CatalogError, sqlite3.Error, ValueError, OverflowError):
            return " No se pudo guardar la caché local."
        return ""

    def _fill_torrents(self, torrents: list[dict]) -> None:
        # Una respuesta por encima del límite no se considera una fotografía
        # completa; la tabla puede mostrarla, pero el estado no afirma ausencia.
        self.local_group.set_remote_torrents(
            torrents, reliable=len(torrents) <= MAX_REMOTE_TORRENTS
        )
        self._render_torrents(torrents)

    def _render_torrents(self, torrents: list[dict]) -> None:
        sorting_enabled = self.torrents_table.isSortingEnabled()
        self.torrents_table.setSortingEnabled(False)
        self.torrents_table.setRowCount(0)
        for torrent in torrents:
            row = self.torrents_table.rowCount()
            self.torrents_table.insertRow(row)
            state = torrent.get("state") or "—"
            values = [
                torrent.get("name", "—"),
                _STATE_LABELS.get(state, state),
                _format_progress(torrent.get("progress")),
                torrent.get("save_path") or "—",
            ]
            for column, value in enumerate(values):
                self.torrents_table.setItem(row, column, QTableWidgetItem(str(value)))
        self.torrents_table.setSortingEnabled(sorting_enabled)

    def _fill_directory(self, path: str, entries: list[dict]) -> None:
        table = self.directory_tables.get(path)
        if table is None:
            return
        table.setProperty("cacheNote", "")
        self._directory_cache_note()
        sorting_enabled = table.isSortingEnabled()
        table.setSortingEnabled(False)
        table.setRowCount(0)
        for entry in entries:
            row = table.rowCount()
            table.insertRow(row)
            is_dir = entry.get("type") == "dir"
            values = [
                entry.get("name", "—"),
                "Carpeta" if is_dir else "Archivo",
                "—" if is_dir else _format_size(entry.get("size")),
            ]
            for column, value in enumerate(values):
                table.setItem(row, column, QTableWidgetItem(str(value)))
        table.setSortingEnabled(sorting_enabled)

    def closeEvent(self, event) -> None:
        # Ceder foco consolida la celda/combobox activa antes del cierre del catálogo.
        if not self._closing and not self.local_group.commit_edits():
            event.ignore()  # No ocultar un fallo de guardado al cerrar el editor activo.
            return
        self._closing = True
        if self._tasks or self._index_task is not None:
            # Sin waitForDone: se ignora el cierre, se cancela (marca
            # cooperativa, nunca terminate) y se cierra al llegar «finished».
            active_send = (self._active_context or "").startswith("send:")
            if self._batch_dialog is not None:
                self._batch_dialog.hide()
                self._batch_dialog.deleteLater()
                self._batch_dialog = None
            self._review_cancel.set()
            for task in self._tasks.values():
                if active_send and task.request_id == self._active_id:
                    # Un POST ya iniciado no se puede deshacer: se deja
                    # terminar para auditar su resultado antes de cerrar.
                    continue
                task.cancel()
            if self._index_task is not None:
                self._index_task.cancel()
            if active_send:
                self._pending = []
            else:
                self._cancel_requested = True
            self._set_busy(True)
            self.setEnabled(False)
            self._show_neutral(
                "Cerrando: se auditará el envío en curso y la ventana se "
                "cerrará en cuanto termine. La interfaz no se bloquea."
                if active_send else
                "Cerrando: se descarta la consulta en curso y la ventana se "
                "cerrará en cuanto termine. La interfaz no se bloquea."
            )
            event.ignore()
            return
        self._pool.clear()
        if self._client is not None:
            self._client.clear_session()
        self._client = None
        self._capabilities = None
        self._discard_setup_session()
        if self._setup_dialog is not None:
            # Una ventana modal hija no desaparece al cerrar su propietario.
            if self._setup_dialog.isVisible():
                self._setup_dialog.reject()
            self._setup_dialog.clear_credentials()
        # Solo en el cierre efectivo (sin trabajos pendientes), también cuando
        # se llega aquí desde el cierre diferido de _on_finished.
        self._save_column_widths()
        self.local_group.close_catalog()
        event.accept()
        super().closeEvent(event)


class _QtNotifier:
    """Avisos del arranque antes de que exista una ventana principal."""

    def warning(self, title: str, text: str) -> None:
        QMessageBox.warning(None, title, text)

    def information(self, title: str, text: str) -> None:
        QMessageBox.information(None, title, text)

    def critical(self, title: str, text: str) -> None:
        QMessageBox.critical(None, title, text)

    def offer_restore_recovery(self, title: str, text: str) -> bool:
        """Acción de recuperación en la propia interfaz, sin CLI.

        La versión empaquetada no dispone de ``python -m qbt.restore``. Este
        diálogo se muestra antes de ``MainWindow`` y aparta la carpeta completa
        sin borrar nada; el texto debe advertir de una posible mezcla.
        """
        answer = QMessageBox.question(
            None,
            title,
            text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes


def _run_under_instance_lock(
    settings,
    *,
    notify=None,
    lock_factory=InstanceLock,
    window_factory=MainWindow,
    run_event_loop=None,
):
    """Exclusión, recuperación/restauración y ventana, todo bajo el bloqueo.

    El bloqueo se adquiere antes de leer JSON/SQLite y se libera solo al salir
    del bucle de eventos (o si la ventana no llega a construirse). Una
    restauración preparada se aplica aquí, antes de ``MainWindow``, de modo que
    ninguna conexión propia tenga abierto el catálogo.
    """
    notifier = notify or _QtNotifier()
    try:
        settings_name = settings.fileName()
    except AttributeError:
        notifier.critical(
            "qbt-elrocho",
            "No se pudo localizar el perfil de configuración; no se abre la "
            "ventana para no arriesgar los datos.",
        )
        return 2
    lock = lock_factory(instance_lock_path(settings_name))
    try:
        lock.acquire()
    except InstanceAlreadyActive:
        notifier.warning(
            "qbt-elrocho",
            "Ya hay otra instancia de la aplicación en ejecución con la misma configuración.",
        )
        return 1
    except InstanceLockError as exc:
        notifier.critical(
            "qbt-elrocho",
            "No se pudo bloquear el perfil:\n"
            f"{exc}\n\n"
            "La aplicación no se abrirá para no arriesgar los datos. Revise "
            "los permisos de la carpeta del perfil.",
        )
        return 2
    try:
        outcome = None
        try:
            outcome = apply_pending_restore(settings_name)
        except RestoreRecoveryError as exc:
            message = (
                "La restauración no pudo completarse y la recuperación no se "
                "pudo verificar. La aplicación no abrirá los datos y no se "
                "sobrescribirá ni borrará ningún archivo de los destinos.\n\n"
                f"{exc}\n\n"
                f"Carpeta de restauración: {exc.restore_dir}\n"
                f"Copia previa: {exc.rollback_dir}\n\n"
                + startup_recovery_hint(settings_name)
            )
            offer = getattr(notifier, "offer_restore_recovery", None)
            if callable(offer) and offer(
                RESTORE_TITLE,
                message
                + "\n\n¿Apartar la restauración sin borrar nada? Los archivos "
                "actuales pueden estar restaurados a medias o mezclados con un "
                "WAL ajeno; no se abrirá la aplicación automáticamente.",
            ):
                try:
                    target = _abandon_restore_locked(settings_name)
                except (RestoreError, OSError) as move_exc:
                    notifier.critical(
                        RESTORE_TITLE,
                        "No se pudo apartar la restauración y no se modificó "
                        f"ningún archivo: {move_exc}\n\n{message}",
                    )
                    return 3
                notifier.information(
                    RESTORE_TITLE,
                    "Restauración apartada sin borrar nada:\n"
                    f"{target}\n\n"
                    "Los archivos actuales pueden estar a medias o mezclados; "
                    "no se abre la aplicación para no escribir sobre ellos. "
                    "Revise esa carpeta antes de volver a intentarlo.",
                )
                return 5
            notifier.critical(RESTORE_TITLE, message)
            return 3
        except RestoreError as exc:
            message = (
                "No se aplicó la restauración preparada; no se sustituyó nada.\n\n"
                f"{exc}\n\n"
                f"Solicitud preparada: {restore_directory(settings_name)}\n\n"
                "Con la aplicación cerrada:\n"
                f"• {restore_cli_command('status', settings_name)}\n"
                f"• {restore_cli_command('cancel', settings_name)}\n"
                f"• {restore_cli_command('abandon', settings_name)}\n\n"
                "La aplicación no abrirá los datos hasta resolverlo."
            )
            offer = getattr(notifier, "offer_restore_recovery", None)
            if callable(offer) and offer(
                RESTORE_TITLE,
                message
                + "\n\n¿Descartar la restauración preparada y abrir con los "
                "datos actuales? Se aparta sin borrar nada y no se abre ningún "
                "catálogo restaurado.",
            ):
                try:
                    target = _abandon_restore_locked(settings_name)
                except (RestoreError, OSError) as move_exc:
                    notifier.critical(
                        RESTORE_TITLE,
                        "No se pudo apartar la restauración y no se modificó "
                        f"ningún archivo: {move_exc}\n\n{message}",
                    )
                    return 4
                notifier.information(
                    RESTORE_TITLE,
                    "Restauración apartada sin borrar nada:\n"
                    f"{target}\n\n"
                    "Se abre la aplicación con los archivos actuales, que no "
                    "se han modificado.",
                )
            else:
                notifier.critical(RESTORE_TITLE, message)
                return 4
        except OSError as exc:
            notifier.critical(
                RESTORE_TITLE,
                "No se pudo comprobar ni aplicar la restauración preparada "
                f"por un error del sistema de archivos:\n{exc}\n\n"
                f"Solicitud preparada: {restore_directory(settings_name)}\n"
                "La aplicación no abrirá los datos para no arriesgarlos. "
                "Revise los permisos y el espacio libre de la carpeta del "
                "perfil y vuelva a abrirla.",
            )
            return 4
        window = window_factory(settings=settings)
        if outcome is not None:
            notifier.information(RESTORE_TITLE, outcome.message())
        window.show()
        QTimer.singleShot(0, window.startup_query)
        if run_event_loop is not None:
            return run_event_loop(window)
        return QApplication.instance().exec()
    finally:
        lock.release()


def main() -> int:
    app = QApplication(sys.argv)
    # El estilo nativo de Windows dibuja los QComboBox embebidos en la tabla con
    # un texto fantasma (doble render). Fusion es consistente y lo evita.
    app.setStyle("Fusion")
    app.setWindowIcon(_load_app_icon())
    return _run_under_instance_lock(_create_settings())


if __name__ == "__main__":
    raise SystemExit(main())
