"""F7: single-file downloads over real loopback connections."""

import base64
import json
import logging
import os
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlsplit

import pytest

from conftest import HomeEnv, _git, write_skill
from seam import skillm
from skillm import app as app_module
from skillm.backend import git as git_module
from skillm.backend import library as library_module
from skillm.backend import paths as paths_module
from skillm.backend import tools as tools_module
from skillm.commands import actions as actions_module
from test_add_remove_output import assert_add_pair, home_bytes, last_stderr_object

_HOST = "skills.example.com"
_TLS = Path(__file__).parent / "fixtures" / "tls"
_BODY = b"---\nname: served\ndescription: d\n---\n"
_LIMIT = 1024 * 1024
_HINTS = b"HTTP/1.1 103 Early Hints\r\nLink: </ok.md>; rel=preload\r\n\r\n"


class _Server(ThreadingHTTPServer):
    def server_bind(self) -> None:
        # The test server has no need to reverse-resolve its loopback address.
        self.socket.bind(self.server_address)
        self.server_address = self.socket.getsockname()
        self.server_name = str(self.server_address[0])
        self.server_port = self.server_address[1]

    def __init__(
        self,
        bind: str,
        context: ssl.SSLContext,
        *,
        tls: bool,
        handler: type[BaseHTTPRequestHandler],
    ) -> None:
        self.address_family = socket.AF_INET6 if ":" in bind else socket.AF_INET
        self.context = context
        self.requests: list[tuple[str, str, str | None]] = []
        self.authorization: str | None = None
        self.release = threading.Event()
        super().__init__((bind, 0), handler, bind_and_activate=False)
        try:
            self.server_bind()
            if tls:
                self.socket = context.wrap_socket(self.socket, server_side=True)
            self.server_activate()
        except BaseException:
            self.server_close()
            raise

    def handle_error(self, request: object, client_address: object) -> None:
        raise


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, *args: object) -> None:
        pass

    def do_CONNECT(self) -> None:
        self.server.requests.append((self.command, self.path, self.headers.get("Host")))
        self.send_response(200, "Connection established")
        self.end_headers()
        # Act as the target inside the tunnel, so no onward connection is needed.
        with self.server.context.wrap_socket(self.connection, server_side=True) as tunnel:
            type(self)(tunnel, self.client_address, self.server)

    def do_GET(self) -> None:
        self.server.authorization = self.headers.get("Authorization")
        self.server.requests.append((self.command, self.path, self.headers.get("Host")))
        routes = {
            "/301.md": lambda: self._redirect(301, "/ok.md"),
            "/302.md": lambda: self._redirect(302, "/ok.md"),
            "/redirect.md": lambda: self._redirect(302, "http://169.254.169.254/latest/x.md"),
            "/no-location.md": lambda: self._redirect(302, ""),
            "/escaped.md": lambda: self._redirect(302, "/ok\t.md\x1b"),
            "/oversize.md": self._oversize,
            "/chunked.md": self._chunked,
            "/exact.md": lambda: self._send(200, b"x" * _LIMIT),
            "/invalid.md": lambda: self._send(200, b"\xff"),
            "/slow.md": self._slow,
            "/hints.md": self._hints,
            "/slow-hints.md": lambda: self._trickle(_HINTS),
            "/garbage.md": lambda: self.wfile.write(b"X" * 60000 + b"\r\n\r\n"),
        }
        if self.path in routes:
            routes[self.path]()
        elif self.path in ("/ok.md", "/[one].md?key=[two]") or self.path.startswith("http://"):
            self._send(200, _BODY)
        else:
            self._send(404, _BODY)

    def _send(self, code: int, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, code: int, location: str) -> None:
        self.send_response(code)
        if location:
            self.send_header("Location", location)
        self.end_headers()

    def _oversize(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", str(_LIMIT + 1))
        self.end_headers()
        self.server.release.wait(3)

    def _chunked(self) -> None:
        self.send_response(200)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.wfile.write(b"100000\r\n" + b"x" * _LIMIT + b"\r\n1\r\ny\r\n0\r\n\r\n")

    def _hints(self) -> None:
        self.wfile.write(_HINTS + b"HTTP/1.1 100 Continue\r\n\r\n" + _HINTS)
        self._send(200, _BODY)

    def _slow(self) -> None:
        self.send_response(200)
        self.end_headers()
        self._trickle(b"x")

    def _trickle(self, data: bytes) -> None:
        # Bounded, so a client without a total deadline fails the test instead of hanging.
        stop = time.monotonic() + 2
        with suppress(OSError):
            while time.monotonic() < stop and not self.server.release.wait(0.05):
                self.wfile.write(data)


class _GitHandler(_Handler):
    repo_root: Path
    git: str
    expected_auth: str

    def do_GET(self) -> None:
        self._serve_git()

    def do_POST(self) -> None:
        self._serve_git()

    def _serve_git(self) -> None:
        authorization = self.headers.get("Authorization")
        if authorization != self.expected_auth:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="skillm test"')
            self.end_headers()
            return
        self.server.authorization = authorization
        url = urlsplit(self.path)
        length = self.headers.get("Content-Length", "0")
        env = dict(
            os.environ,
            GIT_PROJECT_ROOT=str(self.repo_root),
            GIT_HTTP_EXPORT_ALL="1",
            PATH_INFO=url.path,
            QUERY_STRING=url.query,
            REQUEST_METHOD=self.command,
            CONTENT_TYPE=self.headers.get("Content-Type", ""),
            CONTENT_LENGTH=length,
            HTTP_GIT_PROTOCOL=self.headers.get("Git-Protocol", ""),
        )
        response = subprocess.run(
            [self.git, "http-backend"],
            env=env,
            input=self.rfile.read(int(length)),
            capture_output=True,
            check=True,
            timeout=10,
        )
        headers, body = response.stdout.split(b"\r\n\r\n", 1)
        self.send_response(200)
        for field in headers.decode("ascii").split("\r\n"):
            name, value = field.split(":", 1)
            self.send_header(name, value.strip())
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(autouse=True)
def _clear_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)


