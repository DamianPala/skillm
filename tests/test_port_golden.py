"""Golden pins for the package port: what the unit tests leave open, seen from the
command line only (R19c, R20, R23, R23b, R49, O2c, F2b, F3, D5 to D8 of the CLI standard).

These tests run the child process of `HomeEnv.argv` and compare what a user or an agent can see
with files under `tests/golden/`. They import nothing from skillm.

What is pinned:

1. `schema`: the index and the detail of every command, as parsed JSON.
2. A contract matrix of failing and edge calls in three stream setups (pipes; `--json`;
   stderr on a pty): exit code, stdout, and the stderr shape (its form, the lines
   before the error, `kind`, `hint`, `next`). Usage-error messages are recorded separately in
   `usage_messages.json`.
3. `path` of folders that are long or hold a space, `:rocket:`, `[bold]` or a non-ASCII
   letter: stdout is exactly the folder and a newline, in a pipe and on a pty.
4. The text view on a pty of `list`, `list --installed`, `info`, `doctor`, `install
   --dry-run` and `schema`.
5. The sha256 of the served dashboard page and of the 403 bounce page, with the nonce
   written as `<nonce>`.
6. The root help and the help of every command, as text.

Paths are written as `<home>` and `<scratch>`; ISO times and git commit ids are masked.

Regenerate the goldens after a change that is meant to alter them:

    SKILLM_GOLDEN_UPDATE=1 uv run --no-project --with pytest pytest -q tests/test_port_golden.py

Without the variable the tests only compare. A partial run (`-k`) updates only the
entries it runs. Help content checks use fixed expectations.
"""

import difflib
import hashlib
import http.client
import json
import os
import pty
import re
import shlex
import signal
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from conftest import HomeEnv, write_skill
from textrun import run_text

UPDATE = os.environ.get("SKILLM_GOLDEN_UPDATE") == "1"
GOLDEN = Path(__file__).resolve().parent / "golden"

SETUPS = ("pipes", "json", "pty")
USAGE_MESSAGE = "<usage-message>"
TOKEN_HEADER = "X-Skillm-Token"

# Every parser command; the index of `schema` lists all but `schema` itself.
ALL_COMMANDS = (
    "path",
    "list",
    "info",
    "install",
    "confirm",
    "uninstall",
    "shelve",
    "unshelve",
    "add",
    "remove",
    "update",
    "apply",
    "doctor",
    "schema",
    "dashboard",
)
SCHEMA_COMMANDS = tuple(name for name in ALL_COMMANDS if name != "schema")

ISO_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:\d{2}|Z)?")
GIT_ID = re.compile(r"\b[0-9a-f]{40}\b")


# --- Golden files ---


def _canon(data: Any) -> str:
    return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _compare(name: str, expected: str, actual: str) -> None:
    if expected == actual:
        return
    diff = difflib.unified_diff(
        expected.splitlines(),
        actual.splitlines(),
        f"golden/{name}",
        "actual",
        lineterm="",
        n=2,
    )
    lines = list(diff)
    shown = "\n".join(lines[:60])
    more = f"\n... {len(lines) - 60} more diff lines" if len(lines) > 60 else ""
    pytest.fail(
        f"{name} differs from its golden (SKILLM_GOLDEN_UPDATE=1 re-records):\n{shown}{more}"
    )


def check_text(name: str, actual: str) -> None:
    """Compare `actual` with the golden file `name`, or write it in update mode."""
    path = GOLDEN / name
    if UPDATE:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(actual, encoding="utf-8")
        return
    if not path.is_file():
        pytest.fail(f"golden/{name} is missing (SKILLM_GOLDEN_UPDATE=1 records it)")
    _compare(name, path.read_text(encoding="utf-8"), actual)


def check_json(name: str, data: Any) -> None:
    check_text(name, _canon(data))


