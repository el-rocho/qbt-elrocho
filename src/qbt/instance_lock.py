"""Exclusión real entre procesos de esta versión para un mismo perfil.

``InstanceLock`` mantiene abierto un descriptor y un bloqueo no bloqueante:
``flock(LOCK_EX | LOCK_NB)`` en POSIX y ``msvcrt.locking`` de un byte en
Windows. El archivo del bloqueo **nunca se borra**: eliminarlo permitiría
crear otro inodo y que dos procesos se considerasen propietarios a la vez.
El sistema operativo libera el bloqueo al cerrar el descriptor o al terminar
el proceso, incluso de forma abrupta.

Alcance deliberado: solo coordina procesos de esta versión, con el mismo
perfil y un sistema de archivos con bloqueos funcionales. No impide que una
versión antigua, otra herramienta o una conexión SQLite externa abran los
archivos: para restaurar hay que cerrarlas explícitamente. No se usa el PID ni
la existencia del archivo para decidir la exclusión.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

try:  # pragma: no cover - depende de la plataforma
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

try:  # pragma: no cover - depende de la plataforma
    import msvcrt
except ImportError:  # pragma: no cover
    msvcrt = None


LOCK_SUFFIX = ".instance.lock"


class InstanceLockError(RuntimeError):
    """No se pudo abrir o bloquear el archivo por un motivo distinto de uso."""


class InstanceAlreadyActive(InstanceLockError):
    """Otro proceso de esta versión mantiene el bloqueo del perfil."""


def instance_lock_path(settings_path) -> Path:
    """Ruta del bloqueo junto al INI del perfil (mismo directorio)."""
    path = Path(str(settings_path)).expanduser()
    return path.with_name(path.stem + LOCK_SUFFIX)


class InstanceLock:
    """Bloqueo exclusivo de un perfil, retenido hasta ``release()``."""

    def __init__(self, path) -> None:
        self.path = Path(str(path)).expanduser()
        self._fd: int | None = None

    @property
    def acquired(self) -> bool:
        return self._fd is not None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        parent = self.path.parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise InstanceLockError(
                f"No se pudo preparar la carpeta del bloqueo ({parent}): {exc}"
            ) from None
        if self.path.is_symlink():
            raise InstanceLockError(
                f"Se rechaza un enlace simbólico como archivo de bloqueo: {self.path}"
            )
        flags = (
            os.O_RDWR
            | os.O_CREAT
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        try:
            descriptor = os.open(self.path, flags, 0o600)
        except OSError as exc:
            raise InstanceLockError(
                f"No se pudo abrir el archivo de bloqueo ({self.path}): {exc}"
            ) from None
        try:
            # O_NOFOLLOW no existe en todas las plataformas: tras abrir, se
            # comprueba que la ruta sigue siendo el mismo archivo regular y no
            # un enlace creado entre la comprobación y la apertura.
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise InstanceLockError(
                    f"El archivo de bloqueo no es un archivo regular: {self.path}"
                )
            if self.path.is_symlink():
                raise InstanceLockError(
                    f"Se rechaza un enlace simbólico como archivo de bloqueo: {self.path}"
                )
            self._secure_permissions(descriptor)
            self._lock(descriptor)
        except BaseException:
            os.close(descriptor)
            raise
        self._fd = descriptor

    @staticmethod
    def _secure_permissions(descriptor: int) -> None:
        try:
            os.fchmod(descriptor, 0o600)
        except (AttributeError, OSError):
            # Windows no aplica permisos POSIX; el archivo sigue en el perfil.
            pass

    def _lock(self, descriptor: int) -> None:
        if fcntl is not None:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    raise InstanceAlreadyActive(
                        "Ya hay otra ventana de qbt-elrocho abierta con este perfil."
                    ) from None
                raise InstanceLockError(
                    f"No se pudo bloquear el perfil ({self.path}): {exc}"
                ) from None
            return
        if msvcrt is not None:  # pragma: no cover - solo Windows
            try:
                if os.fstat(descriptor).st_size == 0:
                    os.write(descriptor, b"\0")
                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if exc.errno in (errno.EACCES, getattr(errno, "EDEADLOCK", 36)):
                    raise InstanceAlreadyActive(
                        "Ya hay otra ventana de qbt-elrocho abierta con este perfil."
                    ) from None
                raise InstanceLockError(
                    f"No se pudo bloquear el perfil ({self.path}): {exc}"
                ) from None
            return
        raise InstanceLockError(
            "Esta plataforma no ofrece un bloqueo de archivo utilizable."
        )

    def release(self) -> None:
        descriptor = self._fd
        if descriptor is None:
            return
        self._fd = None
        try:
            if fcntl is not None:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                except OSError:
                    pass
            elif msvcrt is not None:  # pragma: no cover - solo Windows
                try:
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        finally:
            try:
                os.close(descriptor)
            except OSError:
                pass

    def __enter__(self) -> "InstanceLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.release()
