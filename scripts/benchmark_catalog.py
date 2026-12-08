#!/usr/bin/env python3
"""Benchmark reproducible del catálogo local de qbt-elrocho.

Mide, con ``time.perf_counter``, las operaciones que el usuario percibe lentas
al crecer el catálogo: importación, apertura, búsqueda incremental (una pulsación
por muestra), limpieza de la búsqueda, filtros, ordenación, marcar «Incluir»,
edición de título y refresco remoto sintético con historial de envíos. Todo el
estado (SQLite, QSettings, registro de importaciones, torrents sintéticos) vive
bajo ``--out`` (por defecto, el directorio temporal del sistema); el catálogo
real del usuario nunca se abre.

Uso típico (Linux sin libEGL del sistema)::

    QT_QPA_PLATFORM=offscreen \\
    LD_LIBRARY_PATH=/home/hermes/.hermes/tools/headless-egl \\
    .venv/bin/python scripts/benchmark_catalog.py \\
        --sizes 100,350,700 --out /ruta/scratch/bench

Para el baseline de un commit, sin que el árbol de trabajo pueda cambiar a
mitad de la medición::

    ... --snapshot-src --src /ruta/al/repo/src --label baseline-17d0f2d

``--snapshot-src`` copia ``--src`` a ``<out>/src_snapshot`` y fija
``sys.path`` sobre la copia ANTES de importar ``qbt``; el JSON incluye el hash
SHA-256 de cada archivo importado para demostrar que la medición no cambió.

Windows: el script no usa señales, ``fork``, permisos POSIX ni rutas fijas;
basta ``python scripts\\benchmark_catalog.py --sizes 100,350,700``. Que el
benchmark funcione en Windows no se ha ejecutado aquí: la única verificación
real de esta entrega es la de Linux/offscreen anotada en el informe.
"""

from __future__ import annotations

import argparse
import cProfile
import gc
import hashlib
import io
import json
import math
import os
import platform
import pstats
import random
import shutil
import socket
import sqlite3
import statistics
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

SERVER = "http://127.0.0.1:8080"
DEFAULT_SIZES = (100, 350, 700)
SCHEMA = 1

# Presupuestos deliberadamente generosos: base + milisegundos por fila. Se
# validan solo con --validate-budgets y se comparan con el percentil 95 (o el
# máximo con menos de 5 muestras). No son objetivos de rendimiento finos: si
# fallan, la operación escala claramente peor que el catálogo.
DEFAULT_BUDGETS_MS = {
    "open": (2000.0, 10.0),
    "search": (1000.0, 10.0),
    "search_clear": (1000.0, 10.0),
    "filter": (800.0, 8.0),
    "sort": (500.0, 2.0),
    "mark": (800.0, 10.0),
    "edit": (1000.0, 10.0),
    "remote_refresh": (1000.0, 12.0),
    "cleanup": (6000.0, 2.0),
}

PROFILABLE = (
    "open", "search", "filter", "sort", "mark", "edit", "remote_refresh",
)


# --------------------------------------------------------------------------
# utilidades
# --------------------------------------------------------------------------

def now_stamp() -> str:
    return datetime.now().strftime("%Y%m%dT%H%M%S")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def hash_tree(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): sha256_file(path)
        for path in sorted(root.rglob("*.py"))
        if "__pycache__" not in path.parts
    }


def percentile(sorted_values: list[float], fraction: float) -> float:
    if not sorted_values:
        return 0.0
    index = max(0, min(len(sorted_values) - 1,
                       math.ceil(fraction * len(sorted_values)) - 1))
    return sorted_values[index]


def summarize(name: str, samples: list[float], count: int) -> dict:
    ordered = sorted(samples)
    total = sum(samples)
    return {
        "name": name,
        "count": count,
        "samples": len(samples),
        "samples_s": [round(value, 6) for value in samples],
        "total_s": round(total, 6),
        "min_s": round(ordered[0], 6),
        "median_s": round(statistics.median(ordered), 6),
        "p95_s": round(percentile(ordered, 0.95), 6),
        "max_s": round(ordered[-1], 6),
        "per_item_ms": round(total / max(count, 1) * 1000.0, 3),
    }


def budget_key(name: str) -> str | None:
    for key in DEFAULT_BUDGETS_MS:
        if name == key or name.startswith(key + "_"):
            return key
    return None


class ResultsWriter:
    """Guarda el JSON tras cada operación para no perder progreso."""

    def __init__(self, path: Path, data: dict) -> None:
        self.path = path
        self.data = data
        self.last_error: str | None = None

    def flush(self) -> None:
        temporary = self.path.with_name(self.path.name + ".tmp")
        try:
            temporary.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )
            os.replace(temporary, self.path)
        except OSError as exc:  # un disco lleno no debe ocultar el progreso
            self.last_error = str(exc)
            print(f"  aviso: no se pudo escribir {self.path}: {exc}", file=sys.stderr)


def install_network_guard() -> None:
    """Cualquier intento de abrir una conexión aborta el benchmark."""

    def blocked_connect(self, address):  # noqa: ANN001 - firma de socket
        raise RuntimeError(f"red prohibida: intento de conexión a {address!r}")

    def blocked_create_connection(address, *args, **kwargs):
        raise RuntimeError(f"red prohibida: intento de conexión a {address!r}")

    def blocked_getaddrinfo(host, *args, **kwargs):
        raise RuntimeError(f"red prohibida: resolución DNS de {host!r}")

    socket.socket.connect = blocked_connect  # type: ignore[method-assign]
    socket.create_connection = blocked_create_connection  # type: ignore[assignment]
    socket.getaddrinfo = blocked_getaddrinfo  # type: ignore[assignment]


