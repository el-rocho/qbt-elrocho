"""Configuración de conexión sin efectos de red ni persistencia implícitos.

El botón «Registros» abre el registro real de importaciones con el mismo
visor de la aplicación (``ImportLogDialog``): es local, de solo lectura y
funciona sin conexión. No consulta la red, no inicia sesión y no duplica la
prueba de acceso autenticada.

«Crear copia» guarda un directorio con el archivo de configuración copiado
literalmente, el catálogo SQLite verificado y un manifiesto; no añade
credenciales propias ni incluye archivos ``.torrent``, pero la configuración
debe revisarse antes de compartir la copia. «Restaurar copia» solo selecciona
la carpeta y emite ``restore_requested``: la validación, la confirmación y la
preparación las hace ``MainWindow``, que conoce el perfil y el catálogo. Una
solicitud preparada se aplica en el siguiente arranque, nunca desde este
diálogo abierto.
"""

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QVBoxLayout,
)

from .backup import BackupError, create_backup
from .local_review import ImportLog, ImportLogDialog

LOCAL_URL_SUGGESTION = "http://127.0.0.1:8080"
REMOTE_URL_SUGGESTION = "http://192.168.0.X:8080"
URL_PLACEHOLDER = "http(s)://servidor:puerto"
DIAGNOSTICS_TITLE = "Registro de importaciones"
BACKUP_TITLE = "Copia de seguridad"
RESTORE_TITLE = "Restaurar copia"
BACKUP_NOTE = (
    "La copia incluye el archivo de configuración y el catálogo local tal como "
    "están en disco. No incluye archivos .torrent ni descargas. Revise la "
    "carpeta antes de compartirla."
)
RESTORE_PENDING_NOTE = (
    "Hay una restauración preparada. Se aplicará la próxima vez que abra "
    "qbt-elrocho, antes de cargar la configuración y el catálogo. Guardar el "
    "borrador de esta ventana está bloqueado para no restaurar datos no "
    "revisados; cancele la restauración desde aquí si no desea aplicarla."
)
NO_LOCAL_STATE_TEXT = (
    "No hay configuración ni catálogo en disco para copiar. La copia solo "
    "incluye archivos locales de la aplicación; no contacta con el servidor."
)

# Orden visible del selector; el valor interno no cambia (local/remote/offline).
MODE_OPTIONS = (
    ("Sin conexión", "offline"),
    ("En este ordenador", "local"),
    ("En otro ordenador o contenedor", "remote"),
)


