"""Panel de revisión y catálogo local; el envío lo orquesta la ventana principal."""

from dataclasses import asdict, replace
from difflib import SequenceMatcher
from pathlib import Path, PureWindowsPath
import re
import unicodedata

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QComboBox, QFileDialog, QGroupBox, QHBoxLayout,
    QLabel, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from .catalog import Catalog, CatalogError, LocalRecord
from .classification import Proposal, classify
from .destinations import (
    DestinationProposal,
    candidate_destinations,
    propose_destination,
    propose_destination_with_confidence,
)
from .torrent import TorrentError, read_torrent
from .review import find_matches
from .style import SEND_BUTTON_QSS, TABLE_SELECTION_QSS

KINDS = ("Sin determinar", "Película", "Serie", "Libro", "Otros")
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


def _catalog_title_score(left: str, right: str) -> float:
    """Puntúa títulos tras normalizar acentos, separadores y año final."""
    left_year, right_year = _FINAL_YEAR.search(left), _FINAL_YEAR.search(right)
    left_explicit, right_explicit = _BRACKETED_YEAR.search(left), _BRACKETED_YEAR.search(right)
    if left_explicit and right_explicit and left_year and right_year and left_year.group(1) != right_year.group(1):
        return 0.0
    normalized_left = _catalog_title_key(left)
    normalized_right = _catalog_title_key(right)
    if left_year and right_year and left_year.group(1) == right_year.group(1):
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
    return SequenceMatcher(None, normalized_left, normalized_right).ratio()


def _best_catalog_match(
    records: list[LocalRecord], proposal: Proposal, server: str,
) -> LocalRecord | None:
    """Elige una única coincidencia sólida, usando el tipo cuando se conoce."""
    candidates = [
        record for record in records
        if record.source != proposal.source
        and record.server == server
        and (proposal.kind == "Sin determinar" or record.kind == proposal.kind)
    ]
    # Varias temporadas del mismo título no son identidades competidoras.
    unique = {}
    for record in candidates:
        unique.setdefault((record.kind, record.title), record)
    ranked = sorted(
        ((_catalog_title_score(record.title, proposal.title), record) for record in unique.values()),
        key=lambda item: item[0],
        reverse=True,
    )
    if not ranked or ranked[0][0] < 0.90:
        return None
    if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < 0.04:
        return None
    return ranked[0][1]


def _valid_destination(value: str) -> bool:
    return not value or (not any(ord(char) < 32 for char in value) and (
        value.startswith("/") or PureWindowsPath(value).is_absolute()
    ))


