"""Contrato de la recuperación explícita de torrents detenidos."""

import json
import tempfile
import threading
import unittest
from dataclasses import dataclass
from email.parser import BytesParser
from email.policy import default as default_policy
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from qbt.qbittorrent import QBittorrentClient, QBittorrentError
from qbt.recovery import check_absent, recover
from qbt.torrent import identify_torrent

BASE_URL = "http://127.0.0.1:8080"
DESTINATION = "/library/peliculas"


def bencode(value):
    """Codificador mínimo e independiente, solo para construir fixtures."""
    if isinstance(value, bytes):
        return str(len(value)).encode() + b":" + value
    if isinstance(value, int) and not isinstance(value, bool):
        return b"i" + str(value).encode() + b"e"
    if isinstance(value, str):
        return bencode(value.encode())
    if isinstance(value, list):
        return b"l" + b"".join(bencode(item) for item in value) + b"e"
    if isinstance(value, dict):
        return b"d" + b"".join(
            bencode(key) + bencode(value[key]) for key in sorted(value)
        ) + b"e"
    raise TypeError(type(value))


def torrent_bytes(name="Pelicula.2020.1080p.mkv", piece=b"\x11"):
    info = {
        "name": name,
        "piece length": 16384,
        "pieces": piece * 20,
        "length": 1234,
    }
    return b"d4:info" + bencode(info) + b"e"


def hybrid_torrent_bytes(name="Pelicula.2020.1080p.mkv", piece=b"\x11"):
    """Torrent híbrido válido: declara identidad v1 y v2 a la vez."""
    info = {
        "meta version": 2,
        "name": name,
        "piece length": 16384,
        "pieces": piece * 20,
        "length": 1234,
        "file tree": {name: {"": {"length": 1234}}},
    }
    return b"d4:info" + bencode(info) + b"e"


@dataclass
class Record:
    """Registro mínimo con los campos que consume la recuperación."""

    source: str
    info_hash_v1: str | None
    info_hash_v2: str | None
    destination: str = DESTINATION
    server: str = BASE_URL


def entry(v1=None, v2=None, state="stoppedDL", name="Pelicula.2020.1080p.mkv",
          progress=0.0, save_path=DESTINATION):
    """Entrada de ``torrents/info`` con identidad explícita."""
    item = {
        "name": name,
        "state": state,
        "progress": progress,
        "save_path": save_path,
    }
    if v1 is not None:
        item["info_hash_v1"] = v1
    if v2 is not None:
        item["info_hash_v2"] = v2
    item["hash"] = v2 or v1
    return item


def generic_entry(generic, state="stoppedDL"):
    """Entrada de API antigua que solo declara el hash genérico."""
    return {
        "name": "Otra pelicula",
        "state": state,
        "progress": 0.0,
        "save_path": DESTINATION,
        "hash": generic,
    }


class FakeClient:
    """Cliente guionizado: cada consulta entrega la siguiente fotografía."""

    base_url = BASE_URL

    def __init__(self, snapshots, add_error=None):
        self._snapshots = list(snapshots)
        self._add_error = add_error
        self.info_calls = 0
        self.adds = []
        self.info_params = []

    def torrents_info(self, include_files=False):
        self.info_calls += 1
        self.info_params.append(include_files)
        if not self._snapshots:
            raise AssertionError("consulta inesperada a torrents_info")
        item = self._snapshots.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def add_torrent_stopped(self, content, filename, save_path):
        self.adds.append((content, filename, save_path))
        if self._add_error is not None:
            raise self._add_error


class RecoveryTestCase(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)
        self.content = torrent_bytes()
        self.source = self.dir / "Pelicula.2020.1080p.torrent"
        self.source.write_bytes(self.content)
        identity = identify_torrent(self.content)
        self.record = Record(
            source=str(self.source),
            info_hash_v1=identity.info_hash_v1,
            info_hash_v2=identity.info_hash_v2,
        )
        self.hybrid_content = hybrid_torrent_bytes()
        self.hybrid_source = self.dir / "Pelicula.hybrid.torrent"
        self.hybrid_source.write_bytes(self.hybrid_content)
        hybrid_identity = identify_torrent(self.hybrid_content)
        self.hybrid_record = Record(
            source=str(self.hybrid_source),
            info_hash_v1=hybrid_identity.info_hash_v1,
            info_hash_v2=hybrid_identity.info_hash_v2,
        )

    def client(self, snapshots, add_error=None):
        return FakeClient(snapshots, add_error=add_error)