def check_entry(name: str, key: str, data: dict[str, Any]) -> None:
    """One key of the JSON object in golden file `name`; an empty `data` means absent."""
    path = GOLDEN / name
    stored: dict[str, Any] = {}
    if path.is_file():
        stored = json.loads(path.read_text(encoding="utf-8"))
    if UPDATE:
        if data:
            stored[key] = data
        else:
            stored.pop(key, None)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_canon(stored), encoding="utf-8")
        return
    if not path.is_file() and data:
        pytest.fail(f"golden/{name} is missing (SKILLM_GOLDEN_UPDATE=1 records it)")
    _compare(f"{name}[{key}]", _canon(stored.get(key, {})), _canon(data))


# --- Running the CLI ---


def normalise(env: HomeEnv, text: str) -> str:
    """Make a recorded text independent of the temp folder, the clock and git."""
    for folder, mark in ((env.home, "<home>"), (env.scratch, "<scratch>")):
        for form in {str(folder), str(folder.resolve())}:
            text = text.replace(form, mark)
    return GIT_ID.sub("<git-id>", ISO_TIME.sub("<time>", text))


def cli_env(env: HomeEnv) -> dict[str, str]:
    """The fake home's environment with a fixed width and no colour for help text."""
    child = dict(env.env, COLUMNS="80", LINES="24", NO_COLOR="1")
    for var in ("FORCE_COLOR", "PYTHON_COLORS"):
        child.pop(var, None)
    return child


def run_cli(env: HomeEnv, args: list[str], *, stderr_tty: bool = False) -> tuple[int, bytes, str]:
    """(exit code, stdout bytes, stderr text) of one call; stdout is always a pipe."""
    if not stderr_tty:
        done = subprocess.run(
            env.argv(*args),
            env=cli_env(env),
            cwd=env.home,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )
        return done.returncode, done.stdout, done.stderr.decode("utf-8", "replace")
    master, slave = pty.openpty()
    chunks: list[bytes] = []

    def drain() -> None:
        try:
            while data := os.read(master, 65536):
                chunks.append(data)
        except OSError:  # EIO: the child closed the terminal
            pass

    try:
        proc = subprocess.Popen(
            env.argv(*args),
            env=cli_env(env),
            cwd=env.home,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=slave,
        )
    finally:
        os.close(slave)
    reader = threading.Thread(target=drain)
    reader.start()
    out, _ = proc.communicate()
    reader.join()
    os.close(master)
    err = b"".join(chunks).decode("utf-8", "replace").replace("\r\n", "\n")
    return proc.returncode, out, err


# --- The shape of stderr ---


def _human_error(lines: list[str]) -> dict[str, Any]:
    """The terminal form: `Error: ...`, an optional hint line, an optional `Next:` line."""
    error: dict[str, Any] = {"message": lines[0].removeprefix("Error: ")}
    for line in lines[1:]:
        if line.startswith("Next: "):
            error["next"] = shlex.split(line.removeprefix("Next: "))
        else:
            error["hint"] = line
    return error


def _is_usage_error(error: dict[str, Any]) -> bool:
    hint = str(error.get("hint", ""))
    return (
        error.get("kind", "invalid_input") == "invalid_input"
        and hint.startswith("Run `skillm")
        and hint.endswith("--help` for the accepted form")
    )


def stderr_shape(text: str) -> tuple[dict[str, Any], str | None]:
    """The shape of a stderr text, and the usage-error message taken out of it.

    `form` is `empty`, `object` (the F3 JSON object is the last line), `human` (the
    terminal's `Error:` block) or `text` (anything else, such as `ERROR:` log lines).
    """
    if not text:
        return {"form": "empty", "lines": 0}, None
    lines = text.removesuffix("\n").split("\n")
    shape: dict[str, Any] = {"lines": len(lines)}
    error: dict[str, Any] | None = None
    try:
        last = json.loads(lines[-1])
    except ValueError:
        last = None
    if isinstance(last, dict) and isinstance(last.get("error"), dict):
        shape.update(form="object", before=lines[:-1])
        error = dict(last["error"])
    else:
        starts = [i for i, line in enumerate(lines) if line.startswith("Error: ")]
        if starts and all(not line.startswith("Error: ") for line in lines[starts[-1] + 1 :]):
            shape.update(form="human", before=lines[: starts[-1]])
            error = _human_error(lines[starts[-1] :])
        else:
            shape.update(form="text", text=lines)
    if error is None:
        return shape, None
    message = None
    if _is_usage_error(error):
        message = str(error["message"])
        error["message"] = USAGE_MESSAGE
    shape["error"] = error
    return shape, message


