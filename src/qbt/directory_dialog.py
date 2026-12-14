"""Diálogo de configuración de directorios de descarga y subcarpetas por ruta."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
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

from .config import (
    DIRECTORY_KINDS,
    ConfigError,
    DirectoryConfig,
    normalize_server,
    validate_directories,
)
from .style import TABLE_SELECTION_QSS

SUBFOLDER_COLUMN = 2


class DirectoryConfigDialog(QDialog):
    """Edita los directorios del servidor activo: ruta, tipo y subcarpeta.

    La casilla «Subcarpeta» pertenece a cada ruta, no al tipo: dos directorios
    del mismo tipo pueden tener estados distintos. El diálogo solo muestra y
    devuelve los directorios del servidor con el que se abre; las rutas de otros
    servidores se conservan fuera del diálogo.
    """

    def __init__(
        self,
        directories,
        parent: QWidget | None = None,
        browser_opener=None,
        subfolders=None,
        server: str = "",
        *, embedded: bool = False,
    ) -> None:
        super().__init__(parent)
        if embedded:
            self.setWindowFlags(Qt.WindowType.Widget)
        self.setWindowTitle("Configurar directorios de descarga")
        self.resize(760, 520)
        self._result: list[DirectoryConfig] | None = None
        self._browser_opener = browser_opener
        # ``subfolders`` se acepta por compatibilidad con llamadores antiguos,
        # pero ya no se usa: el estado vive en ``DirectoryConfig.subfolder``.
        del subfolders
        self._server = normalize_server(server) or self._infer_server(directories)

        layout = QVBoxLayout(self)

        context = QLabel(
            f"Servidor: {self._server}" if self._server else
            "Sin servidor activo: estas opciones no se aplicarán al conectar otro servidor."
        )
        context.setTextFormat(Qt.TextFormat.PlainText)
        context.setWordWrap(True)
        layout.addWidget(context)

        hint = QLabel(
            '- El botón "Añadir" y ejecutar doble clic sobre una ruta abre el navegador.\n'
            '- Utilizar rutas absolutas: "/mnt/descargas/series" o "C:\\Users\\Javier\\Downloads"\n'
            '- Definir para cada ruta el tipo de archivo que almacenará.\n'
            '- Definir para cada ruta la opción "Subcarpeta" para organizar archivos relacionados (Series).'
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Ruta", "Tipo", "Subcarpeta"])
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.setColumnWidth(0, 470)
        self.table.setColumnWidth(1, 130)
        self.table.setColumnWidth(SUBFOLDER_COLUMN, 110)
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

        if embedded:
            self.add_button.setAutoDefault(False)
            self.remove_button.setAutoDefault(False)
        else:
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
            self._append_row(
                directory.path,
                directory.kind,
                getattr(directory, "subfolder", False),
            )

    @staticmethod
    def _infer_server(directories) -> str:
        for directory in directories:
            server = normalize_server(getattr(directory, "server", ""))
            if server:
                return server
        return ""

    def _append_row(self, path: str, kind: str, subfolder: bool = False) -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)
        self.table.setItem(row, 0, QTableWidgetItem(path))
        combo = QComboBox()
        combo.addItems(DIRECTORY_KINDS)
        combo.setCurrentText(kind if kind in DIRECTORY_KINDS else DIRECTORY_KINDS[0])
        self.table.setCellWidget(row, 1, combo)
        check = QCheckBox()
        check.setChecked(bool(subfolder))
        check.setToolTip(
            "Añadir una subcarpeta con el nombre del título al enviar a esta ruta"
        )
        check.setAccessibleName(f"Subcarpeta para {path or 'la nueva ruta'}")
        check_container = QWidget()
        check_layout = QHBoxLayout(check_container)
        check_layout.setContentsMargins(0, 0, 0, 0)
        check_layout.addWidget(check, alignment=Qt.AlignmentFlag.AlignCenter)
        self.table.setCellWidget(row, SUBFOLDER_COLUMN, check_container)

    def _on_cell_double_clicked(self, row: int, column: int) -> None:
        if column != 0 or self._browser_opener is None:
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
            self._append_row(chosen, DIRECTORY_KINDS[0], False)
            self.table.setCurrentCell(self.table.rowCount() - 1, 0)
            return
        # Sin navegador disponible: fila vacía editable a mano.
        self._append_row("", DIRECTORY_KINDS[0], False)
        last = self.table.rowCount() - 1
        self.table.setCurrentCell(last, 0)
        self.table.editItem(self.table.item(last, 0))

    def _remove_rows(self) -> None:
        rows = sorted({index.row() for index in self.table.selectedIndexes()}, reverse=True)
        for row in rows:
            self.table.removeRow(row)

    @property
    def server(self) -> str:
        return self._server

    def draft(self) -> tuple[DirectoryConfig, ...]:
        return tuple(self._collect())

    def _collect(self) -> list[DirectoryConfig]:
        result = []
        for row in range(self.table.rowCount()):
            path_item = self.table.item(row, 0)
            combo = self.table.cellWidget(row, 1)
            check_widget = self.table.cellWidget(row, SUBFOLDER_COLUMN)
            check = (
                check_widget
                if isinstance(check_widget, QCheckBox)
                else check_widget.findChild(QCheckBox) if check_widget is not None else None
            )
            path = path_item.text() if path_item is not None else ""
            kind = combo.currentText() if isinstance(combo, QComboBox) else DIRECTORY_KINDS[0]
            subfolder = check.isChecked() if isinstance(check, QCheckBox) else False
            result.append(DirectoryConfig(path, kind, self._server, subfolder))
        return result

    def _accept(self) -> None:
        candidates = self._collect()
        try:
            validated = validate_directories(candidates)
        except ConfigError as exc:
            QMessageBox.warning(self, "Directorios no válidos", str(exc))
            return
        # Se conserva la casilla de cada fila aunque la validación normalice la
        # ruta o el servidor.
        self._result = [
            DirectoryConfig(item.path, item.kind, self._server, candidate.subfolder)
            for item, candidate in zip(validated, candidates)
        ]
        self.accept()

    def directories(self) -> list[DirectoryConfig] | None:
        """Devuelve la lista validada tras aceptar; None si se canceló."""
        return self._result

    def subfolder_preferences(self) -> None:
        """Obsoleto: la subcarpeta ya forma parte de cada ``DirectoryConfig``.

        Se mantiene para llamadores antiguos; el diálogo ya no produce
        preferencias globales por tipo y siempre devuelve ``None``.
        """
        return None