@pytest.fixture
def tls_context(monkeypatch: pytest.MonkeyPatch) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(_TLS / "server.pem", _TLS / "server-key.pem")
    monkeypatch.setattr(
        skillm, "_download_ssl_context", lambda: ssl.create_default_context(cafile=_TLS / "ca.pem")
    )
    return context


@contextmanager
def _serve(
    context: ssl.SSLContext,
    *,
    tls: bool = False,
    bind: str = "127.0.0.1",
    handler: type[BaseHTTPRequestHandler] = _Handler,
) -> Iterator[_Server]:
    with _Server(bind, context, tls=tls, handler=handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server
        finally:
            server.release.set()
            server.shutdown()
            thread.join()


@pytest.fixture
def pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_dns(*args: object, **kwargs: object) -> None:
        pytest.fail("tried to resolve a checked address or hostname again")

    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    monkeypatch.setattr(skillm, "check_download_host", lambda url: (["127.0.0.1"], ""))


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_f7_200_pins_the_address_and_sends_host(
    scheme: str, pinned: None, tls_context: ssl.SSLContext
) -> None:
    names: list[str | None] = []
    tls_context.set_servername_callback(lambda sock, name, context: names.append(name))
    with _serve(tls_context, tls=scheme == "https") as server:
        authority = f"{_HOST}:{server.server_port}"
        assert git_module.fetch_url_text(f"{scheme}://{authority}/ok.md") == (_BODY.decode(), "")
        assert server.requests == [("GET", "/ok.md", authority)]
    assert names == ([_HOST] if scheme == "https" else [])


@pytest.mark.parametrize("credentials", ["alice", ":secret", "alice:secret"])
def test_o26_add_refuses_http_credentials_before_download(
    credentials: str, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    def forbidden(*args: object) -> None:
        pytest.fail("attempted to download a plain HTTP URL with credentials")

    monkeypatch.setattr(skillm, "fetch_url_text", forbidden)
    before = home_bytes(bare_home)
    errors = []
    for mode in ([], ["--dry-run"]):
        url = f"http://{credentials}@{_HOST}/ok.md"
        assert app_module.main(["add", url, "--json", *mode]) == 1
        output = capsys.readouterr()
        assert output.out == ""
        assert credentials not in output.err
        errors.append(last_stderr_object(output.err)["error"])
    assert errors[0] == errors[1]
    assert errors[0]["kind"] == "precondition_failed"
    assert "Use https" in errors[0]["message"]
    assert home_bytes(bare_home) == before


def test_o26_fetch_refuses_http_credentials_before_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object) -> None:
        raise AssertionError("resolved a plain HTTP URL with credentials")

    monkeypatch.setattr(skillm, "check_download_host", forbidden)
    text, reason = git_module.fetch_url_text(f"http://alice:secret@{_HOST}/ok.md")
    assert text is None and "Use https" in reason


def test_o26_https_keeps_basic_auth(pinned: None, tls_context: ssl.SSLContext) -> None:
    with _serve(tls_context, tls=True) as server:
        url = f"https://alice:s%40fe@{_HOST}:{server.server_port}/ok.md"
        assert git_module.fetch_url_text(url) == (_BODY.decode(), "")
        assert server.authorization == "Basic YWxpY2U6c0BmZQ=="


def test_r4_https_clone_authenticates_without_credentials_in_git_argv(
    bare_home: HomeEnv, tls_context: ssl.SSLContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    git = tools_module.find_tool("git")
    assert git is not None
    repo = bare_home.home / "repo.git"
    write_skill(repo, "served", "fixture from smart HTTP")
    _git(repo, "init", "-q")
    _git(repo, "add", "SKILL.md")
    _git(repo, "commit", "-qm", "Add fixture skill")
    username = "fixture+alice"
    password = "fixture-password$%"
    encoded_userinfo = f"{quote(username, safe='')}:{quote(password, safe='')}"
    basic_auth = "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()

    class AuthenticatedGit(_GitHandler):
        repo_root = repo.parent
        expected_auth = basic_auth

    AuthenticatedGit.git = git
    trace_file = bare_home.scratch / "trace.jsonl"
    monkeypatch.setenv("GIT_SSL_CAINFO", str(_TLS / "ca.pem"))
    monkeypatch.delenv("GIT_SSL_NO_VERIFY", raising=False)
    monkeypatch.setenv("GIT_TRACE", "1")
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace_file))
    monkeypatch.setenv("GIT_TRACE_REDACT", "0")
    origin = f"https://{_HOST}/repo.git"
    source = f"https://{encoded_userinfo}@{_HOST}/repo.git"
    target = bare_home.library / "repo"
    with _serve(tls_context, handler=AuthenticatedGit) as proxy:
        monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{proxy.server_port}")
        ok, trace = git_module.fetch_git_clone(source, target)

    assert ok, trace
    assert proxy.authorization == basic_auth
    assert (target / "SKILL.md").read_bytes() == (repo / "SKILL.md").read_bytes()
    assert "git-remote-https" in trace
    assert origin in trace
    trace_events = trace_file.read_text()
    assert any(
        "remote-https" in " ".join(event.get("argv", []))
        for event in map(json.loads, trace_events.splitlines())
        if event["event"] == "child_start"
    )
    for secret in (quote(password, safe=""), password, quote(username, safe=""), username):
        assert secret not in trace
        assert secret not in trace_events
        assert all(
            secret.encode() not in file.read_bytes()
            for file in (target / ".git").rglob("*")
            if file.is_file()
        )
    config = (target / ".git" / "config").read_text()
    assert f"url = {origin}" in config
    assert "credential" not in config and "insteadOf" not in config


