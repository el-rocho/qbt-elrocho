"""Cliente para la Web API de qBittorrent: consulta y envío de torrents."""

import json
import math
import re
import secrets
import threading
from dataclasses import dataclass
from http.cookiejar import CookieJar
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .status import MAX_REMOTE_TORRENTS

# Las listas de torrents incluyen metadatos de todo el servidor y, durante la
# revisión previa, los manifiestos de archivos. No caben necesariamente en el
# presupuesto de las respuestas pequeñas (versión, login o directorios).
MAX_RESPONSE_BYTES = 2_000_000
MAX_TORRENTS_RESPONSE_BYTES = 32_000_000
MAX_ENTRIES = 2_000
_VERSION_TEXT = re.compile(r"^v?\d+(?:\.\d+){1,3}$")
# Primer WebAPI con `app/getDirectoryContent?withMetadata` (changelog oficial 2.11.8).
_MIN_WEBAPI_DIRECTORY_METADATA = (2, 11, 8)
# Primer WebAPI que interpreta `forced` en `torrents/add`: qBittorrent 5.1.0
# (WebAPI 2.11.4). Las 5.0.x (2.11.2) no lo admiten.
_MIN_WEBAPI_FORCE_START = (2, 11, 4)
# `stopped` en `torrents/add` está disponible desde qBittorrent 5.1.0. En
# versiones anteriores no se garantiza que detenga el torrent.
_MIN_WEBAPI_STOPPED = (2, 11, 4)


class QBittorrentError(RuntimeError):
    """Error de transporte o respuesta de la API, sin incluir secretos."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        # Código HTTP cuando el fallo provino de una respuesta; None si no hubo
        # respuesta utilizable (conexión, timeout, cuerpo inválido, etc.).
        self.status_code = status_code


class QBittorrentAuthError(QBittorrentError):
    """Faltan credenciales, la sesión caducó o fue rechazada."""


@dataclass(frozen=True)
class ServerCapabilities:
    """Capacidades derivadas de la versión de WebAPI, no de permisos probados.

    ``torrents`` indica que la API v2 de torrents existe en ese servidor y
    ``directories`` que ``getDirectoryContent`` acepta ``withMetadata``.
    ``force_start`` indica que ``torrents/add`` interpreta ``forced`` y
    ``stopped`` (qBittorrent 5.1+, WebAPI 2.11.4+). Es informativa: cada envío
    forzado vuelve a leer la versión justo antes del ``POST`` para no decidir
    con capacidades obsoletas. Ninguna de las tres afirma que el usuario
    autenticado tenga permiso para usarlas: eso solo se comprueba al llamar al
    endpoint correspondiente.
    """

    version: str
    webapi_version: str
    torrents: bool
    directories: bool
    force_start: bool = False


class _RejectRedirects(HTTPRedirectHandler):
    """Ninguna redirección se sigue: evita reenviar credenciales a otro destino."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = build_opener(_RejectRedirects())


def urlopen(request: Request, timeout: float | None = None):
    """Abre la petición con el opener interno que rechaza redirecciones."""
    if timeout is None:
        return _opener.open(request)
    return _opener.open(request, timeout=timeout)


def _is_valid_progress(value: object) -> bool:
    """El progreso debe ser un número finito dentro de [0, 1]."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and 0.0 <= value <= 1.0


def _version_components(text: str, count: int = 3) -> tuple[int, ...]:
    parts = [int(part) for part in text.lstrip("vV").split(".")]
    parts = (parts + [0] * count)[:count]
    return tuple(parts)


def _quote_multipart_name(value: str) -> str:
    """Escapa comillas y barras invertidas para una cabecera ``Content-Disposition``."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _multipart_body(fields: dict[str, str], file_field: str, filename: str,
                    content: bytes, content_type: str, boundary: str) -> bytes:
    """Cuerpo ``multipart/form-data`` con campos de texto y un único archivo."""
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(f"--{boundary}\r\n".encode("ascii"))
        parts.append(
            f'Content-Disposition: form-data; name="{_quote_multipart_name(name)}"\r\n\r\n'
            .encode("utf-8")
        )
        parts.append(value.encode("utf-8"))
        parts.append(b"\r\n")
    parts.append(f"--{boundary}\r\n".encode("ascii"))
    parts.append(
        f'Content-Disposition: form-data; name="{_quote_multipart_name(file_field)}"; '
        f'filename="{_quote_multipart_name(filename)}"\r\n'.encode("utf-8")
    )
    parts.append(f"Content-Type: {content_type}\r\n\r\n".encode("ascii"))
    parts.append(content)
    parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(parts)