class CheckAbsentTests(RecoveryTestCase):
    def test_accepts_complete_snapshot_without_the_identity(self):
        other = identify_torrent(torrent_bytes(name="Otra.mkv", piece=b"\x22"))
        client = self.client([[entry(other.info_hash_v1, other.info_hash_v2)]])
        check_absent(client, self.record)
        self.assertEqual(client.info_calls, 1)
        self.assertEqual(client.info_params, [False])

    def test_rejects_identity_present(self):
        client = self.client([[entry(
            self.record.info_hash_v1, self.record.info_hash_v2
        )]])
        with self.assertRaises(QBittorrentError) as caught:
            check_absent(client, self.record)
        self.assertIn("presente", str(caught.exception).lower())
        self.assertEqual(client.info_calls, 1)

    def test_rejects_conflicting_hashes_for_a_related_entry(self):
        # Comparte la v1 con el registro pero declara otra v2: la fotografía
        # es contradictoria y no puede demostrar ausencia.
        client = self.client([[entry(
            self.hybrid_record.info_hash_v1, "f" * 64
        )]])
        with self.assertRaises(QBittorrentError) as caught:
            check_absent(client, self.hybrid_record)
        self.assertIn("conflicto", str(caught.exception).lower())

    def test_rejects_incomplete_snapshot_entry(self):
        client = self.client([[{"name": "Sin hash", "state": "stoppedDL"}]])
        with self.assertRaises(QBittorrentError) as caught:
            check_absent(client, self.record)
        self.assertIn("incompleta", str(caught.exception).lower())

    def test_rejects_snapshot_over_10000_entries(self):
        v1 = self.record.info_hash_v1
        snapshot = [generic_entry(v1)] + [
            entry("a" * 40) for _ in range(10000)
        ]
        client = self.client([snapshot])
        with self.assertRaises(QBittorrentError) as caught:
            check_absent(client, self.record)
        self.assertIn("10000", str(caught.exception))
        self.assertEqual(client.info_calls, 1)

    def test_rejects_truncated_record_hash(self):
        record = Record(
            source=str(self.source),
            info_hash_v1=self.record.info_hash_v1[:39],
            info_hash_v2=self.record.info_hash_v2,
        )
        client = self.client([[]])
        with self.assertRaises(QBittorrentError) as caught:
            check_absent(client, record)
        self.assertIn("truncad", str(caught.exception).lower())
        self.assertEqual(client.info_calls, 0)

    def test_rejects_record_without_complete_identity(self):
        record = Record(
            source=str(self.source), info_hash_v1=None, info_hash_v2=None
        )
        client = self.client([[]])
        with self.assertRaises(QBittorrentError) as caught:
            check_absent(client, record)
        self.assertIn("identidad", str(caught.exception).lower())
        self.assertEqual(client.info_calls, 0)

    def test_rejects_ambiguous_truncated_generic_hash(self):
        # El hash genérico de 40 puede ser una v2 truncada; si es prefijo de
        # la v2 buscada, la ausencia no está demostrada.
        record = Record(
            source=str(self.source),
            info_hash_v1=None,
            info_hash_v2="ab" * 32,
        )
        client = self.client([[generic_entry(("ab" * 32)[:40])]])
        with self.assertRaises(QBittorrentError) as caught:
            check_absent(client, record)
        self.assertIn("ambigua", str(caught.exception).lower())

    def test_rejects_truncated_hash_field_in_snapshot(self):
        item = generic_entry("c" * 40)
        item["info_hash_v2"] = "d" * 63
        client = self.client([[item]])
        with self.assertRaises(QBittorrentError) as caught:
            check_absent(client, self.record)
        self.assertIn("truncad", str(caught.exception).lower())

    def test_propagates_query_failure_instead_of_assuming_absence(self):
        client = self.client([QBittorrentError("sin conexión")])
        with self.assertRaises(QBittorrentError) as caught:
            check_absent(client, self.record)
        self.assertIn("sin conexión", str(caught.exception))
        self.assertEqual(client.info_calls, 1)

    def test_accepts_legacy_generic_v1_entry_unrelated(self):
        client = self.client([[generic_entry("c" * 40)]])
        check_absent(client, self.record)


