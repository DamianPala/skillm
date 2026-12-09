import base64
import http.client
import ipaddress
import os
import re
import socket
import ssl
import subprocess
import threading
import time
import urllib.request
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from contextlib import ExitStack, suppress
from pathlib import Path
from urllib.parse import SplitResult, urljoin, urlparse, urlsplit
from urllib.parse import unquote as url_unquote

from skillm.backend.fsutil import CopyError
from skillm.backend.tools import _kill, find_tool
from skillm.core.output import log, scanner_text


def repo_name_from_url(url: str) -> str:
    return url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")


_HTTP_USERINFO = re.compile(r"^([\x00-\x20]*https?://)([^/?#]*@)", re.IGNORECASE)

_SSH_PASSWORD = re.compile(r"^([\x00-\x20]*ssh://)([^:/?#]*:[^/?#]*@)", re.IGNORECASE)


def redact_url_userinfo(url: str) -> str:
    masked = _HTTP_USERINFO.sub(r"\g<1>***@", url, count=1)
    return _SSH_PASSWORD.sub(r"\g<1>***@", masked, count=1)


def redact_source_error(text: str, source: str) -> str:
    """Remove source credentials from transport diagnostics, including echoed passwords."""
    match = _HTTP_USERINFO.match(source) or _SSH_PASSWORD.match(source)
    if match is None:
        return text
    clean = text.replace(source, redact_url_userinfo(source))
    _, _, password = match[2][:-1].partition(":")
    if not password:
        return clean
    return clean.replace(password, "***").replace(url_unquote(password), "***")


# --- Network (tests replace these two functions with local fixtures) ---

_GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
}
# Git settings that can arrive through the environment and rewrite the clone's
# transport rules or URLs (`url.*.insteadOf`).
_GIT_CONFIG_ENV = re.compile(r"^GIT_CONFIG_(COUNT|PARAMETERS|KEY_\d+|VALUE_\d+)$")


def _git_clone_env() -> dict[str, str]:
    """The environment for the clone: the caller's, minus every injected git setting."""
    kept = {k: v for k, v in os.environ.items() if not _GIT_CONFIG_ENV.match(k)}
    return {**kept, **_GIT_ENV}


_GIT_CREDENTIAL_HELPER = r"""!f() {
    if test "$1" = get; then
        printf 'username=%s\npassword=%s\n' "$SKILLM_GIT_USERNAME" "$SKILLM_GIT_PASSWORD"
    fi
}; f"""


def git_credentials_problem(url: str) -> str | None:
    """Refuse HTTPS credentials the helper protocol cannot carry, before any change."""
    if _HTTP_USERINFO.match(url) is None:
        return None
    parsed = urlsplit(url)
    userinfo = url_unquote(parsed.username or "") + url_unquote(parsed.password or "")
    if any(char in userinfo for char in "\r\n\0"):
        return "Git credentials cannot contain NUL or line breaks"
    return None


def _git_clone_origin(url: str, env: dict[str, str]) -> str:
    """Keep passwords out of the origin passed to Git and scope HTTPS credentials."""
    if ssh := _SSH_PASSWORD.match(url):
        username = ssh[2].partition(":")[0]
        userinfo = f"{username}@" if username else ""
        return f"{ssh[1]}{userinfo}{url[ssh.end() :]}"

    match = _HTTP_USERINFO.match(url)
    if match is None:
        return url
    origin = _HTTP_USERINFO.sub(r"\g<1>", url, count=1)
    parsed = urlsplit(url)
    username = url_unquote(parsed.username or "")
    password = url_unquote(parsed.password or "")
    if problem := git_credentials_problem(url):
        raise ValueError(problem)

    authority = urlsplit(origin).netloc
    env.update(
        GIT_CONFIG_COUNT="2",
        GIT_CONFIG_KEY_0="credential.helper",
        GIT_CONFIG_VALUE_0="",
        GIT_CONFIG_KEY_1=f"credential.https://{authority}.helper",
        GIT_CONFIG_VALUE_1=_GIT_CREDENTIAL_HELPER,
        SKILLM_GIT_USERNAME=username,
        SKILLM_GIT_PASSWORD=password,
    )
    return origin


