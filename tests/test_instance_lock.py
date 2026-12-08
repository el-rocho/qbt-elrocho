"""Exclusión real entre procesos para un mismo perfil.

El bloqueo se prueba con procesos hijos reales: un propietario adquiere y
comunica «ready», un segundo intento debe fallar sin esperar y, tras cerrar el
propietario (normal o abruptamente), el siguiente debe poder adquirir. El
archivo de bloqueo nunca se borra: borrarlo permitiría dos inodos y dos
propietarios.
"""

import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from qbt.instance_lock import (
    InstanceAlreadyActive,
    InstanceLock,
    InstanceLockError,
    instance_lock_path,
)

CHILD = textwrap.dedent(
    """
    import os
    import sys
    import time

    from qbt.instance_lock import InstanceAlreadyActive, InstanceLock, InstanceLockError

    path = sys.argv[1]
    mode = sys.argv[2]
    lock = InstanceLock(path)
    try:
        lock.acquire()
    except InstanceAlreadyActive:
        print("ACTIVE", flush=True)
        raise SystemExit(3)
    except InstanceLockError as exc:
        print(f"ERROR {exc}", flush=True)
        raise SystemExit(4)
    print("READY", flush=True)
    if mode == "crash":
        os._exit(9)
    if mode == "hold":
        time.sleep(30)
    lock.release()
    """
)


class InstanceLockProcessTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.path = self.root / "qbt-elrocho.instance.lock"

    def child(self, mode):
        env = dict(os.environ)
        source = str(Path(__file__).resolve().parents[1] / "src")
        env["PYTHONPATH"] = source + os.pathsep + env.get("PYTHONPATH", "")
        process = subprocess.Popen(
            [sys.executable, "-c", CHILD, str(self.path), mode],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        def cleanup():
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)
        self.addCleanup(cleanup)
        return process

    def read_line(self, process):
        line = process.stdout.readline().strip()
        self.assertTrue(line, "el hijo no comunicó estado")
        return line

    def test_second_process_fails_fast_and_acquires_after_normal_release(self):
        owner = self.child("hold")
        self.addCleanup(lambda: owner.poll() is None and owner.kill())
        self.assertEqual(self.read_line(owner), "READY")

        started = time.monotonic()
        second = self.child("once")
        self.assertEqual(self.read_line(second), "ACTIVE")
        second.wait(timeout=10)
        self.assertEqual(second.returncode, 3)
        self.assertLess(time.monotonic() - started, 10)

        owner.kill()
        owner.wait(timeout=10)
        time.sleep(0.2)

        third = self.child("once")
        self.assertEqual(self.read_line(third), "READY")
        third.wait(timeout=10)
        self.assertEqual(third.returncode, 0)

    def test_owner_crash_releases_the_lock(self):
        owner = self.child("crash")
        self.assertEqual(self.read_line(owner), "READY")
        owner.wait(timeout=10)
        self.assertEqual(owner.returncode, 9)

        second = self.child("once")
        self.assertEqual(self.read_line(second), "READY")
        second.wait(timeout=10)
        self.assertEqual(second.returncode, 0)

    def test_second_process_does_not_wait(self):
        owner = self.child("hold")
        self.addCleanup(lambda: owner.poll() is None and owner.kill())
        self.assertEqual(self.read_line(owner), "READY")

        started = time.monotonic()
        second = self.child("once")
        self.assertEqual(self.read_line(second), "ACTIVE")
        self.assertLess(time.monotonic() - started, 5)
        owner.kill()
        owner.wait(timeout=10)

    def test_release_is_idempotent_and_file_is_kept(self):
        lock = InstanceLock(self.path)
        lock.acquire()
        lock.release()
        lock.release()
        self.assertTrue(self.path.exists(), "el archivo de bloqueo no se borra")

    def test_context_manager_releases_on_error(self):
        with self.assertRaises(RuntimeError):
            with InstanceLock(self.path):
                raise RuntimeError("fallo simulado")
        with InstanceLock(self.path):
            pass

    def test_access_error_is_not_reported_as_an_active_instance(self):
        lock = InstanceLock(self.path)
        with mock.patch("qbt.instance_lock.os.open", side_effect=PermissionError("denegado")):
            with self.assertRaises(InstanceLockError) as caught:
                lock.acquire()
        self.assertNotIsInstance(caught.exception, InstanceAlreadyActive)


class InstanceLockPathTests(unittest.TestCase):
    def test_lock_lives_beside_the_ini_file(self):
        self.assertEqual(
            instance_lock_path("/perfil/qbt-elrocho.ini"),
            Path("/perfil/qbt-elrocho.instance.lock"),
        )


if __name__ == "__main__":
    unittest.main()