def test_f7_https_rejects_a_certificate_for_another_hostname(
    pinned: None, tls_context: ssl.SSLContext
) -> None:
    with _serve(tls_context, tls=True) as server:
        text, error = git_module.fetch_url_text(
            f"https://other.example.com:{server.server_port}/ok.md"
        )
        assert text is None and "Hostname mismatch" in error
        assert server.requests == []


@pytest.mark.parametrize("code", [301, 302])
def test_f7_redirect_names_the_destination_without_following_it(
    code: int, pinned: None, tls_context: ssl.SSLContext
) -> None:
    with _serve(tls_context) as server:
        base = f"http://{_HOST}:{server.server_port}"
        assert git_module.fetch_url_text(f"{base}/{code}.md") == (
            None,
            f"redirected (HTTP {code}) to {base}/ok.md; add that URL directly",
        )
        assert server.requests == [("GET", f"/{code}.md", f"{_HOST}:{server.server_port}")]


def test_f7_missing_and_escaped_locations(pinned: None, tls_context: ssl.SSLContext) -> None:
    with _serve(tls_context) as server:
        base = f"http://{_HOST}:{server.server_port}"
        assert git_module.fetch_url_text(f"{base}/no-location.md") == (
            None,
            "redirected (HTTP 302) to another address; add that URL directly",
        )
        assert git_module.fetch_url_text(f"{base}/escaped.md") == (
            None,
            f"redirected (HTTP 302) to {base}/ok\\t.md\\x1b; add that URL directly",
        )