class LocalReviewPanel(QGroupBox):
    def __init__(self, settings, directories, dir_cache, catalog_path=None, server=None,
                 browser_opener=None, send_callback=None) -> None:
        super().__init__("Archivos locales")
        self._directories = directories
        self._dir_cache = dir_cache
        self._server = server if server is not None else (lambda: "")
        self._browser_opener = browser_opener
        self._send_callback = send_callback
        self._rendering = False
        self._last_save_error: str | None = None
        self._records: list[LocalRecord] = []
        self._remote_torrents: list[dict] | None = None
        self._catalog = None
        layout = QVBoxLayout(self)
        self.add_button = QPushButton("Añadir archivos .torrent…")
        self.add_button.clicked.connect(self.choose_files)
        self.remove_button = QPushButton("Quitar selección")
        self.remove_button.clicked.connect(self.remove_selected)
        self.clear_button = QPushButton("Limpiar todo")
        self.clear_button.clicked.connect(self.clear_all)
        self.send_button = QPushButton("Enviar torrents")
        self.send_button.setStyleSheet(SEND_BUTTON_QSS)
        self.send_button.clicked.connect(self._request_send)
        button_row = QHBoxLayout()
        button_row.addWidget(self.add_button)
        button_row.addWidget(self.remove_button)
        button_row.addWidget(self.clear_button)
        button_row.addStretch(1)
        button_row.addWidget(self.send_button)
        layout.addLayout(button_row)
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status_label)
        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(
            ["Archivo", "Tipo", "Título", "Temporada", "Confianza", "Destino", "Incluir", "Avisos"]
        )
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
        self.table.setStyleSheet(TABLE_SELECTION_QSS)
        self.table.setSortingEnabled(True)
        self.table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        layout.addWidget(self.table)
        if catalog_path is None:
            catalog_path = (Path(settings.fileName()).with_suffix(".sqlite3")
                            if hasattr(settings, "fileName") else ":memory:")
        try:
            self._catalog = Catalog(catalog_path)
            self._records = self._catalog.list_records()
        except (CatalogError, OSError) as exc:
            if self._catalog is not None:
                self._catalog.close()
                self._catalog = None
            self.add_button.setEnabled(False)
            self.send_button.setEnabled(False)
            self._error(f"No se pudo abrir el catálogo. No se sobrescribe: {exc}")
        else:
            self.status_label.setToolTip(str(catalog_path))
            self._summary()
            self._verify_sources()
        self._render()

    def _verify_sources(self) -> None:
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
            if updated != record and not self._save(updated):
                break

    def _visible_records(self) -> list[LocalRecord]:
        """Registros del servidor activo; los de otros servidores se ocultan."""
        server = self._server()
        return [record for record in self._records if record.server == server]

    def included_records(self) -> list[LocalRecord]:
        """Revisiones marcadas Incluir y sin error del servidor activo."""
        return [record for record in self._visible_records()
                if record.included and not record.error]

    def _request_send(self) -> None:
        if self._send_callback is not None:
            self._send_callback()

    def refresh(self) -> None:
        """Actualiza el resumen y la tabla con el servidor activo."""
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

    def choose_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self, "Seleccionar torrents", "", "Archivos torrent (*.torrent)"
        )
        self.import_files(files)

    def _destination_options(self, kind: str) -> list[str]:
        options = candidate_destinations(kind, self._directories(), self._records, self._server())
        return [option for option in options if _valid_destination(option)]

    def _proposed_destination(self, kind: str, title: str,
                              season: int | None = None) -> DestinationProposal:
        return propose_destination_with_confidence(
            kind, title, self._directories(), self._records, self._dir_cache(), season,
            self._server(),
        )

    def _on_row_double_clicked(self, row: int, column: int) -> None:
        """Doble clic sobre una fila: Título/Temporada editan; el resto examina el destino."""
        # Título (2) y Temporada (3) conservan la edición con doble clic.
        if column in (2, 3):
            return
        if self._browser_opener is None:
            return
        records = self._visible_records()
        if not 0 <= row < len(records):
            return
        record = records[row]
        chosen = self._browser_opener(record.destination or "")
        if chosen:
            self._choose_destination(record.source, chosen)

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
                     if directory.path == chosen and directory.server == self._server()), None)
        if root is None:
            return chosen
        proposed = propose_destination(
            root.kind, record.title, [root], (), self._dir_cache(), record.season,
            self._server(),
        )
        return proposed or None

    def _choose_destination(self, source: str, chosen: str) -> None:
        """Guarda una ruta elegida en el navegador o el desplegable."""
        self._change(source, destination=chosen)

    def import_files(self, files: list[str]) -> None:
        if self._catalog is None:
            return
        for filename in files:
            source = str(Path(filename).expanduser().resolve())
            previous = next((r for r in self._records if r.source == source), None)
            try:
                identity = read_torrent(source)
            except TorrentError as exc:
                if previous is not None:
                    # Fuente ilegible o corrupta: se conservan las correcciones
                    # manuales y la última identidad conocida; solo se marca el
                    # error y se excluye. No se recalcula la propuesta hasta
                    # volver a leer un torrent válido.
                    if not self._save(replace(previous, error=str(exc), included=False)):
                        break
                    continue
                proposal = classify(source)
                v1, v2, error = None, None, str(exc)
            else:
                if previous is not None and (identity.info_hash_v1, identity.info_hash_v2) == (
                    previous.info_hash_v1, previous.info_hash_v2
                ):
                    if previous.error:
                        self._save(replace(previous, error="", included=False))
                    continue  # Reimportar la misma identidad conserva las correcciones.
                proposal = classify(source)
                v1, v2, error = identity.info_hash_v1, identity.info_hash_v2, ""
                matches, _ = find_matches(v1, v2, proposal.title, [
                    asdict(r) for r in self._records
                    if r.source != source and r.server == self._server()
                ])
                if len(matches) == 1:
                    match = matches[0]
                    kind = match["kind"] if match["kind"] != "Sin determinar" else proposal.kind
                    proposal = replace(proposal, kind=kind, title=match["title"],
                                       season=match["season"], quality=match["quality"],
                                       confidence="catálogo")
                else:
                    identity = _best_catalog_match(self._records, proposal, self._server())
                    if identity is not None:
                        proposal = replace(proposal, title=identity.title, kind=identity.kind,
                                           confidence="título")
            destination_proposal = self._proposed_destination(
                proposal.kind, proposal.title, proposal.season
            )
            # La columna Confianza describe el destino. La procedencia del
            # título solo se muestra cuando el destino también es inequívoco;
            # una raíz ambigua o el respaldo rebajan la confianza aunque el
            # título proceda del catálogo.
            confidence = (
                proposal.confidence
                if proposal.confidence in ("catálogo", "título")
                and destination_proposal.confidence == "alta"
                else destination_proposal.confidence
            )
            record = LocalRecord(source, v1, v2, proposal.kind, proposal.title,
                                 proposal.season, proposal.quality, confidence,
                                 destination_proposal.destination,
                                 not error and previous is None, error,
                                 server=self._server())
            exact, _similar = find_matches(v1, v2, record.title,
                                            [asdict(r) for r in self._records
                                             if r.source != source and r.server == self._server()]
                                            + (self._remote_torrents or []))
            if exact:
                record = replace(record, included=False)
            if not self._save(record):
                break
        self._render()

    def _save(self, record: LocalRecord) -> bool:
        try:
            self._catalog.save(record)
        except CatalogError as exc:
            self._last_save_error = f"No se guardó la revisión; se conserva el último valor guardado. {exc}"
            self._error(self._last_save_error)
            self._render()
            return False
        self._last_save_error = None
        for index, previous in enumerate(self._records):
            if previous.source == record.source:
                self._records[index] = record
                break
        else:
            self._records.append(record)
        self._summary()
        return True

    def _warnings(self, record: LocalRecord) -> str:
        if record.error:
            return record.error
        exact, similar = find_matches(
            record.info_hash_v1, record.info_hash_v2, record.title,
            [asdict(r) for r in self._visible_records() if r.source != record.source],
        )
        remote_exact, remote_similar = find_matches(
            record.info_hash_v1, record.info_hash_v2, record.title,
            self._remote_torrents or [],
        )
        messages = []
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
            messages.append("Elegir destino")
        return "; ".join(messages)

    def _render(self) -> None:
        self._rendering = True
        sorting_enabled = self.table.isSortingEnabled()
        self.table.setSortingEnabled(False)
        self.table.blockSignals(True)
        try:
            records = self._visible_records()
            self.table.setRowCount(len(records))
            for row, record in enumerate(records):
                values = [Path(record.source).name, record.kind, record.title,
                          f"{record.season:02d}" if record.season is not None else "—",
                          record.confidence, record.destination, "", self._warnings(record)]
                for column, value in enumerate(values):
                    # Las celdas con desplegable (1 y 5) no duplican el texto en
                    # el item: lo dibuja el propio desplegable. Evita el texto
                    # fantasma por superposición.
                    item = QTableWidgetItem("" if column in (1, 5) else value)
                    item.setData(Qt.ItemDataRole.UserRole, record.source)
                    if column not in (2, 3):
                        item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                    if column == 6:
                        item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                        item.setCheckState(Qt.Checked if record.included else Qt.Unchecked)
                    item.setToolTip(value if column else record.source)
                    self.table.setItem(row, column, item)
                kind = QComboBox()
                kind.addItems(KINDS)
                kind.setCurrentText(record.kind)
                kind.currentTextChanged.connect(
                    lambda text, source=record.source: self._change(source, kind=text)
                )
                self.table.setCellWidget(row, 1, kind)
                destination = QComboBox()
                destination.setEditable(True)
                destination.setInsertPolicy(QComboBox.NoInsert)
                choices = self._destination_options(record.kind)
                destination.addItems([choice for choice in choices if choice])
                destination.setEditText(record.destination)
                destination.activated.connect(
                    lambda _index, source=record.source, combo=destination:
                    self._choose_destination(source, combo.currentText().strip())
                )
                destination.lineEdit().editingFinished.connect(
                    lambda source=record.source, combo=destination:
                    self._change(source, destination=combo.currentText().strip())
                )
                self.table.setCellWidget(row, 5, destination)
            self.table.resizeRowsToContents()
        finally:
            self.table.blockSignals(False)
            self.table.setSortingEnabled(sorting_enabled)
            self._rendering = False

    def _change(self, source: str, **changes) -> None:
        if self._rendering or self._catalog is None:
            return
        record = next(record for record in self._records if record.source == source)
        if "destination" in changes:
            raw = changes["destination"]
            if raw == record.destination:
                # Al abrir el popup el lineEdit pierde el foco y emite
                # editingFinished con el mismo texto (también vacío); reconstruir
                # aquí el desplegable lo cerraría sin que hubiera cambio real.
                return
            if not _valid_destination(raw):
                self._reject("Destino no válido: indique una ruta absoluta sin caracteres de control.")
                self._render()
                return
            destination = self._selected_root_destination(record, raw)
            if destination is None:
                self._reject("No se puede proponer una subcarpeta segura; elija el destino manualmente.")
                self._render()
                return
            changes["destination"] = destination
        if "kind" in changes or "season" in changes or "title" in changes:
            prior = [record for record in self._records if record.source != source]
            new_kind = changes.get("kind", record.kind)
            new_title = changes.get("title", record.title)
            new_season = changes.get("season", record.season)
            old_proposal = propose_destination(
                record.kind, record.title, self._directories(), prior, self._dir_cache(),
                record.season, self._server(),
            )
            # Un destino vacío solo se recalcula si no lo vació el usuario:
            # una elección manual (incluida «sin destino») se conserva.
            if record.destination == old_proposal or (
                not record.destination and record.confidence != "manual"
            ):
                changes["destination"] = propose_destination(
                    new_kind, new_title, self._directories(), prior, self._dir_cache(),
                    new_season, self._server(),
                )
                # La confianza califica la certeza del destino recalculado. Una
                # corrección de título, tipo o temporada mantiene «manual» solo
                # si el destino es inequívoco; si sigue siendo ambiguo conserva
                # «baja» (o «media»), para que otra temporada no lo herede como
                # «alta».
                destination_confidence = propose_destination_with_confidence(
                    new_kind, new_title, self._directories(), prior, self._dir_cache(),
                    new_season, self._server(),
                ).confidence
                changes["confidence"] = (
                    "manual" if destination_confidence == "alta" else destination_confidence
                )
        if "destination" in changes:
            # Una ruta elegida o escrita por el usuario deja de ser una
            # propuesta automática; su confianza es manual. Si el destino se
            # recalculó junto con título, tipo o temporada, ya trae su propia
            # confianza y no se sobrescribe.
            changes.setdefault("confidence", "manual")
            # El destino queda asociado al servidor para el que se elige.
            changes["server"] = self._server()
        self._save(replace(record, **changes))
        self._render()

    def _item_changed(self, item: QTableWidgetItem) -> None:
        if self._rendering:
            return
        source = item.data(Qt.ItemDataRole.UserRole)
        record = next((record for record in self._records if record.source == source), None)
        if record is None:
            return
        column, text = item.column(), item.text().strip()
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
        elif column == 6:
            changes = {"included": item.checkState() == Qt.Checked and not record.error}
        if changes:
            self._change(record.source, **changes)

    def commit_edits(self) -> bool:
        focused = QApplication.focusWidget()
        if focused is not None and self.table.isAncestorOf(focused):
            self._last_save_error = None
            self.add_button.setFocus(Qt.OtherFocusReason)
            return self._last_save_error is None
        return True

    def _selected_sources(self) -> list[str]:
        rows = sorted({index.row() for index in self.table.selectedIndexes()}, reverse=True)
        return [
            item.data(Qt.ItemDataRole.UserRole)
            for row in rows
            if (item := self.table.item(row, 0)) is not None
            and isinstance(item.data(Qt.ItemDataRole.UserRole), str)
        ]

    def remove_selected(self) -> None:
        """Quita de la revisión local las filas seleccionadas; no toca el disco."""
        if self._catalog is None or not self.commit_edits():
            return
        sources = self._selected_sources()
        if not sources:
            return
        try:
            for source in sources:
                self._catalog.delete(source)
        except CatalogError as exc:
            self._error(f"No se quitó la selección; el catálogo queda intacto. {exc}")
            return
        removed = set(sources)
        self._records = [record for record in self._records if record.source not in removed]
        self._last_save_error = None
        self._summary()
        self._render()

    def clear_all(self) -> None:
        """Vacía la revisión del servidor activo tras confirmar; no borra .torrent."""
        if self._catalog is None or not self.commit_edits():
            return
        sources = [record.source for record in self._visible_records()]
        if not sources:
            return
        server = self._server()
        scope = f" del servidor «{server}»" if server else " (sin servidor)"
        answer = QMessageBox.question(
            self,
            "Limpiar el catálogo",
            f"Se quitarán todas las revisiones guardadas{scope}. "
            "Las de otros servidores se conservan. "
            "Los archivos .torrent del disco no se borran.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            for source in sources:
                self._catalog.delete(source)
        except CatalogError as exc:
            self._error(f"No se limpió el catálogo; queda intacto. {exc}")
            return
        removed = set(sources)
        self._records = [record for record in self._records if record.source not in removed]
        self._last_save_error = None
        self._summary()
        self._render()

    def set_remote_torrents(self, torrents: list[dict] | None) -> None:
        self.commit_edits()
        rejected = self._last_save_error
        self._remote_torrents = torrents
        failed = False
        if torrents is not None and self._catalog is not None:
            for record in list(self._visible_records()):
                exact, _similar = find_matches(record.info_hash_v1, record.info_hash_v2,
                                               record.title, torrents)
                if exact and record.included:
                    if not self._save(replace(record, included=False)):
                        failed = True
                        break
        self._render()
        if not failed and self._catalog is not None:
            self._summary()
        if rejected and not failed:
            # Un guardado automático de la consulta no debe tapar el rechazo.
            self._reject(rejected)

    def close_catalog(self) -> None:
        if self._catalog is not None:
            self._catalog.close()
            self._catalog = None