def fetch_git_clone(url: str, target: Path) -> tuple[bool, str]:
    """Clone `url` with depth 1 into `target`. Returns (ok, error text).

    The clone never uses the local or file transport, never takes the caller's git
    configuration, runs no hooks and fetches no submodules (F8).
    """
    git = find_tool("git")  # never one in the current directory
    if git is None:
        return False, "git was not found in PATH"
    env = _git_clone_env()
    try:
        origin = _git_clone_origin(url, env)
    except ValueError as error:
        return False, redact_source_error(str(error), url)
    result = subprocess.run(
        [
            git,
            "-c",
            "protocol.allow=never",
            "-c",
            "protocol.https.allow=always",
            "-c",
            "protocol.ssh.allow=always",
            "-c",
            "protocol.file.allow=never",
            "-c",
            "protocol.ext.allow=never",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "core.fsmonitor=false",
            "clone",
            "--depth",
            "1",
            "--no-local",
            "--no-recurse-submodules",
            "--",
            origin,
            str(target),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    return result.returncode == 0, result.stderr.strip()


def _public_download_ip(raw: str) -> bool:
    ip = ipaddress.ip_address(raw)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast


def check_download_host(url: str) -> tuple[list[str], str]:
    """Resolve the URL's host; (addresses, "") when all are public, else ([], why).

    Every `getaddrinfo` result must be a global unicast address: loopback,
    link-local, private, shared, unspecified and multicast ones are refused (F7).
    """
    parsed = urlparse(url)
    try:
        host, port = (
            parsed.hostname,
            parsed.port or (443 if parsed.scheme == "https" else 80),
        )
    except ValueError:
        return [], "the URL has an invalid port"
    if not host:
        return [], "the URL has no host"
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as err:
        return [], f"cannot resolve {host}: {err}"
    addresses: list[str] = []
    for info in infos:
        raw = str(info[4][0]).split("%")[0]
        if not _public_download_ip(raw):
            return [], f"{host} resolves to {raw}, which is not a public address"
        if raw not in addresses:
            addresses.append(raw)
    return addresses, ""


_DOWNLOAD_LIMIT = 1024 * 1024


def _download_ssl_context() -> ssl.SSLContext:
    return ssl.create_default_context()


def _time_left(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _resolve_before[T](resolve: Callable[[], T], deadline: float) -> T:
    # The system resolver has no timeout argument and may outlive the download.
    result: Future[T] = Future()

    def resolve_in_background() -> None:
        try:
            result.set_result(resolve())
        except Exception as error:
            result.set_exception(error)

    threading.Thread(target=resolve_in_background, daemon=True).start()
    return result.result(timeout=_time_left(deadline))


class _DownloadResponse(http.client.HTTPResponse):
    def _read_status(self) -> tuple[str, int, str]:
        # HTTPResponse.begin() only skips 100. Consume the other interim replies
        # on the same stream under the connection's deadline.
        status = super()._read_status()  # pyright: ignore[reportAttributeAccessIssue]
        while 100 <= status[1] < 200:
            http.client.parse_headers(self.fp)
            status = super()._read_status()  # pyright: ignore[reportAttributeAccessIssue]
        return status


class _DownloadConnection(http.client.HTTPConnection):
    response_class = _DownloadResponse

    def __init__(
        self,
        endpoint: tuple[str, int],
        addresses: list[str],
        *,
        tls_host: str | None,
        deadline: float,
        cleanup: ExitStack,
    ) -> None:
        super().__init__(*endpoint)
        self.addresses = addresses
        self.tls_host = tls_host
        self.deadline = deadline
        self.cleanup = cleanup

    def _dial(self) -> socket.socket:
        last_error = OSError("no address is available for the download")
        for index, address in enumerate(self.addresses):
            family = socket.AF_INET6 if ":" in address else socket.AF_INET
            attempts_left = len(self.addresses) - index
            connect_timeout = min(10.0, _time_left(self.deadline) / attempts_left)
            sock = None
            try:
                sock = socket.socket(family, socket.SOCK_STREAM)
                sock.settimeout(connect_timeout)
                sock.connect((address, self.port))
            except OSError as error:
                last_error = error
                if sock is not None:
                    sock.close()
            else:
                return sock
        raise last_error

    def connect(self) -> None:
        self.sock = self._dial()
        self.sock.settimeout(_time_left(self.deadline))
        # Keep an independent handle for shutdown across TLS wrapping and when
        # HTTPConnection hands the socket over to a connection-close response.
        interrupt = self.cleanup.enter_context(self.sock.dup())

        def stop_io() -> None:
            with suppress(OSError):
                interrupt.shutdown(socket.SHUT_RDWR)

        timer = threading.Timer(_time_left(self.deadline), stop_io)
        timer.daemon = True
        self.cleanup.callback(timer.cancel)
        timer.start()
        # http.client's set_tunnel state and CONNECT implementation are private.
        if self._tunnel_host:  # pyright: ignore[reportAttributeAccessIssue]
            self._tunnel()  # pyright: ignore[reportAttributeAccessIssue]
        if self.tls_host:
            self.sock = _download_ssl_context().wrap_socket(
                self.sock, server_hostname=self.tls_host
            )


def _download_proxy(
    scheme: str, authority: str, *, announce: bool = False
) -> tuple[str, int] | None:
    proxies = urllib.request.getproxies()
    key = scheme if proxies.get(scheme) else "all"
    value = proxies.get(key)
    if not value or urllib.request.proxy_bypass(authority):
        return None

    variable = f"{key}_proxy"
    if announce:
        log.debug(
            f"A proxy is set ({variable}): the proxy resolves the host, "
            "so address pinning does not apply to this download"
        )
    try:
        proxy = urlsplit(value if "://" in value else f"http://{value}")
        host, port = proxy.hostname, proxy.port
    except ValueError:
        raise ValueError(f"{variable} has an invalid proxy address") from None
    if proxy.scheme != "http":
        raise ValueError(f"{variable} uses an unsupported proxy scheme; use an HTTP proxy")
    if proxy.username is not None:
        raise ValueError(f"{variable} supplies proxy credentials, which are unsupported")
    if not host:
        raise ValueError(f"{variable} has no proxy host")
    return host, port or 80


def _proxy_addresses(endpoint: tuple[str, int]) -> list[str]:
    return list(
        dict.fromkeys(
            str(info[4][0]) for info in socket.getaddrinfo(*endpoint, type=socket.SOCK_STREAM)
        )
    )


def _download_body(response: http.client.HTTPResponse, url: str) -> tuple[str | None, str]:
    code = response.status
    if 300 <= code < 400:
        where = scanner_text(response.getheader("Location", "").strip())
        if where:
            with suppress(ValueError):
                where = urljoin(url, where)
        destination = redact_url_userinfo(where) if where else "another address"
        return None, f"redirected (HTTP {code}) to {destination}; add that URL directly"
    if not 200 <= code < 300:
        return None, f"HTTP {code}"

    # HTTPResponse disregards Content-Length when Transfer-Encoding is chunked.
    length = response.getheader("Content-Length", "")
    with suppress(ValueError):
        if int(length) > _DOWNLOAD_LIMIT:
            return None, "the file exceeds the 1 MiB download limit"
    body = response.read(_DOWNLOAD_LIMIT + 1)
    if len(body) > _DOWNLOAD_LIMIT:
        return None, "the file exceeds the 1 MiB download limit"
    if response.length:
        return None, "the download ended before the declared Content-Length"
    return body.decode("utf-8"), ""


def _download_headers(parsed: SplitResult, authority: str) -> dict[str, str]:
    headers = {"Host": authority}
    if parsed.username is not None:
        credentials = f"{url_unquote(parsed.username)}:{url_unquote(parsed.password or '')}"
        headers["Authorization"] = "Basic " + base64.b64encode(credentials.encode()).decode("ascii")
    return headers


_HTTP_CREDENTIALS_PROBLEM = "Use https for URLs with credentials"


def download_url_problem(url: str) -> str | None:
    """Validate locally knowable download refusals without resolving the host."""
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https"):
            return "only http and https URLs can be downloaded"
        if parsed.scheme == "http" and parsed.username is not None:
            return _HTTP_CREDENTIALS_PROBLEM
        if not (host := parsed.hostname):
            return "the URL has no host"
        _ = parsed.port
        host.encode("idna")
    except ValueError as err:
        return scanner_text(str(err))
    raw = host.split("%", 1)[0]
    try:
        public = _public_download_ip(raw)
    except ValueError:  # a hostname, checked after DNS resolution
        return None
    if not public:
        return f"{host} resolves to {raw}, which is not a public address"
    return None


def _download_endpoint(parsed: SplitResult) -> tuple[str, int, str]:
    assert parsed.hostname is not None
    host = parsed.hostname.encode("idna").decode("ascii")
    default_port = 443 if parsed.scheme == "https" else 80
    port = parsed.port or default_port
    authority = f"[{host}]" if ":" in host else host
    if port != default_port:
        authority = f"{authority}:{port}"
    return host, port, authority


def download_proxy_problem(url: str) -> str | None:
    """Check proxy settings for an already validated URL without DNS or connections."""
    parsed = urlsplit(url)
    _, _, authority = _download_endpoint(parsed)
    try:
        _download_proxy(parsed.scheme, authority)
    except ValueError as error:
        return str(error)
    return None


def _download(url: str, deadline: float) -> tuple[str | None, str]:
    if problem := download_url_problem(url):
        return None, problem
    parsed = urlsplit(url)
    host, port, authority = _download_endpoint(parsed)
    tls = parsed.scheme == "https"
    proxy = _download_proxy(parsed.scheme, authority, announce=True)

    addresses, problem = _resolve_before(lambda: check_download_host(url), deadline)
    if problem:
        return None, scanner_text(problem)
    if proxy:
        addresses = _resolve_before(lambda: _proxy_addresses(proxy), deadline)

    target = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    with ExitStack() as cleanup:
        connection = _DownloadConnection(
            proxy or (host, port),
            addresses,
            tls_host=host if tls else None,
            deadline=deadline,
            cleanup=cleanup,
        )
        cleanup.callback(connection.close)
        if proxy and tls:
            connection.set_tunnel(host, port)
        elif proxy:
            target = f"{parsed.scheme}://{authority}{target}"
        connection.request("GET", target, headers=_download_headers(parsed, authority))
        with connection.getresponse() as response:
            return _download_body(response, url)


def fetch_url_text(url: str, *, timeout: float = 60) -> tuple[str | None, str]:
    """Download UTF-8 text with a single deadline and checked addresses (F7)."""
    deadline = time.monotonic() + timeout
    try:
        result = _download(url, deadline)
        _time_left(deadline)
        return result
    except UnicodeDecodeError:
        return None, "the file is not UTF-8 text"
    except (OSError, http.client.HTTPException, ValueError) as error:
        if isinstance(error, TimeoutError) or time.monotonic() >= deadline:
            return None, f"download timed out after {timeout:g} seconds"
        # http.client quotes a malformed status line whole (up to 64 KiB of server text).
        text = str(error).strip() or "download failed"
        return None, scanner_text(text if len(text) <= 200 else f"{text[:200]}...")


# Git, hardened: the clone's own metadata is not trusted (R34)


class _Deadline:
    """One overall time limit for the git work of a scanned copy; kills the process
    group of every git process it watches when the time is up."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.expired = False
        self._procs: list[subprocess.Popen[bytes]] = []
        self._timer = threading.Timer(seconds, self._fire)
        self._timer.daemon = True
        self._timer.start()

    def watch(self, proc: subprocess.Popen[bytes]) -> None:
        self._procs.append(proc)
        if self.expired:
            _kill(proc)

    def _fire(self) -> None:
        self.expired = True
        for proc in self._procs:
            _kill(proc)

    def check(self) -> None:
        if self.expired:
            raise CopyError(f"git did not finish within {self.seconds:g} seconds")

    def cancel(self) -> None:
        self._timer.cancel()


def _git_env() -> dict[str, str]:
    """The environment of every git call: no inherited GIT_* variable, no user or system
    config, no replace objects, no lazy fetch, no prompt."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
    )
    return env


def _git_exe() -> str:
    """The absolute path of `git`, found in the absolute directories of PATH only."""
    exe = find_tool("git")
    if exe is None:
        raise CopyError("git was not found in PATH")
    return exe


def _git_args(root: Path, *args: str) -> list[str]:
    return [
        _git_exe(),
        "-c",
        "protocol.allow=never",
        "-c",
        "core.fsmonitor=false",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-C",
        str(root),
        *args,
    ]


def _git_popen(
    root: Path,
    args: Sequence[str],
    stdin: int | None = None,
    stdout: int | None = None,
    stderr: int | None = None,
) -> subprocess.Popen[bytes]:
    try:
        return subprocess.Popen(
            _git_args(root, *args),
            env=_git_env(),
            start_new_session=os.name == "posix",
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
        )
    except OSError as exc:
        raise CopyError(f"cannot run git for {root}: {exc}") from exc


def _git_out(root: Path, args: Sequence[str], deadline: _Deadline) -> bytes:
    proc = _git_popen(root, args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline.watch(proc)
    out, err = proc.communicate()
    deadline.check()
    if proc.returncode != 0:
        detail = err.decode("utf-8", "replace").strip()[:300]
        raise CopyError(f"git {args[0]} failed in {root}: {detail}")
    return out


_BAD_CONFIG_KEYS = ("include.", "includeif.")