class RecoverTests(RecoveryTestCase):
    def snapshots(self, *states):
        """Fotografía de ausencia seguida de las fotos de verificación."""
        first = []
        rest = []
        for state in states:
            if state == "absent":
                rest.append([])
            elif isinstance(state, list):
                rest.append(state)
            else:
                rest.append([entry(
                    self.record.info_hash_v1, self.record.info_hash_v2,
                    state=state,
                )])
        return [first] + rest

    def test_posts_once_stopped_and_verifies(self):
        client = self.client(self.snapshots("stoppedDL"))
        result = recover(client, self.record)

        self.assertIsInstance(result, dict)
        self.assertEqual(result.get("save_path"), DESTINATION)
        self.assertEqual(result.get("state"), "stoppedDL")
        self.assertEqual(client.info_calls, 2)
        self.assertEqual(len(client.adds), 1)
        content, filename, save_path = client.adds[0]
        self.assertEqual(content, self.content)
        self.assertEqual(filename, self.source.name)
        self.assertEqual(save_path, DESTINATION)

    def test_accepts_checking_state_without_promising_integrity(self):
        # El progreso puede ser 0: la recuperación solo demuestra que el alta
        # existe detenida o comprobando, nunca que los datos estén íntegros.
        client = self.client([
            [],
            [entry(
                self.record.info_hash_v1, self.record.info_hash_v2,
                state="checkingDL", progress=0.0,
            )],
        ])
        recover(client, self.record)
        self.assertEqual(len(client.adds), 1)

    def test_accepts_legacy_paused_state(self):
        client = self.client(self.snapshots("pausedDL"))
        recover(client, self.record)
        self.assertEqual(len(client.adds), 1)

    def test_does_not_post_when_identity_is_present(self):
        client = self.client([[
            entry(self.record.info_hash_v1, self.record.info_hash_v2)
        ]])
        with self.assertRaises(QBittorrentError):
            recover(client, self.record)
        self.assertEqual(client.adds, [])
        self.assertEqual(client.info_calls, 1)

    def test_rejects_torrent_file_with_changed_identity(self):
        self.source.write_bytes(torrent_bytes(name="Otra.mkv"))
        client = self.client([[]])
        with self.assertRaises(QBittorrentError) as caught:
            recover(client, self.record)
        self.assertIn("identidad", str(caught.exception).lower())
        self.assertEqual(client.adds, [])
        self.assertEqual(client.info_calls, 0)

    def test_rejects_truncated_record_identity_before_reading(self):
        record = Record(
            source=str(self.source),
            info_hash_v1=self.record.info_hash_v1[:39],
            info_hash_v2=self.record.info_hash_v2,
        )
        client = self.client([[]])
        with self.assertRaises(QBittorrentError):
            recover(client, record)
        self.assertEqual(client.adds, [])
        self.assertEqual(client.info_calls, 0)

    def test_rejects_missing_source(self):
        record = Record(
            source=str(self.dir / "no-existe.torrent"),
            info_hash_v1=self.record.info_hash_v1,
            info_hash_v2=self.record.info_hash_v2,
        )
        client = self.client([[]])
        with self.assertRaises(QBittorrentError) as caught:
            recover(client, record)
        self.assertIn("leer", str(caught.exception).lower())
        self.assertEqual(client.adds, [])

    def test_rejects_server_mismatch(self):
        record = Record(
            source=str(self.source),
            info_hash_v1=self.record.info_hash_v1,
            info_hash_v2=self.record.info_hash_v2,
            server="http://otro-servidor:8080",
        )
        client = self.client([[]])
        with self.assertRaises(QBittorrentError) as caught:
            recover(client, record)
        self.assertIn("servidor", str(caught.exception).lower())
        self.assertEqual(client.adds, [])
        self.assertEqual(client.info_calls, 0)

    def test_rejects_unsafe_destinations(self):
        unsafe = (
            "",
            "relative/library",
            "/library/../escape",
            "/library/\x00escape",
            "/library/\n",
            "/",
            "C:\\",
            "C:relative",
        )
        for destination in unsafe:
            with self.subTest(destination=destination):
                record = Record(
                    source=str(self.source),
                    info_hash_v1=self.record.info_hash_v1,
                    info_hash_v2=self.record.info_hash_v2,
                    destination=destination,
                )
                client = self.client([[]])
                with self.assertRaises(QBittorrentError) as caught:
                    recover(client, record)
                self.assertIn("destino", str(caught.exception).lower())
                self.assertEqual(client.adds, [])
                self.assertEqual(client.info_calls, 0)

    def test_accepts_absolute_windows_destination(self):
        record = Record(
            source=str(self.source),
            info_hash_v1=self.record.info_hash_v1,
            info_hash_v2=self.record.info_hash_v2,
            destination="D:\\library\\peliculas",
        )
        client = self.client(self.snapshots("stoppedDL"))
        recover(client, record)
        self.assertEqual(client.adds[0][2], "D:\\library\\peliculas")

    def test_does_not_retry_after_post_failure(self):
        client = self.client(
            [[]], add_error=QBittorrentError("fallo de transporte")
        )
        with self.assertRaises(QBittorrentError) as caught:
            recover(client, self.record)
        self.assertIn("fallo de transporte", str(caught.exception))
        self.assertEqual(len(client.adds), 1)
        # No se consulta de nuevo ni se repite el POST.
        self.assertEqual(client.info_calls, 1)

    def test_fails_when_torrent_does_not_appear_after_add(self):
        client = self.client([[], []])
        with self.assertRaises(QBittorrentError) as caught:
            recover(client, self.record)
        self.assertIn("no aparece", str(caught.exception).lower())
        self.assertEqual(len(client.adds), 1)
        self.assertEqual(client.info_calls, 2)

    def test_fails_when_verification_is_ambiguous(self):
        client = self.client([[], [generic_entry(
            self.hybrid_record.info_hash_v2[:40]
        )]])
        with self.assertRaises(QBittorrentError) as caught:
            recover(client, self.hybrid_record)
        self.assertIn("ambigua", str(caught.exception).lower())

    def test_fails_when_verification_contains_duplicates(self):
        match = entry(self.record.info_hash_v1, self.record.info_hash_v2)
        client = self.client([[], [match, dict(match)]])
        with self.assertRaises(QBittorrentError) as caught:
            recover(client, self.record)
        self.assertIn("más de una", str(caught.exception).lower())

    def test_fails_when_verification_is_incomplete(self):
        client = self.client([[], [{"name": "Sin hash", "state": "stoppedDL"}]])
        with self.assertRaises(QBittorrentError) as caught:
            recover(client, self.record)
        self.assertIn("incompleta", str(caught.exception).lower())

    def test_fails_when_verification_has_conflicting_identity(self):
        client = self.client([[], [entry(
            self.hybrid_record.info_hash_v1, "f" * 64
        )]])
        with self.assertRaises(QBittorrentError) as caught:
            recover(client, self.hybrid_record)
        self.assertIn("conflicto", str(caught.exception).lower())

    def test_fails_when_torrent_is_not_stopped_or_checking(self):
        for state in ("downloading", "uploading", "queuedDL", "unknown", ""):
            with self.subTest(state=state):
                client = self.client([[]])
                client._snapshots.append([entry(
                    self.record.info_hash_v1, self.record.info_hash_v2,
                    state=state,
                )])
                with self.assertRaises(QBittorrentError) as caught:
                    recover(client, self.record)
                self.assertIn("detenid", str(caught.exception).lower())

    def test_uses_fresh_snapshot_after_add_without_reusing_query(self):
        client = self.client([
            [],
            [entry(self.record.info_hash_v1, self.record.info_hash_v2)],
        ])
        recover(client, self.record)
        self.assertEqual(client.info_calls, 2)


