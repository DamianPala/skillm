"""Pin the Click command contracts and the values forwarded to command bodies."""

import ast
import json
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from conftest import HomeEnv
from skillm import __version__, app
from skillm.commands import actions, click_tree
from skillm.core.errors import RunContext, run_context
from test_port_golden import GOLDEN, HELP_EPILOG

ROOT = Path(__file__).resolve().parents[1]
PROJECT_FILE = ROOT / "pyproject.toml"

COMMANDS = {
    "path": (("alpha",), False, False, dict(skill="alpha", from_repo=None)),
    "list": ((), True, False, dict(query=None, installed=False)),
    "info": (("alpha",), True, False, dict(skill="alpha", from_repo=None)),
    "install": (
        ("alpha", "beta"),
        True,
        True,
        dict(
            skills=["alpha", "beta"],
            project=False,
            agent=None,
            force=False,
            confirm=False,
            confirm_id=None,
            eu=False,
            from_repo=None,
        ),
    ),
    "confirm": (("alpha",), True, True, dict(skill="alpha", id=None, from_repo=None)),
    "uninstall": (
        ("alpha", "beta"),
        True,
        True,
        dict(skills=["alpha", "beta"], project=False, agent=None),
    ),
    "shelve": (
        ("alpha", "--shelf", "web"),
        True,
        True,
        dict(
            shelf="web",
            skill="alpha",
            from_repo=None,
            hint=None,
            about=None,
            force=False,
            confirm=False,
            confirm_id=None,
            eu=False,
        ),
    ),
    "unshelve": (("alpha",), True, True, dict(skill="alpha")),
    "add": (("owner/repo",), False, True, dict(source="owner/repo", force=False)),
    "remove": (("repo",), False, True, dict(name="repo")),
    "update": ((), True, True, dict(repo=None, force=False, eu=False)),
    "apply": (
        ("decisions.json",),
        True,
        True,
        dict(file="decisions.json", go=False, confirm=False, eu=False),
    ),
    "doctor": ((), True, False, {}),
    "schema": ((), False, False, dict(path=[])),
    "dashboard": ((), False, False, dict(eu=False, no_cache=False)),
}


class GlobalForm(NamedTuple):
    before: list[str]
    after: list[str]
    json_output: bool
    yes: bool
    dry_run: bool
    verbose: bool
    skills_dir: Path | None


GLOBAL_FORMS = [
    GlobalForm([], [], False, False, False, False, None),
    GlobalForm(
        ["--json", "--yes", "--dry-run", "-v", "--skills-dir", "one"],
        [],
        True,
        True,
        True,
        True,
        Path("one"),
    ),
    GlobalForm(
        [],
        ["--json", "--yes", "--dry-run", "--verbose", "--skills-dir=two"],
        True,
        True,
        True,
        True,
        Path("two"),
    ),
    GlobalForm(
        ["--skills-dir", "one", "--json"],
        ["--skills-dir", "two", "--yes"],
        True,
        True,
        False,
        False,
        Path("two"),
    ),
    GlobalForm(
        ["--yes", "--verbose"], ["--dry-run", "--json"], True, True, True, True, None
    ),
    GlobalForm(["--json", "--dry-run"], ["-v"], True, False, True, True, None),
]

# Each entry gives the exact changes from the command's base keyword values.
DISPATCH_EDGES = [
    (("list", "--", "--json"), dict(query="--json")),
    (("list", "--installed", "query"), dict(installed=True, query="query")),
    (("list", "query", "--installed"), dict(installed=True, query="query")),
    (("path", "--from", "repo", "alpha"), dict(from_repo="repo")),
    (("path", "alpha", "--from=repo"), dict(from_repo="repo")),
    (("path", "--from", "-", "alpha"), dict(from_repo="-")),
    (("path", "--", "-alpha"), dict(skill="-alpha")),
    (("info", "alpha", "--from", "repo"), dict(from_repo="repo")),
    (
        ("install", "alpha", "--from=repo", "--force", "--eu", "--project"),
        dict(from_repo="repo", force=True, eu=True, project=True, skills=["alpha"]),
    ),
    (("install", "--confirm", "alpha"), dict(confirm=True, skills=["alpha"])),
    (
        ("install", "--confirm=0123456789ab", "alpha", "beta"),
        dict(confirm_id="0123456789ab"),
    ),
    (
        ("install", "--confirm-result", "0123456789ab", "alpha"),
        dict(confirm_id="0123456789ab", skills=["alpha"]),
    ),
    (
        ("install", "--", "--confirm=0123456789ab", "--json"),
        dict(skills=["--confirm=0123456789ab", "--json"]),
    ),
    (
        ("confirm", "alpha", "0123456789ab", "--from", "repo"),
        dict(from_repo="repo", id="0123456789ab"),
    ),
    (("uninstall", "--", "alpha", "beta"), {}),
    (("uninstall", "--agent=copilot", "alpha", "beta"), dict(agent="copilot")),
    (
        ("shelve", "--shelf=web", "alpha", "--confirm=0123456789ab"),
        dict(confirm_id="0123456789ab"),
    ),
    (
        ("shelve", "alpha", "--shelf", "web", "--hint=", "--about=", "--confirm"),
        dict(hint="", about="", confirm=True),
    ),
    (("update", "repo", "--force", "--eu"), dict(force=True, eu=True, repo="repo")),
    (
        ("apply", "decisions.json", "--go", "--eu", "--confirm"),
        dict(go=True, eu=True, confirm=True),
    ),
    (("schema", "one", "two"), dict(path=["one", "two"])),
    (("dashboard", "--no-cache", "--eu"), dict(no_cache=True, eu=True)),
    # Variadic skill names may follow an option.
    (("uninstall", "alpha", "--project", "beta"), dict(project=True)),
    # Variadic skill names may follow an option.
    (
        ("install", "alpha", "--force", "beta", "--eu", "gamma"),
        dict(force=True, eu=True, skills=["alpha", "beta", "gamma"]),
    ),
    (("path", "--", "-1"), dict(skill="-1")),
]

