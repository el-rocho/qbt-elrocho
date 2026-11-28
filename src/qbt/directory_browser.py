"""Navegador de carpetas del servidor para elegir un destino de descarga.

Lista únicamente directorios (``mode=dirs``) y permite recorrer la jerarquía
desde la raíz, un nivel por consulta. La lectura es de solo lectura y depende
de los permisos del proceso que ejecuta qBittorrent: una carpeta que no puede
leerse se muestra como una lista vacía (la API no informa de permisos), y así
se avisa al usuario para no confundirla con una carpeta realmente vacía.
"""

from __future__ import annotations

import ntpath
import posixpath
import re
from typing import Callable

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
)

from .qbittorrent import QBittorrentError

_DRIVE_ROOT = re.compile(r"^[A-Za-z]:$")
_DRIVE_ABSOLUTE = re.compile(r"^[A-Za-z]:[\\/]")


def _normalize_typed_path(raw: str) -> str:
    """Normaliza lo tecleado: una letra de unidad sin barra se completa a raíz."""
    text = (raw or "").strip()
    if _DRIVE_ROOT.match(text):
        return text + "\\"
    return text


def _is_windows_path(path: str) -> bool:
    """Detecta una ruta con separador o forma de unidad de Windows."""
    return "\\" in path or bool(re.match(r"^[A-Za-z]:", path))


def _is_absolute(path: str) -> bool:
    """Ruta absoluta POSIX o Windows (tras normalizar la unidad)."""
    if not path:
        return False
    if path.startswith("/"):
        return True
    return bool(_DRIVE_ABSOLUTE.match(path))


def _join_path(current: str, name: str) -> str:
    if _is_windows_path(current):
        return ntpath.join(current, name)
    return posixpath.join(current, name)


def _parent_path(current: str) -> str:
    if _is_windows_path(current):
        return ntpath.dirname(current)
    return posixpath.dirname(current)


class _BrowserSignals(QObject):
    succeeded = Signal(str, object)
    failed = Signal(str, object)
    finished = Signal(str)


class _BrowserTask(QRunnable):
    """Consulta en segundo plano; el resultado tardío se descarta por id."""

    def __init__(self, request_id: str, operation: Callable[[], object], signals: _BrowserSignals) -> None:
        super().__init__()
        self.setAutoDelete(False)
        self._request_id = request_id
        self._operation: Callable[[], object] | None = operation
        self._signals = signals

    @Slot()
    def run(self) -> None:
        operation = self._operation
        assert operation is not None  # siempre asignada antes de arrancar
        try:
            result = operation()
        except Exception as exc:  # QBittorrentError o inesperado
            self._signals.failed.emit(self._request_id, exc)
        else:
            self._signals.succeeded.emit(self._request_id, result)
        finally:
            self._operation = None
            self._signals.finished.emit(self._request_id)