class ConnectionDialog(QDialog):
    # La validación y la preparación necesitan el perfil y el catálogo de la
    # ventana; el diálogo solo elige la carpeta.
    restore_requested = Signal(str)
    restore_cancel_requested = Signal()

    def __init__(self, config, parent=None, import_log_path=None, backup_sources=None):
        super().__init__(parent)
        self._config = config
        self._import_log_path = import_log_path
        self.backup_sources = backup_sources
        self.setWindowTitle("Configurar qBitTorrent")
        self.setMinimumWidth(580)
        layout = QVBoxLayout(self)
        self.mode_combo = QComboBox()
        for label, value in MODE_OPTIONS:
            self.mode_combo.addItem(label, value)
        self.mode_combo.setCurrentIndex(self.mode_combo.findData(config.connection_mode))
        layout.addWidget(self.mode_combo)
        layout.addWidget(QLabel("URL de la WebUI de qBitTorrent:"))
        # Valor por defecto recordado para cada modo conectado; la URL del modo
        # activo se conserva al cambiar de opción y vuelve al volver.
        self._mode_urls = {
            "local": self._default_url("local"),
            "remote": self._default_url("remote"),
            "offline": "",
        }
        self.url_edit = QLineEdit(self._mode_urls.get(config.connection_mode, ""))
        self.url_edit.setPlaceholderText(URL_PLACEHOLDER)
        layout.addWidget(self.url_edit)
        self.auth_check = QCheckBox("Usar usuario y contraseña de qBitTorrent")
        layout.addWidget(self.auth_check)
        self.username_edit = QLineEdit()
        self.username_edit.setPlaceholderText("Usuario de qBitTorrent")
        self.username_edit.setAccessibleName("Usuario de qBitTorrent")
        layout.addWidget(self.username_edit)
        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.Password)
        self.password_edit.setPlaceholderText("Contraseña (solo en memoria)")
        self.password_edit.setAccessibleName("Contraseña de qBitTorrent")
        layout.addWidget(self.password_edit)
        self.access_button = QPushButton("Comprobar acceso y funciones")
        self.access_button.setAutoDefault(False)
        self.access_button.setDefault(False)
        layout.addWidget(self.access_button)
        startup_row = QHBoxLayout()
        self.startup_check = QCheckBox("Consultar/Actualizar al inicio")
        self.startup_check.setChecked(config.query_on_startup)
        startup_row.addWidget(self.startup_check)
        # Preferencia global de envío: solo afecta a los torrents que se añadan
        # con esta opción activada; nunca modifica los ya existentes.
        self.force_start_check = QCheckBox("Forzar inicio")
        self.force_start_check.setAccessibleName("Forzar inicio de los torrents enviados")
        self.force_start_check.setChecked(config.force_start)
        self.force_start_check.setToolTip(
            "Añade los torrents nuevos en marcha forzada: ignoran la cola y los "
            "límites de ratio y de tiempo de siembra, así que pueden compartir "
            "indefinidamente; no ignoran los límites de velocidad. No cambia los "
            "torrents ya existentes en el servidor. Requiere qBitTorrent 5.1 o "
            "superior (Web API 2.11.4); la versión se comprueba antes de cada "
            "envío forzado y, si no la admite, no se envía."
        )
        startup_row.addWidget(self.force_start_check)
        startup_row.addStretch(1)
        layout.addLayout(startup_row)
        self.status_label = QLabel("")
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        backup_row = QHBoxLayout()
        self.backup_button = QPushButton("Crear copia")
        self.backup_button.setAccessibleName("Crear copia de seguridad local")
        self.backup_button.clicked.connect(self.choose_backup_destination)
        self.restore_button = QPushButton("Restaurar copia")
        self.restore_button.setAccessibleName("Restaurar copia de seguridad")
        self.restore_button.clicked.connect(self.choose_restore_source)
        for button in (self.backup_button, self.restore_button):
            button.setAutoDefault(False)
            button.setDefault(False)
            backup_row.addWidget(button)
        backup_row.addStretch(1)
        layout.addLayout(backup_row)
        self.backup_note = QLabel(BACKUP_NOTE)
        self.backup_note.setTextFormat(Qt.PlainText)
        self.backup_note.setWordWrap(True)
        layout.addWidget(self.backup_note)
        self.backup_button.setToolTip(self._backup_paths_text())
        row = QHBoxLayout()
        # Mismo visor que el resto de la aplicación: historial real del
        # registro de importaciones, sin red y disponible también sin conexión.
        self.diagnostic_button = QPushButton("Registros")
        self.diagnostic_button.setAccessibleName("Ver registro de importaciones")
        self.diagnostic_button.setToolTip(
            "Muestra el registro de importaciones. No contacta con el servidor "
            "ni usa sus credenciales."
        )
        self.diagnostic_button.clicked.connect(self.show_diagnostics)
        self.save_button = QPushButton("Guardar")
        self.later_button = QPushButton("Configurar más tarde")
        self.later_button.clicked.connect(self.reject)
        for button in (self.diagnostic_button, self.save_button, self.later_button):
            # Intro en la URL no debe activar una consulta o guardar el borrador.
            button.setAutoDefault(False)
            button.setDefault(False)
            row.addWidget(button)
        layout.addLayout(row)
        self._busy = False
        self._restore_pending = False
        self._previous_mode = config.connection_mode
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        self.url_edit.textChanged.connect(self._clear_probe_result)
        self.auth_check.toggled.connect(self._update_mode)
        self.auth_check.toggled.connect(self._clear_probe_result)
        self.username_edit.textChanged.connect(self._clear_probe_result)
        self.password_edit.textChanged.connect(self._clear_probe_result)
        self.finished.connect(self.clear_credentials)
        self._update_mode()

    def _default_url(self, mode: str) -> str:
        """Valor por defecto del modo: lo recordado, la URL activa de ese modo
        o la sugerencia de fábrica, en ese orden."""
        if mode == "local":
            remembered = self._config.local_url
            active = self._config.base_url if self._config.connection_mode == "local" else ""
            return remembered or active or LOCAL_URL_SUGGESTION
        if mode == "remote":
            remembered = self._config.remote_url
            active = self._config.base_url if self._config.connection_mode == "remote" else ""
            return remembered or active or REMOTE_URL_SUGGESTION
        return ""

    def clear_credentials(self):
        self.username_edit.clear()
        self.password_edit.clear()

    def _clear_probe_result(self):
        self.status_label.setStyleSheet("")
        self.status_label.setText("Configuración modificada; conexión pendiente de comprobar.")

    def show_diagnostics(self) -> bool:
        """Abre el registro real de importaciones en el visor compartido.

        Solo lee el archivo local que acompaña al catálogo: no consulta la
        red, no inicia sesión y no modifica el borrador de configuración.
        Devuelve si había un registro disponible.
        """
        if self._import_log_path is None:
            QMessageBox.information(
                self,
                DIAGNOSTICS_TITLE,
                "No hay registro de importaciones: el catálogo no está en disco.",
            )
            return False
        path = Path(self._import_log_path)
        ImportLogDialog(path, ImportLog(path).entries(200), self).exec()
        return True

    def _backup_paths_text(self) -> str:
        """Rutas efectivas que se copiarán; se muestran en el tooltip."""
        sources = self.backup_sources
        if sources is None or not sources.available:
            return "No hay configuración ni catálogo en disco para copiar."
        lines = [
            "Copia local de los archivos indicados; no incluye archivos "
            ".torrent. Revise la carpeta antes de compartirla."
        ]
        if sources.config_path is not None:
            lines.append(f"Configuración: {sources.config_path}")
        if sources.catalog_path is not None:
            lines.append(f"Catálogo: {sources.catalog_path}")
        return "\n".join(lines)

    def _default_backup_directory(self) -> str:
        return str(Path.home())

    def choose_backup_destination(self) -> None:
        """Pide una carpeta y crea la copia; cancelar no escribe nada."""
        sources = self.backup_sources
        if sources is None or not sources.available:
            QMessageBox.information(self, BACKUP_TITLE, NO_LOCAL_STATE_TEXT)
            return
        folder = QFileDialog.getExistingDirectory(
            self,
            "Elegir carpeta para la copia de seguridad",
            self._default_backup_directory(),
        )
        if not folder:
            return
        self.create_backup_at(folder)

    def create_backup_at(self, destination):
        """Crea y verifica la copia en ``destination``; informa sin simular éxito."""
        sources = self.backup_sources
        if sources is None or not sources.available:
            QMessageBox.information(self, BACKUP_TITLE, NO_LOCAL_STATE_TEXT)
            return None
        try:
            result = create_backup(
                destination,
                config_path=sources.config_path,
                catalog_path=sources.catalog_path,
                app_version=sources.app_version,
            )
        except (BackupError, OSError) as exc:
            QMessageBox.warning(
                self,
                BACKUP_TITLE,
                f"No se creó la copia:\n{exc}\n\n"
                "No se ha modificado la configuración ni el catálogo.",
            )
            return None
        QMessageBox.information(self, BACKUP_TITLE, result.summary())
        return result

    def choose_restore_source(self) -> None:
        """Elige la carpeta de la copia; cancelar no cambia nada.

        No valida ni escribe: emite la ruta para que ``MainWindow`` inspeccione
        la copia, pida confirmación y prepare la solicitud. El diálogo no
        posee el catálogo ni debe cerrarlo.
        """
        if self._restore_pending:
            answer = QMessageBox.question(
                self,
                RESTORE_TITLE,
                RESTORE_PENDING_NOTE
                + "\n\n¿Cancelar la restauración preparada?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer == QMessageBox.StandardButton.Yes:
                self.restore_cancel_requested.emit()
            return
        folder = QFileDialog.getExistingDirectory(
            self,
            "Elegir carpeta de la copia para restaurar",
            self._default_backup_directory(),
        )
        if not folder:
            return
        self.restore_requested.emit(folder)

    def set_restore_pending(self, pending: bool) -> None:
        """Bloquea guardar el borrador mientras haya una solicitud preparada."""
        self._restore_pending = bool(pending)
        self.save_button.setEnabled(not self._busy and not self._restore_pending)
        # El botón sigue disponible para poder cancelar la solicitud pendiente.
        self.restore_button.setEnabled(True)
        self.backup_note.setText(
            RESTORE_PENDING_NOTE if self._restore_pending else BACKUP_NOTE
        )

    def _on_mode_changed(self, _index):
        """Cambia el modo y recuerda lo escrito en el modo que se abandona."""
        mode = self.mode_combo.currentData()
        if mode != self._previous_mode:
            self._mode_urls[self._previous_mode] = self.url_edit.text()
            self._previous_mode = mode
            self.url_edit.setText(self._mode_urls.get(mode, ""))
        self._update_mode()
        self._clear_probe_result()

    def _update_mode(self):
        offline = self.mode_combo.currentData() == "offline"
        self.url_edit.setEnabled(not self._busy and not offline)
        self.startup_check.setEnabled(not self._busy and not offline)
        self.access_button.setEnabled(not self._busy and not offline)
        # El registro es local y debe seguir disponible sin conexión (y
        # mientras una consulta está en curso, pues no altera nada).
        self.diagnostic_button.setEnabled(True)
        self.auth_check.setEnabled(not self._busy and not offline)
        auth = self.auth_check.isChecked()
        self.username_edit.setEnabled(not self._busy and not offline and auth)
        self.password_edit.setEnabled(not self._busy and not offline and auth)

    def set_busy(self, busy):
        self._busy = busy
        self.mode_combo.setEnabled(not busy)
        self.save_button.setEnabled(not busy and not self._restore_pending)
        self._update_mode()