# --- The contract matrix ---


@dataclass(frozen=True)
class Case:
    id: str
    args: tuple[str, ...]
    prep: Callable[[HomeEnv], None] | None = None
    help_key: str | None = None  # stdout is that help text: recorded as a marker


def _broken_link(env: HomeEnv) -> None:
    skills = env.home / ".claude" / "skills"
    skills.mkdir(parents=True)
    (skills / "ghost").symlink_to(env.home / "nowhere")


CASES = (
    Case("unknown-command", ("nope",)),
    Case("unknown-flag", ("list", "--bogus")),
    Case("query-after-double-dash", ("list", "--", "--json")),
    Case("abbreviated-flag", ("list", "--inst")),
    Case("abbreviated-flags-two", ("list", "--inst", "--js")),
    Case("flag-of-another-command", ("list", "--installed", "--project")),
    Case("missing-argument", ("install",)),
    Case("missing-argument-path", ("path",)),
    Case("missing-argument-info", ("info",)),
    Case("missing-argument-apply", ("apply",)),
    Case("missing-argument-add", ("add",)),
    Case("missing-required-flag", ("shelve", "alpha")),
    Case("missing-flag-value", ("list", "--skills-dir")),
    Case("missing-agent-value", ("install", "--agent")),
    Case("bad-agent", ("install", "alpha", "--agent", "zzz")),
    Case("bad-confirm-id", ("install", "--confirm=nosuch", "alpha")),
    Case("unknown-dashboard-flag", ("dashboard", "--bogus")),
    Case("schema-unknown", ("schema", "nope")),
    Case("schema-of-schema", ("schema", "schema")),
    Case("schema-two-words", ("schema", "list", "extra")),
    Case("path-unknown", ("path", "nope")),
    Case("path-unknown-repo", ("path", "alpha", "--from", "nosuch")),
    Case("path-library-not-installed", ("path", "delta")),
    Case("path-ok", ("path", "alpha")),
    Case("info-unknown", ("info", "nosuch")),
    Case("install-unknown", ("install", "nosuch")),
    Case("install-library-without-yes", ("install", "delta", "--from", "lib")),
    Case("install-dry-run", ("install", "alpha", "--dry-run")),
    Case("uninstall-not-installed", ("uninstall", "alpha")),
    Case("shelve-unknown", ("shelve", "nosuch", "--shelf", "topic")),
    Case("unshelve-unknown", ("unshelve", "nosuch")),
    Case("confirm-own-skill", ("confirm", "alpha")),
    Case("update-unknown", ("update", "nosuch")),
    Case("apply-missing-file", ("apply", "{home}/nowhere.json")),
    Case("add-not-a-folder", ("add", "{home}/nowhere")),
    Case("add-dry-run", ("add", "x", "--dry-run")),
    Case("remove-unknown", ("remove", "nosuch")),
    Case("remove-dry-run", ("remove", "lib", "--dry-run")),
    Case("doctor-clean", ("doctor",)),
    Case("doctor-problem", ("doctor",), prep=_broken_link),
    Case("skills-dir-missing-folder", ("--skills-dir", "{home}/nowhere", "path", "alpha")),
    Case("verbose-list", ("-v", "list", "alpha")),
    Case("yes-on-a-read-only-command", ("--yes", "info", "alpha")),
    Case("bare", (), help_key="root"),
    Case("help", ("--help",), help_key="root"),
    Case("version", ("--version",)),
    Case("version-short", ("-V",)),
)