USAGE_EDGES = [
    (("does-not-exist",), ()),
    (("--bogus",), ()),
    (("list", "--bogus"), ("list",)),
    (("dashboard", "--bogus"), ("dashboard",)),
    (("list", "--installed", "--project"), ("list",)),
    (("path", "alpha", "extra"), ("path",)),
    (("list", "--version"), ("list",)),
    (("--skills-dir", "--json", "path", "alpha"), ()),
    (("path",), ("path",)),
    (("path", "--from", "--json", "alpha"), ("path",)),
    (("shelve", "alpha", "--shelf", "-x"), ("shelve",)),
    (("info", "--from"), ("info",)),
    (("install",), ("install",)),
    (("install", "--agent", "invalid", "alpha"), ("install",)),
    (("install", "--confirm=not-an-id", "alpha"), ("install",)),
    (("install", "--confirm=", "alpha"), ("install",)),
    (("confirm", "alpha", "invalid"), ("confirm",)),
    (("shelve", "alpha"), ("shelve",)),
    (("apply", "decisions.json", "--confirm=0123456789ab"), ("apply",)),
    # Dash-led skill names need the explicit separator.
    (("path", "-1"), ("path",)),
    (("path", "--from", "repo", "-1"), ("path",)),
    # R51a, D114: only full flag names are accepted.
    (("list", "--inst"), ("list",)),
    (("list", "--inst", "--js"), ("list",)),
]

NO_DISPATCH = [
    (),
    ("-h",),
    ("--help",),
    ("-V",),
    ("--version",),
    ("list", "--help"),
    ("apply", "-h"),
]


@pytest.mark.parametrize(
    "name",
    ["index", *COMMANDS],
)
def test_schema_matches_golden(name: str, capsys: pytest.CaptureFixture[str]) -> None:
    if name == "schema":
        assert app.main(["schema", name]) == 2
        assert _last_error(capsys.readouterr().err)["kind"] == "invalid_input"
        return
    argv = ["schema"] if name == "index" else ["schema", name]
    assert app.main(argv) == 0
    assert json.loads(capsys.readouterr().out) == json.loads(
        (GOLDEN / "schema" / f"{name}.json").read_text()
    )


@pytest.fixture
def record_dispatch(monkeypatch: pytest.MonkeyPatch) -> list[tuple[object, ...]]:
    observed: list[tuple[object, ...]] = []

    def prepare(**values: Any) -> int:
        observed.append(("prepare", run_context(), values))
        return 0

    def record(name: str) -> Callable[..., int]:
        def body(**values: Any) -> int:
            observed.append((name, values))
            return 0

        return body

    for name in COMMANDS:
        if name != "schema":
            monkeypatch.setattr(actions, f"cmd_{name}", record(name))
    monkeypatch.setattr(click_tree, "_show_schema", record("schema"))
    monkeypatch.setattr(click_tree, "prepare_command", prepare)
    return observed


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("form", GLOBAL_FORMS)
def test_global_flag_dispatch(
    command: str,
    form: GlobalForm,
    record_dispatch: list[tuple[object, ...]],
) -> None:
    args, json_default, writes, values = COMMANDS[command]
    argv = (*form.before, command, *args, *form.after)
    context = RunContext(form.json_output, json_default, form.yes, form.dry_run, argv)
    assert app.main(argv) == 0
    assert record_dispatch == [
        (
            "prepare",
            context,
            dict(
                command=command,
                skills_dir=form.skills_dir,
                verbose=form.verbose,
                writes=writes,
                go=False,
            ),
        ),
        (command, values),
    ]


