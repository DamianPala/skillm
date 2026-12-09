import ipaddress
import os
import re
import socket
import subprocess
import threading
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlparse

from skillm.backend.fsutil import CopyError
from skillm.backend.tools import _kill, find_tool
from skillm.core.output import escape_controls, log


def repo_name_from_url(url: str) -> str:
    return url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")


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


def fetch_git_clone(url: str, target: Path) -> tuple[bool, str]:
    """Clone `url` with depth 1 into `target`. Returns (ok, error text).

    The clone never uses the local or file transport, never takes the caller's git
    configuration, runs no hooks and fetches no submodules (F8).
    """
    git = find_tool("git")  # never one in the current directory
    if git is None:
        return False, "git was not found in PATH"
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
            url,
            str(target),
        ],
        capture_output=True,
        text=True,
        env=_git_clone_env(),
        check=False,
    )
    return result.returncode == 0, result.stderr.strip()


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
        ip = ipaddress.ip_address(raw)
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global or ip.is_multicast:
            return [], f"{host} resolves to {raw}, which is not a public address"
        if raw not in addresses:
            addresses.append(raw)
    return addresses, ""


_STATUS_MARK = "SKILLM-STATUS"


def _curl_resolve_arg(url: str, addresses: list[str]) -> str:
    """`--resolve` value that pins curl to the addresses that passed the check."""
    parsed = urlparse(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    listed = ",".join(f"[{a}]" if ":" in a else a for a in addresses)
    return f"{parsed.hostname}:{port}:{listed}"


def _proxy_variables() -> list[str]:
    """Names of the proxy environment variables that are set (not their values)."""
    names = ("https_proxy", "http_proxy", "all_proxy")
    return [n for n in names if os.environ.get(n) or os.environ.get(n.upper())]


def fetch_url_text(url: str) -> tuple[str | None, str]:
    """Download a small text file over http or https. Returns (text, error text).

    A redirect is not followed: it fails and names where it led, so the owner can
    add that URL directly. The host must resolve to public addresses only, and
    curl is pinned to those (F7).
    """
    addresses, problem = check_download_host(url)
    if problem:
        return None, problem
    curl = find_tool("curl")  # never one in the current directory
    if curl is None:
        return None, "curl was not found in PATH"
    proxies = _proxy_variables()
    if proxies:
        log.debug(
            f"A proxy is set ({', '.join(proxies)}): the proxy resolves the host, "
            "so the address check and pinning do not apply to this download"
        )
    result = subprocess.run(
        [curl, "-q", "--globoff", "-sS", "--proto", "=http,https"]
        + ["--max-redirs", "0"]
        + ["--max-time", "60", "--max-filesize", "1048576"]
        + (["--resolve", _curl_resolve_arg(url, addresses)] if addresses else [])
        + ["-w", f"%{{stderr}}\n{_STATUS_MARK} %{{http_code}} %{{redirect_url}}\n"]
        + ["--url", url],
        capture_output=True,
        check=False,
    )
    err_lines = result.stderr.decode("utf-8", errors="replace").splitlines()
    status = [ln for ln in err_lines if ln.startswith(_STATUS_MARK)]
    if result.returncode != 0 or not status:
        text = " ".join(ln for ln in err_lines if ln and ln not in status)
        return None, escape_controls(text.strip() or "curl failed")
    _, code, location = ([*status[-1].split(" ", 2), ""])[:3]
    if code.startswith("3"):
        where = escape_controls(location.strip()) or "another address"
        return None, f"redirected (HTTP {code}) to {where}; add that URL directly"
    if not code.startswith("2"):
        return None, f"HTTP {code}"
    try:
        return result.stdout.decode("utf-8"), ""
    except UnicodeDecodeError:
        return None, "the file is not UTF-8 text"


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