_RESULTS: dict[str, tuple[dict[str, Any], dict[str, str]]] = {}


def _run_setup(env: HomeEnv, case: Case, setup: str) -> tuple[dict[str, Any], str | None]:
    args = [a.replace("{home}", str(env.home)) for a in case.args]
    if setup == "json":
        args = ["--json", *args]
    code, out, err = run_cli(env, args, stderr_tty=setup == "pty")
    stdout = normalise(env, out.decode("utf-8", "backslashreplace"))
    if case.help_key is not None:
        _, help_out, _ = run_cli(env, ["--help"])
        if out == help_out:
            stdout = f"<help:{case.help_key}>"
    shape, message = stderr_shape(normalise(env, err))
    return {"exit": code, "stdout": stdout, "stderr": shape}, message


def run_case(env: HomeEnv, case: Case) -> tuple[dict[str, Any], dict[str, str]]:
    """The recorded result of a case per stream setup, and its usage-error messages."""
    if case.id not in _RESULTS:
        if case.prep is not None:
            case.prep(env)
        result: dict[str, Any] = {}
        messages: dict[str, str] = {}
        for setup in SETUPS:
            result[setup], message = _run_setup(env, case, setup)
            if message is not None:
                messages[setup] = normalise(env, message)
        _RESULTS[case.id] = (result, messages)
    return _RESULTS[case.id]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_the_contract_matrix(case: Case, spec_home: HomeEnv) -> None:
    result, _ = run_case(spec_home, case)
    check_entry("contract.json", case.id, result)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_the_usage_error_messages(case: Case, spec_home: HomeEnv) -> None:
    _, messages = run_case(spec_home, case)
    check_entry("usage_messages.json", case.id, messages)


def test_the_goldens_hold_no_case_that_is_gone() -> None:
    if UPDATE:
        pytest.skip("recording")
    ids = {case.id for case in CASES}
    for name in ("contract.json", "usage_messages.json"):
        stored = json.loads((GOLDEN / name).read_text(encoding="utf-8"))
        assert set(stored) <= ids, f"{name} has entries of removed cases"
    assert set(json.loads((GOLDEN / "contract.json").read_text())) == ids


def test_a_usage_error_is_exit_2_with_hint_and_next_in_every_setup(
    spec_home: HomeEnv,
) -> None:
    """F1, F3: kind, exit code, hint and next of a parser error stay one contract."""
    case = next(c for c in CASES if c.id == "missing-argument")
    result, messages = run_case(spec_home, case)
    assert set(messages) == set(SETUPS)
    for setup in SETUPS:
        run = result[setup]
        assert run["exit"] == 2 and run["stdout"] == ""
        error = run["stderr"]["error"]
        if run["stderr"]["form"] == "object":  # the terminal form names no kind
            assert error["kind"] == "invalid_input"
        assert error["hint"] == "Run `skillm install --help` for the accepted form"
        assert error["next"] == ["skillm", "install", "--help"]
    assert result["pty"]["stderr"]["form"] == "human"
    assert result["pipes"]["stderr"]["form"] == result["json"]["stderr"]["form"] == "object"
    assert result["pipes"]["stderr"]["lines"] == 1


def test_f2b_emits_json_when_stdout_defaults_to_json(spec_home: HomeEnv) -> None:
    """F2b: selected stdout format requires a structured error on a terminal stderr."""
    code, out, err = run_cli(spec_home, ["info", "nope"], stderr_tty=True)
    assert code != 0 and out == b""
    lines = [line for line in err.splitlines() if line.strip()]
    assert json.loads(lines[-1])["error"]["kind"] == "not_found"

    code, out, err = run_cli(spec_home, ["path", "nope"], stderr_tty=True)
    assert code != 0 and out == b""
    assert err.startswith("Error: ")


# --- Schema ---


def _schema(env: HomeEnv, *path: str) -> Any:
    code, out, err = run_cli(env, ["schema", *path])
    assert code == 0 and err == "", err
    return json.loads(out)


