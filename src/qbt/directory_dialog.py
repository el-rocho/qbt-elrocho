"""Diálogo de configuración de directorios de descarga y de subcarpetas por tipo."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .config import (
    DIRECTORY_KINDS,
    ConfigError,
    DirectoryConfig,
    SubfolderConfig,
    normalize_server,
    validate_directories,
    validate_subfolders,
)
from .style import TABLE_SELECTION_QSS


class DirectoryConfigDialog(QDialog):
    """Edita los directorios (ruta absoluta + tipo) y las subcarpetas por tipo.

    Las preferencias de subcarpeta son independientes por servidor y tipo: el
    diálogo solo muestra y devuelve las del servidor con el que se abre. El
    resto de servidores se conserva fuera del diálogo, con
    ``config.replace_subfolders``.
    """

    def __init__(
        self,
        directories,
        parent: QWidget | None = None,
        browser_opener=None,
        subfolders=None,
        server: str = "",
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Configurar directorios de descarga")
        self.resize(700, 520)
        self._result: list[DirectoryConfig] | None = None
        self._subfolder_result: list[SubfolderConfig] | None = None
        self._browser_opener = browser_opener
        # Servidor del diálogo: el explícito, el de los directorios recibidos o,
        # en su defecto, el de las preferencias recibidas.
        self._server = normalize_server(server) or self._infer_server(directories, subfolders)
        initial = {
            entry.kind: entry.enabled
            for entry in (subfolders or ())
            if isinstance(entry, SubfolderConfig)
            and normalize_server(entry.server) == self._server
        }

        layout = QVBoxLayout(self)

        context = QLabel(
            f"Servidor: {self._server}" if self._server else
            "Sin servidor activo: estas opciones no se aplicarán al conectar otro servidor."
        )
        context.setTextFormat(Qt.TextFormat.PlainText)
        context.setWordWrap(True)
        layout.addWidget(context)

        hint = QLabel(
            "Rutas absolutas tal como las ve qBittorrent (p. ej. C:\\Descargas o /home/usuario/Descargas). "
            "Doble clic sobre una fila o «Añadir» abre el navegador de carpetas; "
            "solo se consulta el nivel inmediato."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["Ruta", "Tipo"])
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.table.setColumnWidth(0, 480)
        self.table.setColumnWidth(1, 140)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setStyleSheet(TABLE_SELECTION_QSS)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.EditKeyPressed)
        self.table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        layout.addWidget(self.table, 1)

        subfolder_box = QGroupBox("Subcarpeta propia por tipo")
        subfolder_layout = QVBoxLayout(subfolder_box)
        subfolder_note = QLabel(
            "Marque los tipos en los que el envío debe usar una subcarpeta. "
            "Se guarda por servidor; desmarcado (valor por defecto) no se añade."
        )
        subfolder_note.setWordWrap(True)
        subfolder_layout.addWidget(subfolder_note)
        checks_row = QHBoxLayout()
        self.subfolder_checks: dict[str, QCheckBox] = {}
        for kind in DIRECTORY_KINDS:
            check = QCheckBox(kind)
            check.setChecked(initial.get(kind, False))
            self.subfolder_checks[kind] = check
            checks_row.addWidget(check)
        checks_row.addStretch(1)
        subfolder_layout.addLayout(checks_row)
        layout.addWidget(subfolder_box)

        row_buttons = QHBoxLayout()
        self.add_button = QPushButton("Añadir")
        self.add_button.clicked.connect(self._add_row)
        self.remove_button = QPushButton("Quitar selección")
        self.remove_button.clicked.connect(self._remove_rows)
        row_buttons.addWidget(self.add_button)
        row_buttons.addWidget(self.remove_button)
        row_buttons.addStretch(1)
        layout.addLayout(row_buttons)

        confirm = QHBoxLayout()
        confirm.addStretch(1)
        ok_button = QPushButton("Aceptar")
        ok_button.setDefault(True)
        ok_button.clicked.connect(self._accept)
        cancel_button = QPushButton("Cancelar")
        cancel_button.clicked.connect(self.reject)
        confirm.addWidget(ok_button)
        confirm.addWidget(cancel_button)
        layout.addLayout(confirm)

        for directory in directories:
            self._append_row(directory.path, directory.kind)

    @staticmethod
    def _infer_server(directories, subfolders) -> str:
        for directory in directories:
            server = normalize_server(getattr(directory, "server", ""))
            if server:
                return server
        for entry in subfolders or ():
            if isinstance(entry, SubfolderConfig) and entry.server:
                return normalize_server(entry.server)
        return ""

    def _append_row(self, path: str, kind: str) -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setItem(row, 0, QTableWidgetItem(path))
        combo = QComboBox()
        combo.addItems(DIRECTORY_KINDS)
        combo.setCurrentText(kind if kind in DIRECTORY_KINDS else DIRECTORY_KINDS[0])
        self.table.setCellWidget(row, 1, combo)

    def _on_cell_double_clicked(self, row: int, _column: int) -> None:
        if self._browser_opener is None:
            return
        item = self.table.item(row, 0)
        if item is None:
            return
        chosen = self._browser_opener(item.text().strip())
        if chosen:
            item.setText(chosen)

    def _add_row(self) -> None:
        if self._browser_opener is not None:
            chosen = self._browser_opener("")
            if not chosen:
                return
            self._append_row(chosen, DIRECTORY_KINDS[0])
            self.table.setCurrentCell(self.table.rowCount() - 1, 0)
            return
        # Sin navegador disponible: fila vacía editable a mano.
        self._append_row("", DIRECTORY_KINDS[0])
        last = self.table.rowCount() - 1
        self.table.setCurrentCell(last, 0)
        self.table.editItem(self.table.item(last, 0))

    def _remove_rows(self) -> None:
        rows = sorted({index.row() for index in self.table.selectedIndexes()}, reverse=True)
        for row in rows:
            self.table.removeRow(row)

    def _collect(self) -> list[DirectoryConfig]:
        result = []
        for row in range(self.table.rowCount()):
            path_item = self.table.item(row, 0)
            combo = self.table.cellWidget(row, 1)
            path = path_item.text() if path_item is not None else ""
            kind = combo.currentText() if combo is not None else DIRECTORY_KINDS[0]
            result.append(DirectoryConfig(path, kind))
        return result

    def _collect_subfolders(self) -> list[SubfolderConfig]:
        """Una preferencia por cada uno de los cinco tipos, para este servidor."""
        return [
            SubfolderConfig(self._server, kind, self.subfolder_checks[kind].isChecked())
            for kind in DIRECTORY_KINDS
        ]

    def _accept(self) -> None:
        try:
            directories = list(validate_directories(self._collect()))
            subfolders = list(validate_subfolders(self._collect_subfolders()))
        except ConfigError as exc:
            QMessageBox.warning(self, "Directorios no válidos", str(exc))
            return
        self._result = directories
        self._subfolder_result = subfolders
        self.accept()

    def directories(self) -> list[DirectoryConfig] | None:
        """Devuelve la lista validada tras aceptar; None si se canceló."""
        return self._result

    def subfolder_preferences(self) -> list[SubfolderConfig] | None:
        """Preferencias de subcarpeta del servidor del diálogo tras aceptar.

        Devuelve las cinco entradas (una por tipo) o None si no se aceptó. Los
        demás servidores no aparecen: se conservan al integrar el resultado.
        """
        return self._subfolder_result
