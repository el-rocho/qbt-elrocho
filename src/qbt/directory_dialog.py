"""Diálogo de configuración de directorios de descarga."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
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

from .config import DIRECTORY_KINDS, ConfigError, DirectoryConfig, validate_directories
from .style import TABLE_SELECTION_QSS


class DirectoryConfigDialog(QDialog):
    """Edita la lista de directorios (ruta absoluta + tipo) con validación al aceptar."""

    def __init__(self, directories, parent: QWidget | None = None, browser_opener=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Configurar directorios de descarga")
        self.resize(700, 420)
        self._result: list[DirectoryConfig] | None = None
        self._browser_opener = browser_opener

        layout = QVBoxLayout(self)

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

    def _accept(self) -> None:
        try:
            self._result = list(validate_directories(self._collect()))
        except ConfigError as exc:
            QMessageBox.warning(self, "Directorios no válidos", str(exc))
            return
        self.accept()

    def directories(self) -> list[DirectoryConfig] | None:
        """Devuelve la lista validada tras aceptar; None si se canceló."""
        return self._result