def test_the_schema_index(spec_home: HomeEnv) -> None:
    index = _schema(spec_home)
    assert [c["name"] for c in index["commands"]] == sorted(SCHEMA_COMMANDS)
    check_json("schema/index.json", index)


@pytest.mark.parametrize("name", SCHEMA_COMMANDS)
def test_the_schema_detail_of_every_command(name: str, spec_home: HomeEnv) -> None:
    check_json(f"schema/{name}.json", _schema(spec_home, name))


# --- path: one line, whatever the folder ---

LONG_REPO = "R" * 200
LONG_SKILL = "q" * 150
PATH_FOLDERS = {
    "long": (LONG_REPO, LONG_SKILL),
    "space": ("own", "a skill with spaces"),
    "emoji-code": ("own", "x:rocket:y"),
    "markup": ("own", "[bold]z[/bold]"),
    "non-ascii": ("own", "café żółć"),
    "all-at-once": ("repo :rocket: [bold]", "é :rocket: [bold] ok"),
}


@pytest.mark.parametrize("key", PATH_FOLDERS)
def test_path_prints_the_folder_and_a_newline_and_nothing_else(
    key: str, spec_home: HomeEnv
) -> None:
    """R20, R19: a pipe and a pty both get `<path>\\n`, byte for byte."""
    repo, folder_name = PATH_FOLDERS[key]
    folder = write_skill(spec_home.sources / repo / folder_name, f"p-{key}", "path case")
    if key == "long":
        assert len(str(folder)) > 300
    expected = f"{folder}\n"
    piped = spec_home.run("path", f"p-{key}")
    assert (piped.returncode, piped.stdout, piped.stderr) == (0, expected, "")
    tty = run_text(spec_home, "path", f"p-{key}")
    assert (tty.returncode, tty.stdout, tty.stderr) == (0, expected, "")
    as_json = spec_home.run("--json", "path", f"p-{key}").stdout
    assert as_json.isascii()  # results are written with ensure_ascii=True
    assert json.loads(as_json)["path"] == str(folder)


# --- The text view on a pty ---

PTY_TEXT = (
    # (state, file name, argv, exit code)
    ("fresh", "list", ("list",), 0),
    ("fresh", "list-installed", ("list", "--installed"), 0),
    ("fresh", "info-alpha", ("info", "alpha"), 0),
    ("fresh", "info-delta", ("info", "delta"), 0),
    ("fresh", "doctor", ("doctor",), 0),
    ("fresh", "install-alpha-dry-run", ("install", "alpha", "--dry-run"), 0),
    ("fresh", "schema", ("schema",), 0),
    ("fresh", "schema-path", ("schema", "path"), 0),
    ("installed", "list", ("list",), 0),
    ("installed", "list-installed", ("list", "--installed"), 0),
    ("installed", "info-alpha", ("info", "alpha"), 0),
    ("installed", "doctor", ("doctor",), 0),
    ("installed", "install-alpha-dry-run", ("install", "alpha", "--dry-run"), 0),
    ("broken-link", "doctor", ("doctor",), 1),
)


def _state(env: HomeEnv, state: str) -> None:
    if state == "installed":
        done = env.run("install", "alpha")
        assert done.returncode == 0, done.stderr
    elif state == "broken-link":
        _broken_link(env)


@pytest.mark.parametrize(
    ("state", "name", "args", "code"),
    [pytest.param(*row, id=f"{row[0]}-{row[1]}") for row in PTY_TEXT],
)
def test_the_text_view_on_a_pty(
    state: str, name: str, args: tuple[str, ...], code: int, spec_home: HomeEnv
) -> None:
    """O2c: at a terminal a result is text (`schema` is indented JSON)."""
    _state(spec_home, state)
    done = run_text(spec_home, *args)
    assert done.returncode == code
    assert bool(done.stderr) == bool(code)
    check_text(f"pty/{state}-{name}.txt", normalise(spec_home, done.stdout))