def _parse_add_result(content: bytes) -> dict | None:
    """Parsea la respuesta JSON de ``torrents/add`` (qBittorrent 5.2+).

    La API moderna responde con ``added_torrent_ids``, ``success_count``,
    ``pending_count`` y ``failure_count`` en lugar del texto ``Ok.``. Devuelve
    el objeto si trae los contadores numéricos esperados y ``None`` si la
    respuesta no es ese JSON (por ejemplo, el ``Ok.`` de versiones antiguas).
    """
    try:
        data = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    for key in ("success_count", "pending_count", "failure_count"):
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            return None
    return data


class QBittorrentClient:
    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        timeout: float = 8.0,
        max_response_bytes: int | None = None,
        max_entries: int | None = None,
    ) -> None:
        # timeout es el de urllib: inactividad por operación de socket, no un
        # plazo total para la consulta completa.
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        # Un límite explícito conserva su alcance sobre todos los endpoints.
        self.max_response_bytes = MAX_RESPONSE_BYTES if max_response_bytes is None else max_response_bytes
        self.max_torrents_response_bytes = (
            MAX_TORRENTS_RESPONSE_BYTES if max_response_bytes is None else max_response_bytes
        )
        self.max_entries = MAX_ENTRIES if max_entries is None else max_entries
        self.max_torrents = MAX_REMOTE_TORRENTS if max_entries is None else max_entries
        # Sesión exclusivamente en memoria. Las lecturas paralelas solo
        # serializan las operaciones de cookies, nunca la espera de red.
        self._session_lock = threading.RLock()
        self._cookies = CookieJar()
        self._authenticated = False

    @property
    def authenticated(self) -> bool:
        """True solo tras un login aceptado con cookie de sesión en memoria."""
        with self._session_lock:
            return self._authenticated

    def clear_session(self) -> None:
        """Olvida la sesión local. No realiza ninguna petición de red."""
        with self._session_lock:
            self._cookies.clear()
            self._authenticated = False

    def _origin_headers(self) -> dict[str, str]:
        # qBittorrent exige Referer u Origin con el mismo host y puerto que el
        # Host de la petición; Origin nunca lleva ruta.
        parts = urlsplit(self.base_url)
        return {
            "Referer": f"{self.base_url}/",
            "Origin": f"{parts.scheme}://{parts.netloc}",
        }

    def _raise_http_error(self, code: int, endpoint: str) -> None:
        if code in (401, 403):
            # Un rechazo invalida la cookie: no se reintenta con ella.
            self.clear_session()
            if code == 403:
                message = (
                    f"Acceso no autorizado (HTTP 403) para {endpoint}. "
                    "Compruebe la lista blanca o la sesión de la WebUI."
                )
            else:
                message = (
                    f"No autenticado (HTTP 401) para {endpoint}. "
                    "La WebUI exige iniciar sesión."
                )
            raise QBittorrentAuthError(message, status_code=code) from None
        if 300 <= code < 400:
            raise QBittorrentError(
                f"qBitTorrent devolvió una redirección (HTTP {code}) para {endpoint}; "
                "no se sigue para no exponer credenciales",
                status_code=code,
            ) from None
        if endpoint == "app/getDirectoryContent":
            # Para directorios, 400 y 404 tienen un significado concreto que el
            # usuario puede corregir (ruta mal escrita o inexistente), distinto
            # del mensaje genérico de transporte.
            if code == 400:
                raise QBittorrentError(
                    f"Ruta no válida para {endpoint}: debe ser una ruta absoluta "
                    "no vacía (HTTP 400)",
                    status_code=code,
                ) from None
            if code == 404:
                # Un 404 no distingue una ruta inexistente de un endpoint que
                # la versión del servidor no expone: no se afirma ninguna de
                # las dos causas ni se deduce incompatibilidad.
                raise QBittorrentError(
                    f"HTTP 404 para {endpoint}: la ruta no existe en el servidor "
                    "o la Web API no expone ese endpoint",
                    status_code=code,
                ) from None
        if endpoint == "torrents/add" and code == 409:
            # qBittorrent 5.2+ responde 409 cuando el torrent ya está en la
            # lista de descargas (duplicado): no es un error de transporte.
            raise QBittorrentError(
                "El torrent ya está en el servidor (HTTP 409)",
                status_code=code,
            ) from None
        if endpoint == "torrents/add" and code == 415:
            raise QBittorrentError(
                "qBitTorrent rechazó el archivo: no es un torrent válido (HTTP 415)",
                status_code=code,
            ) from None
        raise QBittorrentError(
            f"qBitTorrent devolvió HTTP {code} para {endpoint}", status_code=code
        ) from None

    def _request(
        self,
        method: str,
        endpoint: str,
        params: dict[str, str] | None = None,
        data: bytes | None = None,
        allow_empty: bool = False,
        send_api_key: bool = True,
        content_type: str | None = None,
    ) -> tuple[int, bytes]:
        response_limit = (
            self.max_torrents_response_bytes if endpoint == "torrents/info"
            else self.max_response_bytes
        )
        url = f"{self.base_url}/api/v2/{endpoint}"
        if params:
            url += "?" + urlencode(params)
        headers = {"Accept": "application/json, text/plain"}
        headers.update(self._origin_headers())
        if send_api_key and self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if data is not None:
            headers["Content-Type"] = content_type or "application/x-www-form-urlencoded"
        request = Request(url, data=data, headers=headers, method=method)
        # CookieJar usa el nombre y valor devueltos por el servidor; no se
        # asume SID ni ningún prefijo concreto.
        with self._session_lock:
            self._cookies.add_cookie_header(request)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                status = response.status
                with self._session_lock:
                    self._cookies.extract_cookies(response, request)
                content = response.read(response_limit + 1)
        except HTTPError as exc:
            # HTTPError también es una respuesta abierta; se cierra antes de
            # traducir el error para no retener sockets entre reintentos.
            code = exc.code
            exc.close()
            self._raise_http_error(code, endpoint)
        except (URLError, TimeoutError, OSError) as exc:
            raise QBittorrentError(f"No se pudo conectar con qBitTorrent ({type(exc).__name__})") from None
        if len(content) > response_limit:
            raise QBittorrentError(
                f"La respuesta de {endpoint} supera el límite de {response_limit} bytes"
            )
        if not content and not allow_empty:
            raise QBittorrentError(f"Respuesta vacía de qBitTorrent para {endpoint}")
        return status, content

    def _get(self, endpoint: str, params: dict[str, str] | None = None) -> bytes:
        _status, content = self._request("GET", endpoint, params=params)
        return content

    def login(self, username: str, password: str) -> None:
        """Crea la sesión: HTTP 200 ``Ok.`` o HTTP 204 sin cuerpo, con cookie.

        Las credenciales viajan en el cuerpo del formulario y no se guardan.
        La API reciente usa 204; la antigua devuelve ``Ok.``. Cualquier otra
        respuesta o error limpia la sesión y no deja cookie reutilizable.
        """
        endpoint = "auth/login"
        # Se descarta cualquier sesión previa: el login sustituye la sesión.
        self.clear_session()
        data = urlencode({"username": username, "password": password}).encode("utf-8")
        try:
            status, content = self._request(
                "POST", endpoint, data=data, allow_empty=True, send_api_key=False
            )
        except QBittorrentError:
            self.clear_session()
            raise
        try:
            text = content.decode("utf-8").strip()
        except UnicodeDecodeError:
            text = ""
        accepted = (status == 200 and text == "Ok.") or (status == 204 and not content)
        if not accepted:
            self.clear_session()
            raise QBittorrentAuthError(
                f"qBitTorrent rechazó las credenciales en {endpoint}"
            ) from None
        probe = Request(f"{self.base_url}/api/v2/app/version")
        with self._session_lock:
            self._cookies.add_cookie_header(probe)
        if not probe.has_header("Cookie"):
            self.clear_session()
            raise QBittorrentAuthError(
                f"qBitTorrent aceptó {endpoint} pero no entregó una cookie utilizable para la API"
            ) from None
        with self._session_lock:
            self._authenticated = True

    @staticmethod
    def _decode_text(content: bytes, endpoint: str) -> str:
        try:
            return content.decode("utf-8").strip()
        except UnicodeDecodeError:
            raise QBittorrentError(f"Respuesta no válida de qBitTorrent para {endpoint}") from None

    def _json_list(self, endpoint: str, params: dict[str, str], *, post: bool = False) -> list[dict]:
        if post:
            _, content = self._request("POST", endpoint, data=urlencode(params).encode("utf-8"))
        else:
            content = self._get(endpoint, params)
        try:
            data = json.loads(content)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise QBittorrentError(f"Respuesta no válida de qBitTorrent para {endpoint}") from None
        if not isinstance(data, list):
            raise QBittorrentError(f"Respuesta no válida de qBitTorrent para {endpoint}: se esperaba una lista")
        limit = self.max_torrents if endpoint == "torrents/info" else self.max_entries
        if len(data) > limit:
            raise QBittorrentError(
                f"La respuesta de {endpoint} supera el límite de {limit} entradas"
            )
        return data

    def version(self) -> str:
        endpoint = "app/version"
        text = self._decode_text(self._get(endpoint), endpoint)
        if not _VERSION_TEXT.match(text):
            raise QBittorrentError(f"Respuesta no válida de qBitTorrent para {endpoint}")
        return text

    def webapi_version(self) -> str:
        endpoint = "app/webapiVersion"
        text = self._decode_text(self._get(endpoint), endpoint)
        if not _VERSION_TEXT.match(text):
            raise QBittorrentError(f"Respuesta no válida de qBitTorrent para {endpoint}")
        return text

    def capabilities(self) -> ServerCapabilities:
        """Lee las versiones y deduce la API disponible según el WebAPI.

        No sondea ``torrents/info`` ni ``getDirectoryContent`` y por tanto no
        demuestra permisos: solo qué endpoints define la versión del servidor.
        """
        version = self.version()
        webapi_version = self.webapi_version()
        components = _version_components(webapi_version)
        torrents = components[0] == 2
        directories = torrents and components >= _MIN_WEBAPI_DIRECTORY_METADATA
        force_start = torrents and components >= _MIN_WEBAPI_FORCE_START
        return ServerCapabilities(
            version=version,
            webapi_version=webapi_version,
            torrents=torrents,
            directories=directories,
            force_start=force_start,
        )

    def torrents_info(self, include_files: bool = False, *, hashes=None) -> list[dict]:
        endpoint = "torrents/info"
        params = {"includeFiles": str(include_files).lower()}
        if hashes is not None:
            if not hashes:
                raise ValueError("El filtro necesita identificadores")
            params["hashes"] = "|".join(hashes)
        entries = self._json_list(endpoint, params)
        for entry in entries:
            if not isinstance(entry, dict):
                raise QBittorrentError(f"Respuesta no válida de qBitTorrent para {endpoint}: entrada no es objeto")
            if not isinstance(entry.get("name"), str) or not entry["name"].strip():
                raise QBittorrentError(f"Respuesta no válida de qBitTorrent para {endpoint}: falta el nombre")
            if "state" in entry and not isinstance(entry["state"], str):
                raise QBittorrentError(f"Respuesta no válida de qBitTorrent para {endpoint}: estado no válido")
            if "progress" in entry and not _is_valid_progress(entry["progress"]):
                raise QBittorrentError(f"Respuesta no válida de qBitTorrent para {endpoint}: progreso no válido")
            if "save_path" in entry and not isinstance(entry["save_path"], str):
                raise QBittorrentError(f"Respuesta no válida de qBitTorrent para {endpoint}: destino no válido")
        return entries

    def directory_content(self, path: str, with_metadata: bool = True, mode: str = "all") -> list[dict]:
        """Lista solo el nivel inmediato; la API no es recursiva.

        ``mode`` filtra por tipo de entrada (``dirs``, ``files`` o ``all``).
        El servidor asume ``all`` cuando el parámetro se omite, así que ``all``
        no se envía para conservar la URL de las consultas existentes.
        """
        endpoint = "app/getDirectoryContent"
        params = {"dirPath": path, "withMetadata": str(with_metadata).lower()}
        if mode != "all":
            params["mode"] = mode
        # qBittorrent 5.3.0 transforma incluso %2B en espacio al leer GET.
        # Su parser de formulario POST preserva el + literal codificado.
        entries = self._json_list(endpoint, params, post="+" in path)
        if with_metadata:
            for entry in entries:
                if not isinstance(entry, dict):
                    raise QBittorrentError(
                        f"Respuesta no válida de qBitTorrent para {endpoint}: entrada no es objeto"
                    )
                if not isinstance(entry.get("name"), str) or not entry["name"].strip():
                    raise QBittorrentError(f"Respuesta no válida de qBitTorrent para {endpoint}: falta el nombre")
                if not isinstance(entry.get("type"), str) or entry["type"] not in {"dir", "file"}:
                    raise QBittorrentError(f"Respuesta no válida de qBitTorrent para {endpoint}: tipo no válido")
                if "size" in entry and (
                    isinstance(entry["size"], bool) or not isinstance(entry["size"], int) or entry["size"] < 0
                ):
                    raise QBittorrentError(f"Respuesta no válida de qBitTorrent para {endpoint}: tamaño no válido")
        return entries

    def _force_start_supported(self) -> bool:
        """Comprueba la versión actual; False indica que no se enviará forced.

        La comprobación fresca evita usar una capacidad cacheada si el servidor
        cambió bajo la misma URL. Los errores al consultar la versión se
        propagan; una versión válida sin soporte permite enviar el torrent con
        los campos normales.
        """
        components = _version_components(self.webapi_version())
        return components[0] == 2 and components >= _MIN_WEBAPI_FORCE_START

    def add_torrent(self, content: bytes, filename: str, save_path: str, *,
                    force_start: bool = False) -> bool | None:
        """Envía un archivo .torrent a ``torrents/add`` con su destino elegido.

        El archivo viaja como ``multipart/form-data`` en el campo ``torrents``;
        ``savepath`` es el destino y ``autoTMM=false`` asegura que qBittorrent
        respete esa ruta en lugar de aplicar su gestión automática.

        ``force_start`` es opcional; la versión de Web API se consulta justo
        antes de cada POST forzado. Si la admite se envían ``forced=true`` y
        ``stopped=false``; si no, el torrent se añade normalmente sin esos
        campos. Los errores al consultar la versión sí abortan el envío.
        Devuelve True si se aplicó el inicio forzado, False si se pidió pero la
        API no lo admite, y None cuando no se solicitó.

        Acepta como éxito tanto ``Ok.`` (API antigua) como el JSON de la API
        moderna (``success_count`` mayor que cero). ``Fails.``, 415 (torrent
        inválido), 409 (ya está en el servidor) y los demás errores HTTP se
        traducen en excepciones; un 401/403 invalida la sesión como en el resto
        de la API.
        """
        fields = {"savepath": save_path, "autoTMM": "false"}
        force_start_applied = None
        if force_start:
            force_start_applied = self._force_start_supported()
            if force_start_applied:
                fields["forced"] = "true"
                # `stopped=false` evita que la preferencia global de añadir en
                # pausa deje el torrent detenido tras el inicio forzado.
                fields["stopped"] = "false"
        boundary = f"----qbt-elrocho-{secrets.token_hex(16)}"
        body = _multipart_body(
            fields,
            "torrents", filename, content, "application/x-bittorrent", boundary,
        )
        self._post_add(body, boundary)
        return force_start_applied

    def _post_add(self, body: bytes, boundary: str) -> None:
        """Ejecuta el POST de ``torrents/add`` y traduce cualquier rechazo.

        No reintenta: un timeout o un error HTTP deja el resultado en duda y
        repetir el POST podría duplicar el torrent. Acepta el ``Ok.`` antiguo y
        el JSON moderno con ``success_count`` mayor que cero.
        """
        endpoint = "torrents/add"
        status, response = self._request(
            "POST", endpoint, data=body,
            content_type=f"multipart/form-data; boundary={boundary}",
        )
        text = self._decode_text(response, endpoint)
        if status == 200 and text == "Ok.":
            return
        if text == "Fails.":
            raise QBittorrentError("qBitTorrent rechazó el torrent (Fails.)")
        added = _parse_add_result(response)
        if added is not None:
            if added["failure_count"] == 0 and added["success_count"] > 0:
                return
            raise QBittorrentError(
                "qBitTorrent no añadió el torrent: no es válido o ya está en el servidor"
            )
        raise QBittorrentError(
            f"Respuesta inesperada de qBitTorrent para {endpoint}: {text or 'vacía'}"
        )

    def add_torrent_stopped(self, content: bytes, filename: str, save_path: str) -> None:
        """Añade un ``.torrent`` detenido, sin iniciar la descarga ni forzarla.

        Se consulta la versión de Web API justo antes del POST: ``stopped``
        requiere qBittorrent 5.1.0 (WebAPI 2.11.4) o posterior. Si la versión
        no lo admite se lanza un error y no se envía nada; nunca se degrada a
        un alta normal, que empezaría a descargar.

        El cuerpo fija ``autoTMM=false`` para respetar ``savepath``,
        ``stopped=true`` y ``forced=false``, y ``skip_checking=false`` para no
        saltarse la comprobación de datos. Un error de transporte no se
        reintenta. El método solo confirma que el servidor aceptó el alta: no
        demuestra que el torrent quede detenido ni que sus datos sean íntegros.
        """
        webapi_version = self.webapi_version()
        components = _version_components(webapi_version)
        if not (components[0] == 2 and components >= _MIN_WEBAPI_STOPPED):
            raise QBittorrentError(
                "qBitTorrent no admite añadir torrents detenidos con esta "
                f"versión de Web API ({webapi_version}); no se envía"
            )
        fields = {
            "savepath": save_path,
            "autoTMM": "false",
            "stopped": "true",
            "forced": "false",
            "skip_checking": "false",
        }
        boundary = f"----qbt-elrocho-{secrets.token_hex(16)}"
        body = _multipart_body(
            fields,
            "torrents", filename, content, "application/x-bittorrent", boundary,
        )
        self._post_add(body, boundary)
