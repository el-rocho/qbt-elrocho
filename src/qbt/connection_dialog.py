"""Configuración de conexión sin efectos de red ni persistencia implícitos.

El botón «Diagnóstico» abre el registro real de importaciones con el mismo
visor de la aplicación (``ImportLogDialog``): es local, de solo lectura y
funciona sin conexión. No consulta la red, no inicia sesión y no duplica la
prueba de acceso autenticada.
"""

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QVBoxLayout,
)

from .local_review import ImportLog, ImportLogDialog

LOCAL_URL_SUGGESTION = "http://127.0.0.1:8080"
REMOTE_URL_SUGGESTION = "http://192.168.0.X:8080"
URL_PLACEHOLDER = "http(s)://servidor:puerto"
DIAGNOSTICS_TITLE = "Registro de importaciones"

# Orden visible del selector; el valor interno no cambia (local/remote/offline).
MODE_OPTIONS = (
    ("Sin conexión", "offline"),
    ("En este ordenador", "local"),
    ("En otro ordenador o contenedor", "remote"),
)


class ConnectionDialog(QDialog):
    def __init__(self, config, parent=None, import_log_path=None):
        super().__init__(parent)
        self._config = config
        self._import_log_path = import_log_path
        self.setWindowTitle("Configurar qBittorrent")
        self.setMinimumWidth(580)
        layout = QVBoxLayout(self)
        intro = QLabel(
            "Elija dónde se ejecuta qBittorrent. Puede configurar la conexión más tarde "
            "y seguir revisando archivos .torrent sin conexión."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.mode_combo = QComboBox()
        for label, value in MODE_OPTIONS:
            self.mode_combo.addItem(label, value)
        self.mode_combo.setCurrentIndex(self.mode_combo.findData(config.connection_mode))
        layout.addWidget(self.mode_combo)
        layout.addWidget(QLabel("URL de la WebUI de qBittorrent:"))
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
        hint = QLabel(
            "Las direcciones prellenadas son solo sugerencias: compruebe la dirección y "
            "el puerto de la WebUI. En «En otro ordenador o contenedor» sustituya la X de "
            "192.168.0.X por la dirección real del equipo. La sesión del navegador no se "
            "comparte. No desactive la autenticación del servidor; puede introducir sus "
            "credenciales aquí o continuar con la revisión local. HTTP no cifra las "
            "credenciales: utilice HTTPS fuera de un entorno de confianza."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.auth_check = QCheckBox("Usar usuario y contraseña de qBittorrent")
        layout.addWidget(self.auth_check)
        self.username_edit = QLineEdit()
        self.username_edit.setPlaceholderText("Usuario de qBittorrent")
        self.username_edit.setAccessibleName("Usuario de qBittorrent")
        layout.addWidget(self.username_edit)
        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.Password)
        self.password_edit.setPlaceholderText("Contraseña (solo en memoria)")
        self.password_edit.setAccessibleName("Contraseña de qBittorrent")
        layout.addWidget(self.password_edit)
        self.access_button = QPushButton("Comprobar acceso y funciones")
        self.access_button.setAutoDefault(False)
        self.access_button.setDefault(False)
        layout.addWidget(self.access_button)
        self.startup_check = QCheckBox("Consultar automáticamente al iniciar")
        self.startup_check.setChecked(config.query_on_startup)
        layout.addWidget(self.startup_check)
        self.status_label = QLabel("No se conecta ni se guarda nada hasta que lo indique.")
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        row = QHBoxLayout()
        # Mismo visor que el resto de la aplicación: historial real del
        # registro de importaciones, sin red y disponible también sin conexión.
        self.diagnostic_button = QPushButton("Diagnóstico")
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
        self.save_button.setEnabled(not busy)
        self._update_mode()