def _multipart_parts(request):
    header = (
        b"Content-Type: " + request["content_type"].encode("ascii") + b"\r\n"
        b"MIME-Version: 1.0\r\n\r\n"
    )
    message = BytesParser(policy=default_policy).parsebytes(header + request["body"])
    return [
        (
            part.get_param("name", header="content-disposition"),
            part.get_filename(),
            part.get_content_type(),
            part.get_payload(decode=True),
        )
        for part in message.iter_parts()
    ]


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        record = {
            "method": self.command,
            "path": self.path,
            "body": body,
            "content_type": self.headers.get("Content-Type"),
        }
        self.server.requests.append(record)
        route = self.server.routes.get((self.command, self.path))
        if route is None:
            self._send(404, b"")
            return
        status, payload = route
        self._send(status, payload)

    def _send(self, status, payload):
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def log_message(self, *_args):
        pass


class AddTorrentStoppedTests(unittest.TestCase):
    """Contrato del POST detenido del cliente, sin red real."""

    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.server.routes = {}
        self.server.requests = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def route(self, method, path, status=200, body=b""):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.server.routes[(method, path)] = (status, body)

    def paths(self):
        return [request["path"] for request in self.server.requests]

    def add(self, webapi="2.11.4"):
        self.route("GET", "/api/v2/app/webapiVersion", 200, webapi)
        self.route("POST", "/api/v2/torrents/add", 200, b"Ok.")
        QBittorrentClient(self.base_url).add_torrent_stopped(
            b"d4:infode", "demo.torrent", DESTINATION
        )

    def test_posts_stopped_without_skipping_verification(self):
        self.add()
        self.assertEqual(
            self.paths(),
            ["/api/v2/app/webapiVersion", "/api/v2/torrents/add"],
        )
        request = self.server.requests[-1]
        parts = _multipart_parts(request)
        self.assertEqual(
            [name for name, _filename, _type, _value in parts],
            ["savepath", "autoTMM", "stopped", "forced", "skip_checking", "torrents"],
        )
        self.assertEqual(
            [value for _name, _filename, _type, value in parts],
            [DESTINATION.encode(), b"false", b"true", b"false", b"false",
             b"d4:infode"],
        )
        self.assertEqual(parts[-1][2], "application/x-bittorrent")

    def test_requires_webapi_that_understands_stopped(self):
        for webapi in ("2.11.0", "2.11.2", "2.11.3", "3.0.0"):
            with self.subTest(webapi=webapi):
                self.server.routes.clear()
                self.server.requests.clear()
                self.route("GET", "/api/v2/app/webapiVersion", 200, webapi)
                with self.assertRaises(QBittorrentError) as caught:
                    QBittorrentClient(self.base_url).add_torrent_stopped(
                        b"x", "a.torrent", DESTINATION
                    )
                self.assertIn("detenid", str(caught.exception).lower())
                self.assertEqual(
                    self.paths(), ["/api/v2/app/webapiVersion"]
                )

    def test_rechecks_version_on_every_call(self):
        self.route("GET", "/api/v2/app/webapiVersion", 200, "2.11.4")
        self.route("POST", "/api/v2/torrents/add", 200, b"Ok.")
        client = QBittorrentClient(self.base_url)
        client.add_torrent_stopped(b"x", "a.torrent", DESTINATION)
        client.add_torrent_stopped(b"y", "b.torrent", DESTINATION)
        self.assertEqual(
            self.paths().count("/api/v2/app/webapiVersion"), 2
        )
        self.assertEqual(self.paths().count("/api/v2/torrents/add"), 2)

    def test_version_check_failure_sends_nothing(self):
        self.route("GET", "/api/v2/app/webapiVersion", 200, "2.11.2")
        with self.assertRaises(QBittorrentError):
            QBittorrentClient(self.base_url).add_torrent_stopped(
                b"x", "a.torrent", DESTINATION
            )
        self.assertEqual(self.paths(), ["/api/v2/app/webapiVersion"])

    def test_rejected_add_is_an_error_and_not_retried(self):
        self.route("GET", "/api/v2/app/webapiVersion", 200, "2.11.4")
        self.route("POST", "/api/v2/torrents/add", 200, b"Fails.")
        with self.assertRaises(QBittorrentError) as caught:
            QBittorrentClient(self.base_url).add_torrent_stopped(
                b"x", "a.torrent", DESTINATION
            )
        self.assertIn("Fails.", str(caught.exception))
        self.assertEqual(self.paths().count("/api/v2/torrents/add"), 1)

    def test_modern_json_failure_is_an_error(self):
        self.route("GET", "/api/v2/app/webapiVersion", 200, "2.11.4")
        self.route(
            "POST", "/api/v2/torrents/add", 200,
            json.dumps({
                "added_torrent_ids": [],
                "success_count": 0,
                "pending_count": 0,
                "failure_count": 1,
            }),
        )
        with self.assertRaises(QBittorrentError):
            QBittorrentClient(self.base_url).add_torrent_stopped(
                b"x", "a.torrent", DESTINATION
            )
        self.assertEqual(self.paths().count("/api/v2/torrents/add"), 1)

    def test_does_not_retry_transport_error(self):
        self.route("GET", "/api/v2/app/webapiVersion", 200, "2.11.4")
        # Sin ruta POST: el servidor responde 404 una sola vez.
        with self.assertRaises(QBittorrentError):
            QBittorrentClient(self.base_url).add_torrent_stopped(
                b"x", "a.torrent", DESTINATION
            )
        self.assertEqual(self.paths().count("/api/v2/torrents/add"), 1)


if __name__ == "__main__":
    unittest.main()