class DirectoryBrowserDialog(QDialog):
    """Elige una carpeta del servidor navegando por niveles; devuelve la ruta elegida."""

    def __init__(self, client, parent=None, initial_path: str = "") -> None:
        super().__init__(parent)
        self.setWindowTitle("Examinar carpetas del servidor")
        self.resize(640, 480)
        self._client = client
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._request_id = 0
        self._active_id: str | None = None
        self._active_path: str | None = None
        self._task: _BrowserTask | None = None
        self._busy = False
        self._closing = False
        self._current_path: str | None = None
        self._selected: str | None = None

        layout = QVBoxLayout(self)

        hint = QLabel(
            "Navegue por las carpetas que qBittorrent puede leer. Una carpeta "
            "protegida aparece vacía, igual que una realmente vacía. Para una "
            "unidad de Windows escriba, por ejemplo, D:\\ y pulse «Ir»."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)

        path_row = QHBoxLayout()
        self.path_edit = QLineEdit()
        self.path_edit.returnPressed.connect(self._go_to_typed_path)
        path_row.addWidget(self.path_edit, 1)
        self.go_button = QPushButton("Ir")
        self.go_button.clicked.connect(self._go_to_typed_path)
        path_row.addWidget(self.go_button)
        self.up_button = QPushButton("Subir")
        self.up_button.clicked.connect(self._go_up)
        path_row.addWidget(self.up_button)
        layout.addLayout(path_row)

        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status_label)

        self.list_widget = QListWidget()
        self.list_widget.itemDoubleClicked.connect(self._enter_item)
        layout.addWidget(self.list_widget, 1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.select_button = QPushButton("Seleccionar esta carpeta")
        self.select_button.setDefault(True)
        self.select_button.clicked.connect(self._accept)
        self.cancel_button = QPushButton("Cancelar")
        self.cancel_button.clicked.connect(self.reject)
        buttons.addWidget(self.select_button)
        buttons.addWidget(self.cancel_button)
        layout.addLayout(buttons)

        self._set_busy(False)
        start = _normalize_typed_path(initial_path) or "/"
        self._navigate(start)

    # --- navegación y estado -------------------------------------------

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.go_button.setEnabled(not busy)
        self.up_button.setEnabled(not busy)
        self.path_edit.setEnabled(not busy)
        self.list_widget.setEnabled(not busy)
        self.select_button.setEnabled(not busy and self._current_path is not None)

    def _navigate(self, path: str) -> None:
        if self._busy or self._closing:
            return
        path = _normalize_typed_path(path)
        if not path:
            self.status_label.setText("Indique una ruta para examinar.")
            return
        if not _is_absolute(path):
            self.status_label.setText(
                "Ruta no válida: debe ser absoluta (empezar por / o por una unidad de Windows)."
            )
            return
        self.path_edit.setText(path)
        self._request_id += 1
        request_id = f"{self._request_id}"
        self._active_id = request_id
        self._active_path = path
        self._set_busy(True)
        self.status_label.setText("Consultando…")
        signals = _BrowserSignals()
        signals.succeeded.connect(self._on_success)
        signals.failed.connect(self._on_failure)
        signals.finished.connect(self._on_finished)
        task = _BrowserTask(
            request_id,
            lambda: self._client.directory_content(path, with_metadata=True, mode="dirs"),
            signals,
        )
        self._task = task
        self._pool.start(task)

    def _go_to_typed_path(self) -> None:
        self._navigate(self.path_edit.text())

    def _go_up(self) -> None:
        if self._busy:
            return
        current = self._current_path
        if not current:
            return
        parent = _parent_path(current)
        if parent and parent != current:
            self._navigate(parent)

    def _enter_item(self, item: QListWidgetItem) -> None:
        if self._busy or self._current_path is None:
            return
        self._navigate(_join_path(self._current_path, item.text()))

    def _accept(self) -> None:
        if self._busy or self._current_path is None:
            return
        self._selected = self._current_path
        self.accept()

    def selected_path(self) -> str | None:
        """Ruta elegida tras aceptar; None si se canceló."""
        return self._selected

    def reject(self) -> None:
        # Esc o el aspa durante una consulta se difieren: no se cierra el
        # diálogo con un trabajador en curso, sino cuando llega «finished».
        if self._busy:
            self._closing = True
            self._set_busy(True)
            self.status_label.setText("Cancelando… la consulta termina antes de cerrar.")
            return
        super().reject()

    # --- señales --------------------------------------------------------

    def _on_success(self, request_id: str, payload) -> None:
        if self._closing or request_id != self._active_id:
            return
        self.list_widget.clear()
        for entry in payload:
            if entry.get("type") == "dir" and entry.get("name"):
                self.list_widget.addItem(QListWidgetItem(entry["name"]))
        self._current_path = self._active_path
        if self.list_widget.count() == 0:
            self.status_label.setText(
                "Carpeta vacía o sin permiso de lectura para qBittorrent; "
                "no se puede distinguir una de otra."
            )
        else:
            self.status_label.setText(f"{self.list_widget.count()} subcarpeta(s).")

    def _on_failure(self, request_id: str, error) -> None:
        if self._closing or request_id != self._active_id:
            return
        message = str(error)
        if getattr(error, "status_code", None) in {401, 403}:
            message += " Abra Configuración para comprobar el acceso o iniciar sesión de nuevo."
        self.status_label.setText(f"Error: {message}")

    def _on_finished(self, request_id: str) -> None:
        if request_id != self._active_id:
            return
        self._task = None
        self._active_id = None
        self._active_path = None
        self._set_busy(False)
        if self._closing:
            self._closing = False
            super().reject()
