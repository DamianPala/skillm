import json
import secrets
import socket
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs
from urllib.parse import urlsplit

from skillm.backend.migration import _refuse_unsafe_managed_folders
from skillm.backend.migration import migrate_old_layout
from skillm.backend.scan.rule import scanned_text
from skillm.backend.usage.progress import stderr_progress_sink
from skillm.core.errors import EXIT_FAILURE
from skillm.core.errors import EXIT_OK
from skillm.core.output import log
from skillm.dashboard.app import DashboardApp
from skillm.dashboard.app import PROGRESS_REVIEW
from skillm.dashboard.changes import ChangeResult
from skillm.dashboard.changes import DASHBOARD_BODY_MAX
from skillm.dashboard.changes import DASHBOARD_FORCE_SECONDS
from skillm.dashboard.changes import DASHBOARD_JSON_CSP
from skillm.dashboard.changes import DASHBOARD_MAX_CONNECTIONS
from skillm.dashboard.changes import DASHBOARD_REQUEST_SECONDS
from skillm.dashboard.changes import DASHBOARD_TOKEN_HEADER
from skillm.dashboard.changes import ST_BUSY
from skillm.dashboard.changes import ST_DONE
from skillm.dashboard.changes import _TEXT_ID_RE
from skillm.dashboard.changes import parse_change_request
from skillm.dashboard.changes import skill_text
from skillm.dashboard.page import DASHBOARD_BOUNCE
from skillm.dashboard.page import DASHBOARD_PAGE
from skillm.dashboard.skills_tab import parse_reinstall_request


# The server (R23, R23b)


class DashboardServer(ThreadingHTTPServer):
    """The page's HTTP server on 127.0.0.1 and a free port, with its secret token."""

    daemon_threads = True

    def __init__(self, app: DashboardApp, token: str) -> None:
        super().__init__(("127.0.0.1", 0), _DashboardHandler)
        self.app = app
        self.token = token
        self.host_header = f"127.0.0.1:{self.server_address[1]}"
        self._slots = threading.BoundedSemaphore(DASHBOARD_MAX_CONNECTIONS)

    def process_request(self, request: Any, client_address: Any) -> None:
        """A connection over the cap is closed before a thread is made for it."""
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def address(self) -> str:
        return f"http://{self.host_header}/?token={self.token}"