def git_info(repo: Path) -> dict:
    info = {"path": str(repo)}
    try:
        import subprocess

        info["commit"] = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=15, check=True,
        ).stdout.strip()
        status = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain=v1"],
            capture_output=True, text=True, timeout=15, check=True,
        ).stdout
        info["dirty"] = bool(status.strip())
        info["status"] = status.splitlines()[:40]
    except Exception as exc:  # git ausente o directorio sin repositorio
        info["error"] = str(exc)
    return info


def environment_info() -> dict:
    env = {
        "python": sys.version,
        "python_executable": sys.executable,
        "implementation": platform.python_implementation(),
        "platform": platform.platform(),
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "cpu_count": os.cpu_count(),
        "sqlite_version": sqlite3.sqlite_version,
        "pid": os.getpid(),
        "tmpdir": tempfile.gettempdir(),
        "QT_QPA_PLATFORM": os.environ.get("QT_QPA_PLATFORM", ""),
        "LD_LIBRARY_PATH": os.environ.get("LD_LIBRARY_PATH", ""),
        "TMPDIR": os.environ.get("TMPDIR", ""),
        "cwd": str(Path.cwd()),
    }
    if hasattr(os, "sysconf") and "SC_PAGE_SIZE" in os.sysconf_names and "SC_PHYS_PAGES" in os.sysconf_names:
        try:
            env["ram_total_mib"] = round(
                os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / (1024 * 1024), 1
            )
        except (ValueError, OSError):
            pass
    return env


def copy_source(src: Path, destination: Path) -> dict:
    """Copia el paquete antes de importarlo y verifica que no cambió."""

    original = hash_tree(src)
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(
        src, destination,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    copied = hash_tree(destination)
    if original != copied:
        raise RuntimeError("la copia del código fuente no coincide byte a byte")
    return {"files": len(copied), "sha256": copied}


# --------------------------------------------------------------------------
# preparación del escenario
# --------------------------------------------------------------------------

def roots_for(server: str, DirectoryConfig):
    from catalog_fixture import default_directories

    return [
        DirectoryConfig(spec.path, spec.kind, server=server, subfolder=spec.subfolder)
        for spec in default_directories()
    ]


def _title_slug(title: str) -> str:
    import re
    import unicodedata

    text = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^A-Za-z0-9]+", " ", text).strip() or "sin titulo"


def destination_for(fixture, roots) -> str:
    by_kind = {
        "Película": roots[0].path,
        "Serie": roots[1].path,
        "Libro": roots[2].path,
        "Otros": roots[3].path,
        "Sin determinar": roots[3].path,
    }
    base = by_kind.get(fixture.kind, roots[3].path)
    if fixture.index % 5 == 0 and fixture.kind != "Libro":
        return f"{base}/{_title_slug(fixture.title)}"
    return base


def confidence_for(fixture) -> str:
    if fixture.index % 11 == 0:
        return "manual"
    if fixture.index % 13 == 0:
        return "media"
    return "alta"


def seed_catalog(path: Path, fixtures, roots, server: str, LocalRecord, Catalog):
    """Escribe el catálogo por SQL directo: operación de preparación, no medida
    como si fuera una importación real del panel."""

    catalog = Catalog(str(path))
    records = []
    try:
        with catalog.batch():
            for fixture in fixtures:
                record = LocalRecord(
                    str(fixture.path),
                    fixture.info_hash_v1,
                    None,
                    fixture.kind,
                    fixture.title,
                    fixture.season,
                    fixture.quality,
                    confidence_for(fixture),
                    destination_for(fixture, roots),
                    fixture.index % 7 != 0,
                    "",
                    server,
                )
                catalog.save(record)
                records.append((fixture, record))
    finally:
        catalog.close()
    return records