# --- The dashboard page ---


def _serve_dashboard(env: HomeEnv) -> tuple[subprocess.Popen[str], int, str]:
    proc = subprocess.Popen(
        env.argv("dashboard"),
        env=cli_env(env),
        cwd=env.home,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        # A test run started in the background inherits an ignored SIGINT.
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
    )
    watchdog = threading.Timer(90, proc.kill)
    watchdog.start()
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
    finally:
        watchdog.cancel()
    match = re.match(r"skillm dashboard: http://127\.0\.0\.1:(\d+)/\?token=(\S+)$", line)
    assert match, line
    return proc, int(match.group(1)), match.group(2)


def _fetch(port: int, target: str) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        conn.request("GET", target)
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        conn.close()


def _page_record(fetched: tuple[int, dict[str, str], bytes]) -> dict[str, Any]:
    status, headers, body = fetched
    csp = headers["Content-Security-Policy"]
    found = re.search(r"'nonce-([^']+)'", csp)
    assert found, csp
    nonce = found.group(1)
    assert body.count(nonce.encode()) >= 1
    flat = body.replace(nonce.encode(), b"<nonce>")
    return {
        "status": status,
        "content_type": headers["Content-Type"],
        "csp": csp.replace(nonce, "<nonce>"),
        "bytes": len(flat),
        "sha256": hashlib.sha256(flat).hexdigest(),
    }


def test_the_served_page_and_the_bounce_page_keep_their_bytes(
    bare_home: HomeEnv,
) -> None:
    """R23, R23b: the page behind the token and the 403 page of a reload without it."""
    proc, port, token = _serve_dashboard(bare_home)
    try:
        record = {
            "page": _page_record(_fetch(port, f"/?token={token}")),
            "bounce": _page_record(_fetch(port, "/")),
        }
        done = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        done.request(
            "POST",
            "/api/done",
            b"{}",
            {TOKEN_HEADER: token, "Content-Type": "application/json"},
        )
        assert done.getresponse().status == 200
        done.close()
        assert proc.wait(timeout=30) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate()
    assert record["page"]["status"] == 200 and record["bounce"]["status"] == 403
    check_json("dashboard_pages.json", record)


# --- Help text ---


def _help_of(env: HomeEnv, command: str | None) -> str:
    code, out, err = run_cli(env, [command, "--help"] if command else ["--help"])
    assert code == 0 and err == ""
    return normalise(env, out.decode("utf-8"))