class _DashboardHandler(BaseHTTPRequestHandler):
    """Every request needs the token and the printed Host (403 otherwise); a change is
    a POST with the token in a header and a JSON body of bounded size (R23)."""

    server: DashboardServer
    timeout = 30  # seconds a client may stall, so a slow one cannot hold a thread
    server_version = "skillm-dashboard"
    sys_version = ""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """No access log: a request line holds the token."""

    def handle_one_request(self) -> None:
        """The headers and the body must arrive within DASHBOARD_REQUEST_SECONDS in
        all, not only without a pause: a client that drips bytes is cut off."""
        self._reading = threading.Timer(DASHBOARD_REQUEST_SECONDS, self._give_up)
        self._reading.daemon = True
        self._reading.start()
        try:
            super().handle_one_request()
        except OSError:  # a client that left, or one that was cut off at the deadline
            self.close_connection = True
        finally:
            self._reading.cancel()

    def _give_up(self) -> None:
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            return

    def _request_read(self) -> None:
        """The request has been read: its deadline no longer applies."""
        self._reading.cancel()

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._dispatch("OPTIONS")

    def _routes(self) -> dict[tuple[str, str], Callable[[Any], None]]:
        return {
            ("GET", "/"): self._page,
            ("GET", "/api/data"): self._data,
            ("GET", "/api/summary"): self._summary,
            ("GET", "/api/skill-text"): self._skill_text,
            ("GET", "/api/skills"): self._skills,
            ("GET", "/api/health"): self._health,
            ("GET", "/api/progress"): self._progress,
            ("GET", "/api/listing"): self._listing,
            ("POST", "/api/change"): self._post_change,
            ("POST", "/api/confirm"): self._post_confirm,
            ("POST", "/api/leftover"): self._post_leftover,
            ("POST", "/api/reinstall"): self._post_reinstall,
            ("POST", "/api/uninstall"): self._post_uninstall,
            ("POST", "/api/note"): self._post_note,
            ("POST", "/api/done"): self._post_done,
        }

    def _dispatch(self, method: str) -> None:
        try:
            parts = urlsplit(self.path)
            if method != "POST":
                self._request_read()
            if not self._allowed(method, parts):
                if self._is_bare_reload(method, parts):
                    self._send_bounce()
                else:
                    self._json(403, {"error": "forbidden"})
                return
            routes = self._routes()
            handler = routes.get((method, parts.path))
            if handler is None:
                known = any(path == parts.path for _, path in routes)
                self._json(405 if known else 404, {"error": "no such request"})
                return
            handler(parts)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return
        except Exception:  # noqa: BLE001 - one bad request must not stop the server
            log.exception("dashboard: a request failed")
            try:
                self._json(500, {"error": "internal error"})
            except OSError:
                return

    def _allowed(self, method: str, parts: Any) -> bool:
        """R23: the Host header is the printed address and the token is right. A
        change needs the token in a header; a page or data read may carry it in the
        address. A browser's request from another origin is refused."""
        if self.headers.get("Host") != self.server.host_header:
            return False
        supplied = self._supplied_token(method, parts)
        if supplied is None:
            return False
        if not secrets.compare_digest(supplied.encode(), self.server.token.encode()):
            return False
        origin = self.headers.get("Origin")
        return origin is None or origin == f"http://{self.server.host_header}"

    def _supplied_token(self, method: str, parts: Any) -> str | None:
        supplied = self.headers.get(DASHBOARD_TOKEN_HEADER)
        if supplied is None and method == "GET":
            supplied = (parse_qs(parts.query).get("token") or [None])[0]
        return supplied

    def _is_bare_reload(self, method: str, parts: Any) -> bool:
        """A tab reloaded after the page took the token out of its address: the page
        itself, with the right Host and no token at all."""
        return (
            method == "GET"
            and parts.path == "/"
            and self.headers.get("Host") == self.server.host_header
            and self._supplied_token(method, parts) is None
        )

    def _send_bounce(self) -> None:
        """Status 403 as R23 says, with a body that sends the tab back with the token it
        kept in `sessionStorage` (it never reaches the server any other way)."""
        nonce = secrets.token_urlsafe(16)
        page = DASHBOARD_BOUNCE.replace("__NONCE__", nonce).encode("utf-8")
        csp = f"default-src 'none'; script-src 'nonce-{nonce}'; frame-ancestors 'none'"
        self._send(403, page, "text/html; charset=utf-8", csp)

    # Responses

    def _send(self, status: int, body: bytes, kind: str, csp: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", csp)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, data: object) -> None:
        body = json.dumps(data, ensure_ascii=True).encode("ascii")
        self._send(status, body, "application/json; charset=utf-8", DASHBOARD_JSON_CSP)

    def _read_json(self) -> dict[str, Any] | None:
        """The request's JSON object, or None after an error response was sent."""
        kind = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        length = self.headers.get("Content-Length", "")
        if kind != "application/json":
            self._json(415, {"error": "a change is posted as application/json"})
        elif not (length.isascii() and length.isdigit()):
            self._json(411, {"error": "a change needs a Content-Length"})
        elif int(length) > DASHBOARD_BODY_MAX:
            self._json(
                413, {"error": f"a request body is at most {DASHBOARD_BODY_MAX} bytes"}
            )
        else:
            try:
                raw = self.rfile.read(int(length))
                self._request_read()
                body = json.loads(raw)
            except ValueError:
                body = None
            if isinstance(body, dict):
                return body
            self._json(400, {"error": "the body must be a JSON object"})
        return None

    # Routes

    def _page(self, parts: Any) -> None:
        nonce = secrets.token_urlsafe(16)
        page = DASHBOARD_PAGE.replace("__NONCE__", nonce).encode("utf-8")
        csp = (
            "default-src 'none'; "
            f"script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            "connect-src 'self'; base-uri 'none'; form-action 'none'; "
            "frame-ancestors 'none'"
        )
        self._send(200, page, "text/html; charset=utf-8", csp)

    def _data(self, parts: Any) -> None:
        self._json(200, self.server.app.load())

    def _summary(self, parts: Any) -> None:
        self._json(200, self.server.app.summary())

    def _skills(self, parts: Any) -> None:
        self._json(200, self.server.app.skills())

    def _health(self, parts: Any) -> None:
        self._json(200, self.server.app.health())

    def _listing(self, parts: Any) -> None:
        self._json(200, self.server.app.refresh_listing())

    def _progress(self, parts: Any) -> None:
        task = (parse_qs(parts.query).get("task") or [PROGRESS_REVIEW])[0]
        document = self.server.app.progress_of(task)
        if document is None:
            self._json(404, {"error": "no such tab"})
            return
        self._json(200, document)

    def _skill_text(self, parts: Any) -> None:
        query = parse_qs(parts.query)
        named = (query.get("result") or [None])[0]
        if named is not None:  # a result that waits: the text its scan read (R24e)
            text = scanned_text(named) if _TEXT_ID_RE.match(named) else None
            problem = (
                "" if text is not None else "no scanned text is kept for that result"
            )
        else:
            name = (query.get("name") or [""])[0]
            folder = (query.get("folder") or [""])[0]
            text, problem = skill_text(name, folder)
        self._json(200 if text is not None else 404, {"text": text, "problem": problem})

    def _answer(self, result: ChangeResult) -> None:
        self._json(409 if result.status == ST_BUSY else 200, result.as_dict())

    def _post_change(self, parts: Any) -> None:
        body = self._read_json()
        if body is None:
            return
        request = parse_change_request(body)
        if isinstance(request, str):
            self._json(400, {"error": request})
            return
        self._answer(self.server.app.change(request))

    def _post_confirm(self, parts: Any) -> None:
        body = self._read_json()
        if body is None:
            return
        request = parse_change_request(body)
        if isinstance(request, str):
            self._json(400, {"error": request})
        elif request.result_id is None:
            self._json(400, {"error": "a confirmation names the result it confirms"})
        else:
            self._answer(self.server.app.change(request))

    def _post_leftover(self, parts: Any) -> None:
        body = self._read_json()
        if body is None:
            return
        name, folder = body.get("name"), body.get("folder")
        if not (isinstance(name, str) and isinstance(folder, str)):
            self._json(400, {"error": "'name' and 'folder' are needed"})
            return
        self._answer(self.server.app.leftover(name, folder))

    def _post_reinstall(self, parts: Any) -> None:
        body = self._read_json()
        if body is None:
            return
        request = parse_reinstall_request(body)
        if isinstance(request, str):
            self._json(400, {"error": request})
            return
        self._answer(self.server.app.reinstall(request))

    def _post_uninstall(self, parts: Any) -> None:
        body = self._read_json()
        if body is None:
            return
        name, folder = body.get("name"), body.get("folder")
        if not (isinstance(name, str) and isinstance(folder, str)):
            self._json(400, {"error": "'name' and 'folder' are needed"})
            return
        self._answer(self.server.app.uninstall_link(name, folder))

    def _post_note(self, parts: Any) -> None:
        body = self._read_json()
        if body is None:
            return
        name, text = body.get("name"), body.get("text")
        if not (isinstance(name, str) and isinstance(text, str)):
            self._json(400, {"error": "'name' and 'text' are needed"})
            return
        self._answer(self.server.app.note(name, text))

    def _post_done(self, parts: Any) -> None:
        body = self._read_json()
        if body is None:
            return
        self.server.app.begin_stop()
        self._json(200, {"status": ST_DONE, "message": "the dashboard has stopped"})
        threading.Thread(target=self.server.shutdown, daemon=True).start()


def _wait_for_the_change(app: DashboardApp) -> int:
    """Ctrl+C: wait for the change or write that is running, then stop (R23). Another
    Ctrl+C only says it is still waiting; once DASHBOARD_FORCE_SECONDS have passed a
    third one gives up with exit 1."""
    first = time.monotonic()
    presses = 1
    said = False
    while True:
        try:
            if app.begin_stop(timeout=0.2):
                return EXIT_OK
            if not said:
                said = True
                print(
                    "skillm dashboard: waiting for the change that is running to end",
                    file=sys.stderr,
                    flush=True,
                )
        except KeyboardInterrupt:
            presses += 1
            left = DASHBOARD_FORCE_SECONDS - (time.monotonic() - first)
            if presses >= 3 and left <= 0:
                print(
                    "skillm dashboard: gave up waiting; the change may be unfinished",
                    file=sys.stderr,
                    flush=True,
                )
                return EXIT_FAILURE
            print(
                "skillm dashboard: still waiting for the change that is running; "
                f"Ctrl+C forces an exit after {max(left, 0):.0f} more seconds",
                file=sys.stderr,
                flush=True,
            )


def serve_dashboard(eu: bool = False, use_cache: bool = True) -> int:
    """`skillm dashboard`: serve the page until Done or Ctrl+C, then exit 0 (R23). With
    `eu` the page's model scans go to OpenRouter's EU endpoint (R10e); without
    `use_cache` every session file is read again (R45)."""
    if _refuse_unsafe_managed_folders() or migrate_old_layout():
        return EXIT_FAILURE
    app = DashboardApp(eu=eu, use_cache=use_cache, progress_sink=stderr_progress_sink())
    server = DashboardServer(app, secrets.token_urlsafe(32))
    print(f"skillm dashboard: {server.address()}", flush=True)
    print("Press Done in the page, or Ctrl+C, to stop.", file=sys.stderr, flush=True)
    code = EXIT_OK
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        code = _wait_for_the_change(app)
    finally:
        server.server_close()
    return code