def test_add_url_on_loopback_r4_f7_r4c_r5a(
    bare_home: HomeEnv, pinned: None, tls_context: ssl.SSLContext, monkeypatch, capsys
) -> None:
    with _serve(tls_context) as server:
        url = f"http://{_HOST}:{server.server_port}/ok.md"
        args = ["add", url, "--json"]
        before = home_bytes(bare_home)
        with monkeypatch.context() as mp:
            mp.setattr(
                skillm, "check_download_host", lambda *_: pytest.fail("preview resolved host")
            )
            assert app_module.main([*args, "--dry-run"]) == 0
        preview = json.loads(capsys.readouterr().out)
        assert home_bytes(bare_home) == before
        assert server.requests == []
        assert app_module.main(args) == 0
        actual = json.loads(capsys.readouterr().out)
        entry = bare_home.library / library_module.url_slug(url)
        assert_add_pair(preview, actual, url, "url", entry)
        assert actual["skills"] == ["served"]
        assert (entry / "served" / "SKILL.md").read_bytes() == _BODY
        assert len(server.requests) == 1


@pytest.mark.parametrize(("path", "code"), [("ok.md", 0), ("302.md", 1)])
def test_r53c_add_redacts_credentials_in_https_output_and_logs(
    bare_home: HomeEnv,
    pinned: None,
    tls_context: ssl.SSLContext,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    *,
    path: str,
    code: int,
) -> None:
    password = "fixture-password%21"
    paths_module.append_action_log("install", "example", bare_home.home, "example")
    action_log = paths_module.get_paths().action_log
    with _serve(tls_context, tls=True) as server, caplog.at_level(logging.INFO):
        host = f"{_HOST}:{server.server_port}"
        url = f"https://alice:{password}@{host}/{path}"
        shown = f"https://***@{host}/{path}"
        args = ["add", url, "--json", "--verbose"]
        assert app_module.main([*args, "--dry-run"]) == 0
        preview = capsys.readouterr()
        assert app_module.main(args) == code
        actual = capsys.readouterr()

    text = preview.out + preview.err + actual.out + actual.err + caplog.text
    text += action_log.read_text()
    assert password not in text and "fixture-password!" not in text and "alice:" not in text
    assert json.loads(preview.out)["source"] == shown
    assert f"Downloading {shown}" in caplog.text
    if code == 0:
        assert json.loads(actual.out)["source"] == shown
    else:
        assert actual.out == ""
        message = last_stderr_object(actual.err)["error"]["message"]
        assert shown in message and f"https://***@{host}/ok.md" in message