@pytest.mark.parametrize(
    ("argv", "overrides"),
    DISPATCH_EDGES,
    ids=[" ".join(argv) for argv, _ in DISPATCH_EDGES],
)
def test_edge_dispatch(
    argv: tuple[str, ...],
    overrides: dict[str, Any],
    record_dispatch: list[tuple[object, ...]],
) -> None:
    command = argv[0]
    _, json_default, writes, defaults = COMMANDS[command]
    values = defaults | overrides
    assert app.main(argv) == 0
    assert record_dispatch == [
        (
            "prepare",
            RunContext(json_default=json_default, argv=argv),
            dict(
                command=command,
                skills_dir=None,
                verbose=False,
                writes=writes,
                go=values.get("go", False),
            ),
        ),
        (command, values),
    ]


@pytest.mark.parametrize(
    ("argv", "help_path"), USAGE_EDGES, ids=[" ".join(argv) for argv, _ in USAGE_EDGES]
)
def test_usage_error_dispatch(
    argv: tuple[str, ...],
    help_path: tuple[str, ...],
    record_dispatch: list[tuple[object, ...]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert app.main(argv) == 2
    assert not record_dispatch
    error = _last_error(capsys.readouterr().err)
    path = " ".join(("skillm", *help_path))
    assert error["kind"] == "invalid_input"
    assert error["hint"] == f"Run `{path} --help` for the accepted form"
    assert error["next"] == ["skillm", *help_path, "--help"]


@pytest.mark.parametrize(
    "argv", NO_DISPATCH, ids=[" ".join(a) or "bare" for a in NO_DISPATCH]
)
def test_eager_output_does_not_dispatch(
    argv: tuple[str, ...], record_dispatch: list[tuple[object, ...]]
) -> None:
    assert app.main(argv) == 0
    assert not record_dispatch


def _last_error(stderr: str) -> dict[str, Any]:
    return json.loads(stderr.splitlines()[-1])["error"]


@pytest.mark.parametrize("argv", [("list", "--skills-dir"), ("list", "--installed=1")])
def test_option_value_errors_name_the_command(
    argv: tuple[str, ...], capsys: pytest.CaptureFixture[str]
) -> None:
    # F3: click raises these without a context; next must still name the command.
    assert app.main(argv) == 2
    error = json.loads(capsys.readouterr().err.splitlines()[-1])["error"]
    assert error["next"] == ["skillm", "list", "--help"]


def test_click_help_and_version(capsys: pytest.CaptureFixture[str]) -> None:
    for argv in ([], ["-h"], ["--help"]):
        assert app.main(argv) == 0
        assert capsys.readouterr().out.endswith(HELP_EPILOG)
    for option in ("-V", "--version"):
        assert app.main([option]) == 0
        assert capsys.readouterr().out == f"skillm {__version__}\n"


@pytest.mark.parametrize("argv", [("list", "--json"), ("path", "alpha")])
def test_R30_click_runtime_imports(argv: tuple[str, ...], spec_home: HomeEnv) -> None:
    script = f"""
import sys
startup_modules = set(sys.modules)
from skillm.app import main

assert main({argv!r}) == 0
roots = {{name.split(".")[0] for name in sys.modules.keys() - startup_modules}}
third_party = roots - sys.stdlib_module_names - {{"__main__", "skillm"}}
assert third_party <= {{"click", "colorama"}}, third_party
assert not any(name == "skillm.dashboard" or name.startswith("skillm.dashboard.")
               for name in sys.modules)
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=spec_home.home,
        env=spec_home.env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    if argv[0] == "path":
        (path,) = result.stdout.splitlines()
        assert (Path(path) / "SKILL.md").is_file(), path
    else:
        assert isinstance(json.loads(result.stdout), dict)


def test_R30a_runtime_dependencies_are_exactly_pinned() -> None:
    dependencies = tomllib.loads(PROJECT_FILE.read_text())["project"]["dependencies"]
    assert dependencies
    for requirement in dependencies:
        assert re.fullmatch(r"[\w.-]+==[0-9][\w.+!-]*", requirement), requirement


def test_package_versions_match() -> None:
    assert __version__ == tomllib.loads(PROJECT_FILE.read_text())["project"]["version"]


def _imports(path: Path) -> list[tuple[int, str]]:
    imports = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            imports.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module == "skillm":
            imports.extend(
                (node.lineno, f"skillm.{alias.name}") for alias in node.names
            )
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append((node.lineno, node.module))
    return imports


def test_rich_is_not_imported_in_product_code() -> None:
    for path in (ROOT / "src" / "skillm").rglob("*.py"):
        for line, name in _imports(path):
            assert name.split(".")[0] != "rich", f"{path}:{line} imports Rich"


@pytest.mark.parametrize(
    ("layer", "forbidden"),
    [
        ("core", {"backend", "commands", "dashboard", "app"}),
        ("backend", {"commands", "dashboard"}),
    ],
)
def test_import_layers(layer: str, forbidden: set[str]) -> None:
    for path in (ROOT / "src" / "skillm" / layer).rglob("*.py"):
        for line, name in _imports(path):
            parts = name.split(".")
            if len(parts) > 1 and parts[0] == "skillm":
                assert parts[1] not in forbidden, f"{path}:{line} imports {name}"