def seed_history(path: Path, records, server: str, Catalog) -> int:
    """Historial sintético: envíos correctos repartidos en el último año."""

    now = datetime.now(timezone.utc)
    sends = 0
    catalog = Catalog(str(path))
    try:
        with catalog.batch():
            for fixture, record in records:
                if fixture.index % 7 != 0:
                    continue
                days = (fixture.index * 3) % 380
                if fixture.index % 21 == 0:
                    days = fixture.index % 6
                sent_at = (now - timedelta(days=days)).isoformat().replace("+00:00", "Z")
                catalog.record_send(record, server, sent_at, "ok")
                sends += 1
            # Errores históricos: no deben contar como envío correcto.
            for fixture, record in records[: max(1, len(records) // 30)]:
                if fixture.index % 7 == 0:
                    continue
                sent_at = (now - timedelta(days=45)).isoformat().replace("+00:00", "Z")
                catalog.record_send(record, server, sent_at, "error", "Fallo sintético")
    finally:
        catalog.close()
    return sends


def measure_commit_cost(path: Path, Catalog, LocalRecord, iterations: int = 15,
                        profile: bool = False) -> dict:
    """Coste de un ``COMMIT`` de SQLite en el sistema de archivos elegido.

    En algunos sistemas (por ejemplo, overlayfs con fsync lento) cada guardado
    cuesta cientos de milisegundos por motivos de E/S y no por el algoritmo del
    catálogo. Se mide aparte para que el lector pueda separar ambos efectos.
    """

    catalog = Catalog(str(path))
    values: list[float] = []
    cpu_values: list[float] = []
    profiler = cProfile.Profile() if profile else None
    try:
        for index in range(iterations):
            record = LocalRecord(
                f"/bench/sonda/{index}.torrent",
                hashlib.sha1(f"sonda-{index}".encode("ascii")).hexdigest(),
                None, "Película", f"Sonda {index}", None, "1080p", "alta",
                "D:/bench/media/movies", False, "", SERVER,
            )
            started = time.perf_counter()
            cpu_started = time.process_time()
            if profiler is not None:
                profiler.enable()
            catalog.save(record)
            if profiler is not None:
                profiler.disable()
            cpu_values.append(time.process_time() - cpu_started)
            values.append(time.perf_counter() - started)
    finally:
        catalog.close()
    median = statistics.median(values)
    result = {
        "iterations": iterations,
        "median_ms": round(median * 1000.0, 3),
        "max_ms": round(max(values) * 1000.0, 3),
        "cpu_median_ms": round(statistics.median(cpu_values) * 1000.0, 3),
        "cpu_fraction": round(sum(cpu_values) / max(sum(values), 1e-9), 4),
        "path": str(path),
    }
    if profiler is not None:
        top = []
        for (filename, line, func), (cc, nc, tt, ct, _callers) in pstats.Stats(profiler).stats.items():
            top.append({
                "func": f"{func} ({Path(filename).name}:{line})",
                "ncalls": nc,
                "tottime_s": round(tt, 6),
                "cumtime_s": round(ct, 6),
            })
        top.sort(key=lambda entry: entry["cumtime_s"], reverse=True)
        result["top_cumtime"] = top[:10]
    return result


def build_remote_snapshot(records, roots) -> list[dict]:
    """Fotografía remota completa: 30 % de las identidades + ruido válido."""

    from catalog_fixture import remote_name

    snapshot: list[dict] = []
    for fixture, record in records:
        if fixture.index % 3 != 0:
            continue
        snapshot.append({
            "hash": record.info_hash_v1,
            "name": remote_name(fixture),
            "save_path": record.destination,
            "progress": 1.0,
            "state": "uploading",
        })
    for extra in range(20):
        title = ("Bruma", "Ocaso", "Tundra", "Marea", "Cobre")[extra % 5]
        snapshot.append({
            "hash": hashlib.sha1(f"remoto-{extra}".encode("ascii")).hexdigest(),
            "name": f"{title}.Extra.{extra:02d}.mkv",
            "save_path": roots[extra % len(roots)].path,
            "progress": 1.0,
            "state": "uploading",
        })
    return snapshot


# --------------------------------------------------------------------------
# medidas
# --------------------------------------------------------------------------

class SizeRun:
    def __init__(self, size: int, options, writer: ResultsWriter, section: dict):
        self.size = size
        self.options = options
        self.writer = writer
        self.section = section
        self.actions: dict[str, callable] = {}

    def flush(self) -> None:
        self.writer.flush()

    def note(self, message: str) -> None:
        self.section["notes"].append(message)

    def measure(self, name: str, action, *, count: int, samples: int = 1,
                profiled: bool = False) -> dict:
        values: list[float] = []
        cpu_values: list[float] = []
        for _ in range(samples):
            started = time.perf_counter()
            cpu_started = time.process_time()
            action()
            values.append(time.perf_counter() - started)
            cpu_values.append(time.process_time() - cpu_started)
        record = summarize(name, values, count)
        record["cpu_total_s"] = round(sum(cpu_values), 6)
        record["cpu_median_s"] = round(statistics.median(cpu_values), 6)
        record["cpu_fraction"] = round(
            sum(cpu_values) / max(sum(values), 1e-9), 4
        )
        record["profiled"] = profiled
        self.section["ops"].append(record)
        self.actions[name] = action
        self.flush()
        print(
            f"  [{self.size}] {name:<18} mediana {record['median_s']:8.3f}s "
            f"p95 {record['p95_s']:8.3f}s cpu {record['cpu_fraction']*100:5.1f}% "
            f"({record['samples']} muestras, "
            f"{record['count']} filas/archivos)",
            flush=True,
        )
        return record


def run_warmup(options, app, writer, QSettings, Qt, QTimer) -> None:
    """Ejercita Qt y los widgets una vez con un catálogo pequeño (no se mide)."""

    from catalog_fixture import build_torrents

    from qbt.catalog import Catalog, LocalRecord
    from qbt.config import DirectoryConfig
    from qbt.local_review import LocalReviewPanel

    root = Junk(options.work_root / "warmup")
    root.reset()
    fixtures = build_torrents(root.path / "torrents", 25, seed=options.seed, offset=2900, prefix="warmup")
    roots = roots_for(SERVER, DirectoryConfig)
    catalog_path = root.path / "catalogo.sqlite3"
    records = seed_catalog(catalog_path, fixtures, roots, SERVER, LocalRecord, Catalog)
    seed_history(catalog_path, records, SERVER, Catalog)
    settings = QSettings(str(root.path / "settings.ini"), QSettings.Format.IniFormat)
    panel = LocalReviewPanel(
        settings, lambda: roots, lambda: {}, catalog_path=catalog_path,
        server=lambda: SERVER,
    )
    panel.search_edit.setText("bench")
    panel.type_filter.setCurrentText("Películas")
    panel.type_filter.setCurrentText("Todos los tipos")
    panel.table.sortItems(0, Qt.SortOrder.AscendingOrder)
    snapshot = build_remote_snapshot(records, roots)
    panel.set_remote_torrents(snapshot, reliable=True)
    for row in range(panel.table.rowCount()):
        item = panel.table.item(row, 7)
        if item is not None and (item.flags() & Qt.ItemFlag.ItemIsEnabled):
            item.setCheckState(
                Qt.CheckState.Unchecked
                if item.checkState() == Qt.CheckState.Checked
                else Qt.CheckState.Checked
            )
            break
    for row in range(panel.table.rowCount()):
        item = panel.table.item(row, 2)
        if item is not None and (item.flags() & Qt.ItemFlag.ItemIsEditable):
            item.setText("Calentamiento")
            break
    panel.close_catalog()
    panel.deleteLater()
    QApplication_process(app)
    print("  calentamiento completado (excluido de resultados)", flush=True)


class Junk:
    """Directorio desechable con limpieza segura dentro de --out."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def reset(self) -> None:
        if self.path.exists():
            shutil.rmtree(self.path)
        self.path.mkdir(parents=True, exist_ok=True)


def QApplication_process(app) -> None:
    from PySide6.QtCore import QEvent

    app.processEvents()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def run_size(size: int, options, app, writer: ResultsWriter, modules) -> dict:
    from catalog_fixture import build_torrents

    from qbt.catalog import Catalog, LocalRecord
    from qbt.config import DirectoryConfig
    from qbt.local_review import LocalReviewPanel

    QSettings = modules["QSettings"]
    Qt = modules["Qt"]
    QTimer = modules["QTimer"]

    section = {
        "records": size,
        "status": "running",
        "ops": [],
        "notes": [],
        "profiles": [],
        "fixtures": {},
    }
    writer.data["sizes"].append(section)
    writer.flush()
    run = SizeRun(size, options, writer, section)
    print(f"\n=== catálogo de {size} registros ===", flush=True)

    area = Junk(options.work_root / f"size_{size}")
    area.reset()
    roots = roots_for(SERVER, DirectoryConfig)

    section["fixtures"]["work_area"] = str(area.path)
    started = time.perf_counter()
    section["fixtures"]["sqlite_commit"] = measure_commit_cost(
        area.path / "commit_probe.sqlite3", Catalog, LocalRecord
    )
    # Misma sonda en el disco de artefactos: si el host tiene fsync lento, aquí
    # se ve la diferencia frente a /dev/shm (CPU mínima, espera de E/S alta).
    section["fixtures"]["sqlite_commit_disk"] = measure_commit_cost(
        options.out / f"commit_probe_{size}.sqlite3", Catalog, LocalRecord,
        iterations=6, profile=True,
    )
    section["fixtures"]["commit_probe_s"] = round(time.perf_counter() - started, 6)

    started = time.perf_counter()
    fixtures = build_torrents(
        area.path / "torrents", size, seed=options.seed, prefix="catalogo"
    )
    section["fixtures"]["generate_s"] = round(time.perf_counter() - started, 6)
    section["fixtures"]["torrents"] = len(fixtures)
    section["fixtures"]["directory"] = str(area.path / "torrents")
    run.flush()

    catalog_path = area.path / "catalogo.sqlite3"
    started = time.perf_counter()
    records = seed_catalog(
        catalog_path, fixtures, roots, SERVER, LocalRecord, Catalog
    )
    section["fixtures"]["seed_catalog_s"] = round(time.perf_counter() - started, 6)
    started = time.perf_counter()
    section["fixtures"]["send_history"] = seed_history(
        catalog_path, records, SERVER, Catalog
    )
    section["fixtures"]["seed_history_s"] = round(time.perf_counter() - started, 6)
    run.flush()

    # --- importación (catálogo aparte, misma preparación) -----------------
    batch_size = min(options.import_batch, size)
    batch = build_torrents(
        area.path / "importados", batch_size, seed=options.seed,
        offset=size + 500, prefix="importado",
    )
    import_catalog = area.path / "importacion.sqlite3"
    seed_catalog(import_catalog, fixtures, roots, SERVER, LocalRecord, Catalog)
    import_settings = QSettings(
        str(area.path / "settings_import.ini"), QSettings.Format.IniFormat
    )
    import_panel = LocalReviewPanel(
        import_settings, lambda: roots, lambda: {}, catalog_path=import_catalog,
        server=lambda: SERVER,
    )
    try:
        run.measure(
            "import", lambda: import_panel.import_files([str(f.path) for f in batch]),
            count=batch_size,
        )
        run.actions.pop("import", None)  # el panel se cierra: perfil no repetible
        section["fixtures"]["import_batch"] = batch_size
        section["fixtures"]["import_panel_records"] = import_panel.table.rowCount()
    finally:
        import_panel.close_catalog()
        import_panel.deleteLater()
        QApplication_process(app)

    # --- apertura ---------------------------------------------------------
    settings_path = area.path / "settings.ini"
    opened: list = []

    def open_panel():
        settings = QSettings(str(settings_path), QSettings.Format.IniFormat)
        panel = LocalReviewPanel(
            settings, lambda: roots, lambda: {}, catalog_path=catalog_path,
            server=lambda: SERVER,
        )
        opened.append(panel)
        if options.show:
            panel.show()
            QApplication_process(app)
        return panel

    run.measure("open", open_panel, count=size, samples=options.open_samples)
    last = opened[-1]
    # Las aperturas anteriores no se miden al cerrarlas.
    for extra in opened[:-1]:
        extra.close_catalog()
        extra.deleteLater()
    QApplication_process(app)

    # --- búsqueda incremental --------------------------------------------
    # Cada muestra es una pulsación: el texto crece desde "" hasta el completo.
    search_text = options.search_text
    last.search_edit.blockSignals(True)
    last.search_edit.setText("")
    last.search_edit.blockSignals(False)
    last._render()
    values = []
    started_sequence = time.perf_counter()
    for index in range(1, len(search_text) + 1):
        started = time.perf_counter()
        last.search_edit.setText(search_text[:index])
        values.append(time.perf_counter() - started)
    search_total = time.perf_counter() - started_sequence
    record = summarize("search_keystroke", values, size)
    record["profiled"] = False
    section["ops"].append(record)
    run.actions["search"] = lambda: _search_profile_action(last, search_text)
    section["ops"].append({
        "name": "search_sequence_total",
        "count": len(search_text),
        "total_s": round(search_total, 6),
        "samples": 0,
        "note": "suma de las pulsaciones medidas por separado (informativa)",
    })
    run.flush()
    print(
        f"  [{size}] search_keystroke   mediana "
        f"{record['median_s']:8.3f}s max {record['max_s']:8.3f}s "
        f"({len(search_text)} pulsaciones)",
        flush=True,
    )

    run.measure("search_clear", lambda: last.search_clear_button.click(), count=size)

    # --- filtros ----------------------------------------------------------
    def reset_filters():
        last.status_filter.setCurrentText("Todos los estados")
        last.type_filter.setCurrentText("Todos los tipos")
        last.date_filter.setCurrentText("Cualquier fecha")

    reset_filters()
    run.measure(
        "filter_type", lambda: last.type_filter.setCurrentText("Películas"),
        count=size,
    )
    reset_filters()
    run.measure(
        "filter_status", lambda: last.status_filter.setCurrentText("Pendiente"),
        count=size,
    )
    reset_filters()
    run.measure(
        "filter_date", lambda: last.date_filter.setCurrentText("30 días"),
        count=size,
    )
    run.measure("filter_reset", reset_filters, count=size)

    # --- ordenación -------------------------------------------------------
    run.measure(
        "sort_filename",
        lambda: last.table.sortItems(0, Qt.SortOrder.AscendingOrder),
        count=size,
    )
    run.measure(
        "sort_confidence",
        lambda: last.table.sortItems(4, Qt.SortOrder.DescendingOrder),
        count=size,
    )
    run.measure(
        "sort_order",
        lambda: last.table.sortItems(9, Qt.SortOrder.AscendingOrder),
        count=size,
    )

    # --- marcar / desmarcar ----------------------------------------------
    def first_checkbox(state):
        for row in range(last.table.rowCount()):
            item = last.table.item(row, 7)
            if (item is not None
                    and (item.flags() & Qt.ItemFlag.ItemIsEnabled)
                    and item.checkState() == state):
                return item
        return None

    mark_values: list[float] = []
    for _ in range(options.mark_cycles):
        item = first_checkbox(Qt.CheckState.Checked)
        if item is None:
            run.note("marcar: no quedan filas marcables (todas bloqueadas o desmarcadas)")
            break
        started = time.perf_counter()
        item.setCheckState(Qt.CheckState.Unchecked)
        mark_values.append(time.perf_counter() - started)
        item = first_checkbox(Qt.CheckState.Unchecked)
        if item is None:
            run.note("volver a marcar: no hay fila desmarcada elegible")
            break
        started = time.perf_counter()
        item.setCheckState(Qt.CheckState.Checked)
        mark_values.append(time.perf_counter() - started)
    if mark_values:
        record = summarize("mark", mark_values, size)
        record["profiled"] = False
        section["ops"].append(record)
        run.actions["mark"] = lambda: _toggle_first_checkbox(first_checkbox, Qt)
        run.flush()
        print(
            f"  [{size}] mark              mediana {record['median_s']:8.3f}s "
            f"max {record['max_s']:8.3f}s ({len(mark_values)} muestras)",
            flush=True,
        )

    # --- editar título ----------------------------------------------------
    edit_values: list[float] = []
    for cycle in range(options.edit_cycles):
        item = None
        for row in range(last.table.rowCount()):
            candidate = last.table.item(row, 2)
            if candidate is not None and (candidate.flags() & Qt.ItemFlag.ItemIsEditable):
                item = candidate
                break
        if item is None:
            run.note("editar: no quedan filas editables (todas enviadas o bloqueadas)")
            break
        previous = item.text()
        started = time.perf_counter()
        item.setText(f"{previous} R{cycle}")
        edit_values.append(time.perf_counter() - started)
    if edit_values:
        record = summarize("edit", edit_values, size)
        record["profiled"] = False
        section["ops"].append(record)
        run.actions["edit"] = lambda: _edit_first_title(last, Qt)
        run.flush()
        print(
            f"  [{size}] edit              mediana {record['median_s']:8.3f}s "
            f"max {record['max_s']:8.3f}s ({len(edit_values)} muestras)",
            flush=True,
        )

    # --- refresco remoto sintético con historial -------------------------
    snapshot = build_remote_snapshot(records, roots)
    section["fixtures"]["remote_snapshot_entries"] = len(snapshot)
    run.measure(
        "remote_refresh",
        lambda: last.set_remote_torrents(snapshot, reliable=True),
        count=size,
        samples=options.remote_samples,
    )

    # --- latencia del bucle de eventos -----------------------------------
    if options.event_loop:
        last.search_edit.blockSignals(True)
        last.search_edit.setText("")
        last.search_edit.blockSignals(False)
        last._render()
        ticks: list[float] = []
        timer = QTimer()
        timer.setInterval(10)
        timer.timeout.connect(lambda: ticks.append(time.perf_counter()))
        timer.start()
        app.processEvents()
        started = time.perf_counter()
        last.search_edit.setText(search_text)
        blocked = time.perf_counter() - started
        deadline = time.perf_counter() + 0.25
        while time.perf_counter() < deadline:
            app.processEvents()
            time.sleep(0.005)
        timer.stop()
        after = [tick for tick in ticks if tick >= started]
        gaps = [b - a for a, b in zip(ticks, ticks[1:])]
        section["event_loop"] = {
            "probe": "setText(búsqueda) con QTimer de 10 ms",
            "action_s": round(blocked, 6),
            "first_tick_after_action_s": round(after[0] - started, 6) if after else None,
            "max_gap_s": round(max(gaps), 6) if gaps else None,
            "ticks": len(ticks),
        }
        run.flush()
        print(
            f"  [{size}] event-loop      acción {blocked:.3f}s, "
            f"hueco máximo {section['event_loop']['max_gap_s']}",
            flush=True,
        )

    # --- perfiles de operaciones lentas ----------------------------------
    if options.profile:
        profile_dir = options.out / "profiles"
        profile_dir.mkdir(parents=True, exist_ok=True)
        candidates = [
            op for op in section["ops"]
            if op["name"] in run.actions and op["p95_s"] >= options.profile_threshold
        ]
        candidates.sort(key=lambda op: op["p95_s"], reverse=True)
        used = 0.0
        profiled = 0
        for op in candidates:
            name = op["name"]
            if profiled >= options.profile_max_ops:
                run.note(f"perfil: límite de {options.profile_max_ops} operaciones por tamaño")
                break
            if op["p95_s"] > options.profile_max_op_s:
                op["profile_skipped"] = (
                    f"duración p95 {op['p95_s']:.3f}s supera el máximo perfilable "
                    f"{options.profile_max_op_s:.3f}s"
                )
                run.flush()
                continue
            if used + op["p95_s"] > options.profile_budget_s:
                run.note("perfil: presupuesto de tiempo agotado")
                break
            started = time.perf_counter()
            profiler = cProfile.Profile()
            profiler.enable()
            try:
                if name == "filter_reset":
                    last.date_filter.setCurrentText("30 días")
                elif name.startswith("filter"):
                    last.date_filter.setCurrentText("365 días")
                run.actions[name]()
            finally:
                profiler.disable()
            elapsed = time.perf_counter() - started
            used += elapsed
            profiled += 1
            stem = f"{size}_{name}"
            stats_path = profile_dir / f"{stem}.prof"
            profiler.dump_stats(str(stats_path))
            stats = pstats.Stats(profiler)
            stream = io.StringIO()
            stats.stream = stream
            stats.sort_stats("cumulative").print_stats(25)
            (profile_dir / f"{stem}_top.txt").write_text(
                stream.getvalue(), encoding="utf-8"
            )
            top = []
            for (filename, line, func), (cc, nc, tt, ct, _callers) in stats.stats.items():
                top.append({
                    "func": f"{func} ({Path(filename).name}:{line})",
                    "ncalls": nc,
                    "tottime_s": round(tt, 6),
                    "cumtime_s": round(ct, 6),
                })
            top.sort(key=lambda entry: entry["cumtime_s"], reverse=True)
            op["profile"] = {
                "path": str(stats_path),
                "text": str(profile_dir / f"{stem}_top.txt"),
                "profiled_duration_s": round(elapsed, 6),
                "note": "tiempo con cProfile; no usar como tiempo normal",
                "top_cumtime": top[:20],
            }
            section["profiles"].append(stem)
            run.flush()
            print(
                f"  [{size}] perfil {name}: {elapsed:.3f}s con cProfile "
                f"-> {stats_path}",
                flush=True,
            )
            # Restaurar el estado que la repetición perfilada pudo cambiar.
            if name.startswith("filter"):
                reset_filters()
            elif name == "search":
                last.search_edit.blockSignals(True)
                last.search_edit.setText("")
                last.search_edit.blockSignals(False)
                last._render()
            elif name == "open":
                opened_panel = opened.pop() if opened else None
                if opened_panel is not None:
                    opened_panel.close_catalog()
                    opened_panel.deleteLater()
                QApplication_process(app)

    # --- limpieza ---------------------------------------------------------
    def cleanup():
        last.close_catalog()
        last.deleteLater()
        QApplication_process(app)

    run.measure("cleanup", cleanup, count=size)
    section["notes"].append(
        "cleanup incluye la destrucción diferida de los widgets acumulados por "
        "los renders anteriores; no es solo cerrar SQLite."
    )
    gc.collect()

    section["status"] = "done"
    if writer.last_error:
        section["notes"].append(f"fallo de escritura parcial: {writer.last_error}")
    run.flush()
    return section


def _toggle_first_checkbox(first_checkbox, Qt) -> None:
    item = first_checkbox(Qt.CheckState.Checked)
    if item is None:
        item = first_checkbox(Qt.CheckState.Unchecked)
    if item is not None:
        item.setCheckState(
            Qt.CheckState.Unchecked if item.checkState() == Qt.CheckState.Checked
            else Qt.CheckState.Checked
        )


def _edit_first_title(panel, Qt) -> None:
    for row in range(panel.table.rowCount()):
        item = panel.table.item(row, 2)
        if item is not None and (item.flags() & Qt.ItemFlag.ItemIsEditable):
            item.setText(item.text() + " P")
            return


def _search_profile_action(panel, text: str) -> None:
    """Dos renders para que una repetición perfilada no sea un no-op."""

    panel.search_edit.setText(text[:-1])
    panel.search_edit.setText(text)


def validate_budgets(overrides: dict | None = None) -> dict:
    budgets = dict(DEFAULT_BUDGETS_MS)
    if overrides:
        for key, value in overrides.items():
            if isinstance(value, (list, tuple)) and len(value) == 2:
                budgets[key] = (float(value[0]), float(value[1]))
            elif isinstance(value, (int, float)):
                budgets[key] = (float(value), 0.0)
    return budgets


def apply_budgets(section: dict, budgets: dict) -> dict:
    checks = []
    for op in section["ops"]:
        if not op.get("samples") or "max_s" not in op:
            continue
        key = budget_key(op["name"])
        if key is None:
            continue
        base, per_row = budgets[key]
        limit_ms = base + per_row * section["records"]
        observed_ms = (op["p95_s"] if op["samples"] >= 5 else op["max_s"]) * 1000.0
        checks.append({
            "operation": op["name"],
            "budget_key": key,
            "observed_ms": round(observed_ms, 3),
            "limit_ms": round(limit_ms, 3),
            "passed": observed_ms <= limit_ms,
        })
    failed = [check for check in checks if not check["passed"]]
    section["budget_validation"] = {
        "checked": len(checks),
        "failed": len(failed),
        "checks": checks,
        "note": "p95 si hay >=5 muestras; si no, máximo",
    }
    return section["budget_validation"]


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Benchmark aislado del catálogo local (SQLite + QSettings + Qt).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--sizes", default=",".join(str(n) for n in DEFAULT_SIZES),
                        help="tamaños separados por comas")
    parser.add_argument("--include-1400", action="store_true",
                        help="añade 1400 a los tamaños (opcional y lento)")
    parser.add_argument("--src", default=None,
                        help="raíz del paquete src a medir (por defecto, repositorio)")
    parser.add_argument("--repo", default=None, help="raíz del repositorio para git")
    parser.add_argument("--snapshot-src", action="store_true",
                        help="copia --src a <out>/src_snapshot e importa esa copia")
    parser.add_argument("--out", default=None,
                        help="directorio de artefactos (por defecto, TMPDIR/... )")
    parser.add_argument("--work-root", default=None,
                        help="directorio de trabajo (catálogos/torrents); por defecto "
                             "/dev/shm si existe, para separar la E/S de fsync")
    parser.add_argument("--keep-work", action="store_true",
                        help="no borrar el directorio de trabajo al terminar")
    parser.add_argument("--label", default=None,
                        help="etiqueta del run (p. ej. baseline-17d0f2d)")
    parser.add_argument("--seed", type=int, default=20261208)
    parser.add_argument("--import-batch", type=int, default=40,
                        help="archivos importados por tamaño (acotado)")
    parser.add_argument("--open-samples", type=int, default=2)
    parser.add_argument("--remote-samples", type=int, default=2)
    parser.add_argument("--mark-cycles", type=int, default=3)
    parser.add_argument("--edit-cycles", type=int, default=3)
    parser.add_argument("--search-text", default="bench",
                        help="texto que se escribe pulsación a pulsación")
    parser.add_argument("--show", action="store_true",
                        help="muestra el panel (offscreen) antes de medir")
    parser.add_argument("--event-loop", action="store_true",
                        help="mide la latencia del bucle durante una pulsación")
    parser.add_argument("--profile", dest="profile", action="store_true", default=True,
                        help="perfila con cProfile las operaciones lentas (por defecto)")
    parser.add_argument("--no-profile", dest="profile", action="store_false")
    parser.add_argument("--profile-threshold", type=float, default=0.5,
                        help="p95 mínimo para perfilar una operación")
    parser.add_argument("--profile-max-ops", type=int, default=4,
                        help="máximo de operaciones perfiladas por tamaño")
    parser.add_argument("--profile-max-op-s", type=float, default=8.0,
                        help="no perfilar operaciones cuyo p95 supere esto (s)")
    parser.add_argument("--profile-budget-s", type=float, default=120.0,
                        help="presupuesto total de repeticiones perfiladas (s)")
    parser.add_argument("--validate-budgets", action="store_true")
    parser.add_argument("--budgets", default=None,
                        help="JSON con {operación: [base_ms, ms_por_fila]}")
    parser.add_argument("--qt-platform", default=None,
                        help="valor de QT_QPA_PLATFORM (por defecto offscreen)")
    parser.add_argument("--list", action="store_true", help="lista las operaciones")
    return parser.parse_args(argv)


def load_modules(src: Path, snapshot: bool, out: Path) -> tuple[dict, dict]:
    """Importa qbt desde la copia congelada (si se pidió) y PySide6."""

    source_meta: dict = {"mode": "snapshot" if snapshot else "live",
                         "requested": str(src)}
    import_root = src
    if snapshot:
        destination = out / "src_snapshot"
        copied = copy_source(src, destination)
        source_meta["snapshot_dir"] = str(destination)
        source_meta["files"] = copied["files"]
        source_meta["sha256"] = copied["sha256"]
        import_root = destination
    sys.path.insert(0, str(import_root.parent))
    if "qbt" in sys.modules:
        raise RuntimeError("qbt ya estaba importado; ejecute el benchmark en un proceso nuevo")
    # Una instalación editable puede registrar un MetaPathFinder que apunte al
    # árbol de trabajo e ignore sys.path. Se carga el paquete por ruta explícita
    # para que la medición use SIEMPRE la copia congelada.
    import importlib.util

    package_init = import_root / "qbt" / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        "qbt",
        package_init,
        submodule_search_locations=[str(import_root / "qbt")],
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"no se pudo preparar la importación de {package_init}")
    qbt = importlib.util.module_from_spec(spec)
    sys.modules["qbt"] = qbt
    spec.loader.exec_module(qbt)
    package_file = qbt.__file__
    if not package_file:
        raise RuntimeError("qbt no expone __file__; no se puede verificar el origen")
    package_dir = Path(package_file).resolve().parent
    if package_dir != (import_root / "qbt").resolve():
        raise RuntimeError(
            f"se importó qbt desde {package_dir}, no desde {import_root / 'qbt'}"
        )
    source_meta["imported_package"] = str(package_dir)
    source_meta["imported_sha256"] = {
        path.relative_to(package_dir).as_posix(): sha256_file(path)
        for path in sorted(package_dir.rglob("*.py"))
    }

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    import PySide6
    from PySide6 import QtCore
    from PySide6.QtCore import QSettings, Qt, QTimer
    from PySide6.QtWidgets import QApplication

    # Aísla QSettings incluso si algo usa la ubicación por defecto.
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    settings_dir = out / "qsettings"
    settings_dir.mkdir(exist_ok=True)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(settings_dir))

    source_meta["pyside6"] = PySide6.__version__
    source_meta["qt"] = QtCore.qVersion()
    modules = {
        "QSettings": QSettings, "Qt": Qt, "QTimer": QTimer,
        "QApplication": QApplication, "QtCore": QtCore,
    }
    return modules, source_meta


def main(argv: list[str] | None = None) -> int:
    options = parse_args(argv)
    if options.list:
        print("open, import, search, search_clear, filter_*, sort_*, mark, edit, "
              "remote_refresh, cleanup, event_loop")
        return 0

    sizes = []
    for token in options.sizes.split(","):
        token = token.strip()
        if token:
            sizes.append(int(token))
    if options.include_1400 and 1400 not in sizes:
        sizes.append(1400)
    if not sizes or any(size <= 0 for size in sizes):
        print("tamaños inválidos", file=sys.stderr)
        return 2

    if options.qt_platform:
        os.environ["QT_QPA_PLATFORM"] = options.qt_platform
    else:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    script_path = Path(__file__).resolve()
    repo = Path(options.repo).resolve() if options.repo else script_path.parent.parent
    src = Path(options.src).resolve() if options.src else repo / "src"
    if not (src / "qbt" / "local_review.py").exists():
        print(f"no se encontró el paquete qbt en {src}", file=sys.stderr)
        return 2

    stamp = now_stamp()
    label = options.label or ("snapshot" if options.snapshot_src else "live")
    out = (Path(options.out).resolve() if options.out
           else Path(tempfile.gettempdir()) / "qbt-elrocho-benchmarks" /
           f"{stamp}-{label}")
    if out == src or src in out.parents:
        print("--out no puede estar dentro de --src", file=sys.stderr)
        return 2
    out.mkdir(parents=True, exist_ok=True)
    options.out = out
    if options.work_root:
        work_root = Path(options.work_root).resolve()
    elif os.name == "posix" and Path("/dev/shm").is_dir() and os.access("/dev/shm", os.W_OK):
        work_root = Path("/dev/shm") / "qbt-elrocho-bench" / f"{stamp}-{label}"
    else:
        work_root = out / "work"
    work_root.mkdir(parents=True, exist_ok=True)
    options.work_root = work_root
    results_path = out / "resultados.json"
    if results_path.exists():
        results_path = out / f"resultados-{stamp}.json"

    install_network_guard()

    started_utc = datetime.now(timezone.utc).isoformat()
    writer_data = {
        "schema": SCHEMA,
        "label": label,
        "run_id": f"{stamp}-{label}",
        "started_utc": started_utc,
        "finished_utc": None,
        "script": str(script_path),
        "arguments": vars(options),
        "environment": environment_info(),
        "work_root": str(work_root),
        "work_root_removed": False,
        "repo": git_info(repo),
        "source": {},
        "network_guard": "socket.connect/create_connection/getaddrinfo bloqueados",
        "notes": [
            "Tiempos con perf_counter; las repeticiones con cProfile se etiquetan "
            "profiled_duration_s y no son tiempos normales.",
            "El catálogo se siembra por SQL directo: fixture, no importación real.",
            "La búsqueda usa el token 'bench', presente en todos los destinos.",
            "Offscreen no valida render/pintado real ni Windows.",
            "Los catálogos se crean bajo work_root (/dev/shm si existe) y se mide "
            "aparte el coste de COMMIT para separar la E/S del fsync.",
        ],
        "sizes": [],
    }
    writer = ResultsWriter(results_path, writer_data)
    print(f"salida: {out}")
    writer.flush()

    modules, source_meta = load_modules(src, options.snapshot_src, out)
    writer.data["source"] = source_meta
    writer.flush()
    print(
        f"qbt importado desde {source_meta['imported_package']} "
        f"({source_meta['mode']}), Qt {source_meta['qt']}",
        flush=True,
    )

    QApplication = modules["QApplication"]
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")

    budgets = validate_budgets()
    if options.budgets:
        try:
            budgets = validate_budgets(json.loads(Path(options.budgets).read_text("utf-8")))
        except (OSError, ValueError) as exc:
            print(f"presupuestos ilegibles: {exc}", file=sys.stderr)
            return 2

    random.seed(options.seed)
    try:
        run_warmup(options, app, writer, modules["QSettings"], modules["Qt"], modules["QTimer"])
        failures = 0
        for size in sizes:
            section = run_size(size, options, app, writer, modules)
            if options.validate_budgets:
                validation = apply_budgets(section, budgets)
                writer.flush()
                failures += validation["failed"]
                if validation["failed"]:
                    print(
                        f"  [{size}] presupuestos fallidos: "
                        f"{validation['failed']} de {validation['checked']}",
                        flush=True,
                    )
        writer.data["finished_utc"] = datetime.now(timezone.utc).isoformat()
        writer.data["budget_validation_enabled"] = bool(options.validate_budgets)
        writer.flush()
    except Exception as exc:  # conserva lo medido y explica el corte
        writer.data["error"] = f"{type(exc).__name__}: {exc}"
        writer.data["finished_utc"] = datetime.now(timezone.utc).isoformat()
        writer.flush()
        raise

    print(f"\nRESULTADO: {results_path}")
    for section in writer.data["sizes"]:
        slowest = max(
            (op for op in section["ops"] if op.get("samples")),
            key=lambda op: op["p95_s"],
            default=None,
        )
        if slowest is not None:
            print(
                f"  {section['records']:>5} filas: más lenta "
                f"{slowest['name']} p95 {slowest['p95_s']:.3f}s"
            )
    if not options.keep_work:
        try:
            shutil.rmtree(work_root)
            writer.data["work_root_removed"] = True
            writer.flush()
        except OSError as exc:
            print(f"aviso: no se pudo borrar {work_root}: {exc}", file=sys.stderr)
    if options.validate_budgets and writer.data.get("budget_validation_enabled"):
        return 3 if failures else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