def test_f7_add_url_exits_1_on_redirect_and_saves_nothing(
    bare_home: HomeEnv,
    pinned: None,
    tls_context: ssl.SSLContext,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with _serve(tls_context) as server:
        assert (
            actions_module.cmd_add(
                source=f"http://{_HOST}:{server.server_port}/redirect.md", force=False
            )
            == 1
        )
    assert "169.254.169.254" in capsys.readouterr().err
    assert not bare_home.library.exists()


def test_f7_real_fetch_refuses_a_loopback_server(tls_context: ssl.SSLContext) -> None:
    with _serve(tls_context) as server:
        text, error = git_module.fetch_url_text(f"http://127.0.0.1:{server.server_port}/ok.md")
        assert text is None and "not a public address" in error
        assert server.requests == []


@pytest.mark.parametrize(
    ("path", "message"),
    [
        ("missing.md", "HTTP 404"),
        ("invalid.md", "the file is not UTF-8 text"),
        ("oversize.md", "the file exceeds the 1 MiB download limit"),
        ("chunked.md", "the file exceeds the 1 MiB download limit"),
    ],
)
def test_f7_download_errors(
    path: str, message: str, pinned: None, tls_context: ssl.SSLContext
) -> None:
    with _serve(tls_context) as server:
        assert git_module.fetch_url_text(
            f"http://{_HOST}:{server.server_port}/{path}", timeout=1
        ) == (
            None,
            message,
        )


def test_f7_a_malformed_status_line_is_not_echoed_whole(
    pinned: None, tls_context: ssl.SSLContext
) -> None:
    with _serve(tls_context) as server:
        text, error = git_module.fetch_url_text(f"http://{_HOST}:{server.server_port}/garbage.md")
    assert text is None and error == "X" * 200 + "..."


def test_f7_exactly_one_mib_is_allowed(pinned: None, tls_context: ssl.SSLContext) -> None:
    with _serve(tls_context) as server:
        assert git_module.fetch_url_text(f"http://{_HOST}:{server.server_port}/exact.md") == (
            "x" * _LIMIT,
            "",
        )


def test_f7_skips_informational_replies(pinned: None, tls_context: ssl.SSLContext) -> None:
    with _serve(tls_context) as server:
        authority = f"{_HOST}:{server.server_port}"
        assert git_module.fetch_url_text(f"http://{authority}/hints.md") == (_BODY.decode(), "")
        assert server.requests == [("GET", "/hints.md", authority)]


@pytest.mark.parametrize("path", ["slow.md", "slow-hints.md"])
def test_f7_deadline_stops_a_trickling_response(
    path: str, pinned: None, tls_context: ssl.SSLContext
) -> None:
    with _serve(tls_context) as server:
        start = time.monotonic()
        assert git_module.fetch_url_text(
            f"http://{_HOST}:{server.server_port}/{path}", timeout=0.5
        ) == (None, "download timed out after 0.5 seconds")
        assert time.monotonic() - start < 1.5


def test_f7_ipv6_falls_back_to_the_next_checked_address(
    pinned: None, tls_context: ssl.SSLContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect = socket.socket.connect
    attempts: list[tuple] = []

    def connect_to_checked(sock: socket.socket, address: tuple) -> None:
        attempts.append(address)
        if address[0] == "::1":
            raise ConnectionRefusedError
        connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect_to_checked)
    loopback = "::ffff:127.0.0.1"
    monkeypatch.setattr(skillm, "check_download_host", lambda url: (["::1", loopback], ""))
    with _serve(tls_context, bind=loopback) as server:
        assert git_module.fetch_url_text(f"http://{_HOST}:{server.server_port}/ok.md") == (
            _BODY.decode(),
            "",
        )
        assert attempts == [("::1", server.server_port), (loopback, server.server_port)]


def test_f7_unresponsive_address_leaves_time_for_the_next_one(
    pinned: None, tls_context: ssl.SSLContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect = socket.socket.connect
    attempts: list[str] = []
    unreachable = "192.0.2.1"

    def connect_to_checked(sock: socket.socket, address: tuple[str, int]) -> None:
        attempts.append(address[0])
        if address[0] == unreachable:
            timeout = sock.gettimeout()
            assert timeout is not None
            time.sleep(timeout)
            raise TimeoutError
        assert address[0] == "127.0.0.1"
        connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect_to_checked)
    monkeypatch.setattr(skillm, "check_download_host", lambda url: ([unreachable, "127.0.0.1"], ""))
    with _serve(tls_context) as server:
        assert git_module.fetch_url_text(
            f"http://{_HOST}:{server.server_port}/ok.md", timeout=1
        ) == (
            _BODY.decode(),
            "",
        )
        assert attempts == [unreachable, "127.0.0.1"]


def test_f7_each_connect_attempt_waits_at_most_ten_seconds(
    pinned: None, tls_context: ssl.SSLContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect = socket.socket.connect
    timeouts: list[float | None] = []

    def connect_to_checked(sock: socket.socket, address: tuple[str, int]) -> None:
        timeouts.append(sock.gettimeout())
        if address[0] == "192.0.2.1":
            raise TimeoutError
        connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect_to_checked)
    monkeypatch.setattr(skillm, "check_download_host", lambda url: (["192.0.2.1", "127.0.0.1"], ""))
    with _serve(tls_context) as server:
        url = f"http://{_HOST}:{server.server_port}/ok.md"
        assert git_module.fetch_url_text(url) == (_BODY.decode(), "")
    assert timeouts == [10.0, 10.0]


@pytest.mark.parametrize(("scheme", "variable"), [("http", "HtTp_PrOxY"), ("https", "ALL_PROXY")])
def test_f7_proxy_routes_after_checking_the_origin(
    scheme: str,
    variable: str,
    tls_context: ssl.SSLContext,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    checked: list[str] = []

    def check(url: str) -> tuple[list[str], str]:
        checked.append(url)
        return ["93.184.216.34"], ""

    monkeypatch.setattr(skillm, "check_download_host", check)
    with _serve(tls_context) as proxy, caplog.at_level(logging.DEBUG):
        monkeypatch.setenv(variable, f"http://127.0.0.1:{proxy.server_port}")
        url = f"{scheme}://{_HOST}/ok.md"
        assert git_module.fetch_url_text(url) == (_BODY.decode(), "")
        assert checked == [url]
        if scheme == "https":
            assert proxy.requests[0][:2] == ("CONNECT", f"{_HOST}:443")
            assert proxy.requests[1:] == [("GET", "/ok.md", _HOST)]
        else:
            assert proxy.requests == [("GET", url, _HOST)]
    assert variable.lower() in caplog.text and "pinning does not apply" in caplog.text
    assert "127.0.0.1" not in caplog.text


def test_f7_proxy_receives_no_request_if_the_origin_is_refused(
    tls_context: ssl.SSLContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _serve(tls_context) as proxy:
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy.server_port}")
        assert git_module.fetch_url_text("http://127.0.0.1/ok.md") == (
            None,
            "127.0.0.1 resolves to 127.0.0.1, which is not a public address",
        )
        assert proxy.requests == []


def test_f7_no_proxy_uses_checked_address(
    pinned: None,
    tls_context: ssl.SSLContext,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with _serve(tls_context) as server, caplog.at_level(logging.DEBUG):
        monkeypatch.setenv("http_proxy", "http://unused.invalid:3128")
        monkeypatch.setenv("no_proxy", _HOST)
        assert git_module.fetch_url_text(f"http://{_HOST}:{server.server_port}/ok.md") == (
            _BODY.decode(),
            "",
        )
    assert "proxy" not in caplog.text


@pytest.mark.parametrize("proxy", ["https://proxy.invalid", "http://user:secret@proxy.invalid"])
def test_f7_unsupported_proxy_names_the_variable_without_its_value(
    proxy: str, pinned: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    with caplog.at_level(logging.DEBUG):
        text, error = git_module.fetch_url_text(f"https://{_HOST}/ok.md")
    assert text is None and "https_proxy" in error
    assert "https_proxy" in caplog.text and "pinning does not apply" in caplog.text
    assert "proxy.invalid" not in error + caplog.text and "secret" not in error + caplog.text


@pytest.mark.parametrize(
    ("proxy", "reason"),
    [
        ("https://proxy.invalid", "uses an unsupported proxy scheme"),
        ("http://user:fixture-pass@proxy.invalid", "supplies proxy credentials"),
    ],
)
def test_r53b_invalid_proxy_refusal_matches_add_preview_r4b(
    proxy: str, reason: str, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    def forbidden(*args: object) -> None:
        raise AssertionError("proxy refusal attempted DNS or a download")

    monkeypatch.setattr(skillm, "check_download_host", forbidden)
    monkeypatch.setattr(skillm, "fetch_url_text", forbidden)
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    before = home_bytes(bare_home)
    errors = []
    for mode in (["--dry-run"], []):
        assert app_module.main(["add", f"https://{_HOST}/ok.md", "--json", *mode]) == 1
        output = capsys.readouterr()
        assert output.out == ""
        assert "proxy.invalid" not in output.err and "fixture-pass" not in output.err
        errors.append(last_stderr_object(output.err)["error"])
    assert errors[0] == errors[1]
    assert errors[0]["kind"] == "operation_failed"
    assert f"https_proxy {reason}" in errors[0]["message"]
    assert home_bytes(bare_home) == before


def test_f7_download_without_external_tools_or_url_globbing(
    bare_home: HomeEnv,
    pinned: None,
    tls_context: ssl.SSLContext,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("PATH", str(bare_home.bin_dir))
    assert tools_module.find_tool("curl") is None
    with _serve(tls_context) as server, caplog.at_level(logging.DEBUG):
        path = "/[one].md?key=[two]"
        assert git_module.fetch_url_text(f"http://{_HOST}:{server.server_port}{path}") == (
            _BODY.decode(),
            "",
        )
        assert server.requests == [("GET", path, f"{_HOST}:{server.server_port}")]
    assert "proxy" not in caplog.text


def test_f7_unsupported_scheme_is_refused_before_resolving(pinned: None) -> None:
    assert git_module.fetch_url_text("file:///SKILL.md") == (
        None,
        "only http and https URLs can be downloaded",
    )