HELP_EPILOG = """\
Library warning:
  The library holds untrusted third-party skills. An agent must not open their
  files: it reaches them only through skillm (list, info, path). install,
  shelve and confirm need the owner's yes before --yes. Without --yes they only
  say what they would do, and an agent must ask the owner in this conversation
  before re-running with --yes.

Discovery:
  path SKILL                Print the skill's folder (one line; never scans)
  list [QUERY]              List available skills, optionally filter
  list --installed          Show installed skills (global, and the project's)
  info SKILL                Show skill details, with a library skill's scan result

Install (default: global; --project for the project root):
  install SKILL [...]       Install skills (library skills pass both scans first
                            and need --yes)
  install --from REPO SKILL Disambiguate when skill exists in multiple repos
  install --confirm --yes   Also confirm the stored warn or incomplete result
  confirm SKILL             Confirm a skill's last stored warn or incomplete scan
  install --agent NAME ...  Also write one more harness's skills folder
  uninstall SKILL [...]     Uninstall skills (same scope rule)

Shelves (global only; a shelf lists skills by name, one generated skill per topic):
  shelve SKILL --shelf TOPIC [--hint TEXT] [--about TEXT] [--from REPO]
                            Put a skill on the topic's shelf (uninstalls it)
  unshelve SKILL            Take a skill off its shelf

Decisions:
  apply FILE [--go]         Show, or with --go make, the tier changes of a decisions file

Library:
  add SOURCE                Add skill repo to library (git URL, owner/repo, local path)
  remove NAME               Remove repo from library
  update [NAME]             Update git-based library repos

Dashboard:
  dashboard                 Serve the page on this machine (prints its address with a
                            secret token; Done in the page or Ctrl+C stops it)
  dashboard --eu            Send the model scans the page starts to the EU endpoint
  dashboard --json          Print the Review tab's rows and usage header as JSON
  dashboard --no-cache      Read every session file again, not the usage cache

Infrastructure:
  doctor                    Diagnose issues (--json prints its result as JSON)
  schema [COMMAND]          Print the command index or one command's contract as JSON

Output:
  Text at a terminal; every command with a JSON result prints it when stdout is not a
  terminal (`path` still prints its one line), and --json asks for it at a terminal.
  An error is one JSON object on the last stderr line when stdout gets JSON or
  stderr is not a terminal. Commands outside the standard's conformance claim
  (see `skillm schema`) still print text under --json.
  Exit codes: 0 success, 1 failure, 2 usage error.

Introspection:
  skillm schema             JSON index of every command, with the conformance claim
  skillm schema COMMAND     JSON contract of one command
  skillm COMMAND --help     Help of one command
"""
GLOBAL_HELP_FLAGS = (
    "--dry-run",
    "--help",
    "--json",
    "--skills-dir",
    "--verbose",
    "--yes",
    "-h",
    "-v",
)
LOCAL_HELP_FLAGS = {
    "add": ("--force",),
    "apply": ("--confirm", "--eu", "--go"),
    "confirm": ("--from",),
    "dashboard": ("--eu", "--no-cache"),
    "doctor": (),
    "info": ("--from",),
    "install": ("--agent", "--confirm", "--eu", "--force", "--from", "--project"),
    "list": ("--installed",),
    "path": ("--from",),
    "remove": (),
    "root": ("--version", "-V"),
    "schema": (),
    "shelve": (
        "--about",
        "--confirm",
        "--eu",
        "--force",
        "--from",
        "--hint",
        "--shelf",
    ),
    "uninstall": ("--agent", "--project"),
    "unshelve": (),
    "update": ("--eu", "--force"),
}


def _assert_help_flags(help_text: str, command: str) -> None:
    flags = set()
    for options in re.findall(r"^  ((?:-[\w-]+, )?-[\w-]+)(?=[ ,\n])", help_text, re.M):
        flags.update(options.split(", "))
    assert flags == set(GLOBAL_HELP_FLAGS) | set(LOCAL_HELP_FLAGS[command])


def test_the_root_help_text(bare_home: HomeEnv) -> None:
    help_text = _help_of(bare_home, None)
    options, commands_and_epilog = help_text.split("\nCommands:\n", 1)
    commands, epilog = commands_and_epilog.split("\nLibrary warning:\n", 1)
    assert options.startswith("Usage: skillm ")
    assert "Skill manager for AI coding agents." in options
    _assert_help_flags(options, "root")
    assert set(re.findall(r"^  ([a-z]+) +\S", commands, re.M)) == set(ALL_COMMANDS)
    assert "..." not in commands, "a command's description is cut short"
    assert "Library warning:\n" + epilog == HELP_EPILOG
    assert "skillm schema             JSON index" in help_text
    assert "--json asks for it at a terminal" in help_text
    assert "Exit codes: 0 success, 1 failure, 2 usage error" in help_text


@pytest.mark.parametrize("command", ALL_COMMANDS)
def test_the_help_text_of_every_command(command: str, bare_home: HomeEnv) -> None:
    help_text = _help_of(bare_home, command)
    assert help_text.startswith(f"Usage: skillm {command} ")
    _assert_help_flags(help_text, command)
    if command != "schema":
        detail = json.loads((GOLDEN / "schema" / f"{command}.json").read_text())
        squeezed = "".join(help_text.split())
        for param in detail.get("args", []) + detail.get("flags", []):
            if param["description"] != "==SUPPRESS==":
                assert "".join(param["description"].split()) in squeezed, param["name"]
