"""S21: compare both frontends while the public dispatcher is still argparse."""

import ast
import json
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conftest import HomeEnv
from skillm import __version__, app, cli_argparse
from skillm.commands import actions, click_tree
from skillm.core.errors import run_context

ROOT = Path(__file__).resolve().parents[1]
PROJECT_FILE = ROOT / "pyproject.toml"

COMMANDS = [
    ("path", "alpha"),
    ("list",),
    ("info", "alpha"),
    ("install", "alpha", "beta"),
    ("confirm", "alpha"),
    ("uninstall", "alpha", "beta"),
    ("shelve", "alpha", "--shelf", "web"),
    ("unshelve", "alpha"),
    ("add", "owner/repo"),
    ("remove", "repo"),
    ("update",),
    ("apply", "decisions.json"),
    ("doctor",),
    ("schema",),
    ("dashboard",),
]
GLOBAL_FORMS = [
    ([], []),
    (["--json", "--yes", "--dry-run", "-v", "--skills-dir", "one"], []),
    ([], ["--json", "--yes", "--dry-run", "--verbose", "--skills-dir=two"]),
    (["--skills-dir", "one", "--json"], ["--skills-dir", "two", "--yes"]),
    (["--yes", "--verbose"], ["--dry-run", "--json"]),
    (["--json", "--dry-run"], ["-v"]),
]
EDGE_FORMS = [
    (),
    ("-h",),
    ("--help",),
    ("-V",),
    ("--version",),
    ("list", "--help"),
    ("apply", "-h"),
    ("does-not-exist",),
    ("--bogus",),
    ("list", "--bogus"),
    ("dashboard", "--bogus"),
    ("list", "--installed", "--project"),
    ("path", "alpha", "extra"),
    ("list", "--version"),
    ("--skills-dir", "--json", "path", "alpha"),
    ("list", "--", "--json"),
    ("list", "--installed", "query"),
    ("list", "query", "--installed"),
    ("path",),
    ("path", "--from", "repo", "alpha"),
    ("path", "alpha", "--from=repo"),
    ("path", "--from", "--json", "alpha"),
    ("path", "--from", "-", "alpha"),
    ("shelve", "alpha", "--shelf", "-x"),
    ("path", "--", "-alpha"),
    ("info", "--from"),
    ("info", "alpha", "--from", "repo"),
    ("install",),
    ("install", "--agent", "invalid", "alpha"),
    ("install", "alpha", "--from=repo", "--force", "--eu", "--project"),
    ("install", "--confirm", "alpha"),
    ("install", "--confirm=0123456789ab", "alpha", "beta"),
    ("install", "--confirm=not-an-id", "alpha"),
    ("install", "--confirm=", "alpha"),
    ("install", "--confirm-result", "0123456789ab", "alpha"),
    ("install", "--", "--confirm=0123456789ab", "--json"),
    ("confirm", "alpha", "0123456789ab", "--from", "repo"),
    ("confirm", "alpha", "invalid"),
    ("uninstall", "--", "alpha", "beta"),
    ("uninstall", "--agent=copilot", "alpha", "beta"),
    ("shelve", "alpha"),
    ("shelve", "--shelf=web", "alpha", "--confirm=0123456789ab"),
    ("shelve", "alpha", "--shelf", "web", "--hint=", "--about=", "--confirm"),
    ("update", "repo", "--force", "--eu"),
    ("apply", "decisions.json", "--go", "--eu", "--confirm"),
    ("apply", "decisions.json", "--confirm=0123456789ab"),
    ("schema", "one", "two"),
    ("dashboard", "--no-cache", "--eu"),
]
ARGV = [
    (*before, *command, *after)
    for command in COMMANDS
    for before, after in GLOBAL_FORMS
] + EDGE_FORMS

ACCEPTED_DIFFERENCES: dict[str, tuple[tuple[tuple[str, ...], ...], str]] = {
    "variadic-positionals-after-options": (
        (
            ("uninstall", "alpha", "--project", "beta"),
            ("install", "alpha", "--force", "beta", "--eu", "gamma"),
        ),
        "Click accepts later positionals for variadic commands; argparse rejects them.",
    ),
    "negative-positionals": (
        (("path", "-1"), ("path", "--from", "repo", "-1")),
        "Click treats dash-prefixed positionals as options; argparse accepts them.",
    ),
    "usage-error-help-location": (
        (
            ("list", "--bogus"),
            ("dashboard", "--bogus"),
            ("list", "--installed", "--project"),
            ("path", "alpha", "extra"),
            ("list", "--version"),
            ("apply", "decisions.json", "--confirm=0123456789ab"),
        ),
        "Click points usage errors at command help; argparse points them at root help.",
    ),
}
OPTION_DASH_VALUE_FORMS = {
    ("path", "--from", "--json", "alpha"),
    ("--skills-dir", "--json", "path", "alpha"),
    ("shelve", "alpha", "--shelf", "-x"),
}


@pytest.mark.parametrize(
    "path",
    [(), *((name,) for name, *_ in COMMANDS)],
    ids=["index", *(name for name, *_ in COMMANDS)],
)
def test_schema_parity(
    path: tuple[str, ...], capsys: pytest.CaptureFixture[str]
) -> None:
    # D5 reserves schema for introspection. Both parsers refuse details for schema itself.
    expected = 2 if path == ("schema",) else 0
    outputs = []
    for main in (cli_argparse.main, app.main):
        assert main(["schema", *path]) == expected
        captured = capsys.readouterr()
        outputs.append(json.loads(captured.err if expected else captured.out))
    assert outputs[0] == outputs[1]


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

    for name, *_ in COMMANDS:
        if name != "schema":
            monkeypatch.setattr(actions, f"cmd_{name}", record(name))
        monkeypatch.setattr(cli_argparse, f"cmd_{name}", record(name))
    monkeypatch.setattr(click_tree, "_show_schema", record("schema"))
    monkeypatch.setattr(click_tree, "prepare_command", prepare)
    monkeypatch.setattr(cli_argparse, "prepare_command", prepare)
    return observed


@pytest.mark.parametrize("argv", ARGV, ids=[" ".join(argv) or "bare" for argv in ARGV])
def test_argv_parity(
    argv: tuple[str, ...],
    record_dispatch: list[tuple[object, ...]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    outcomes = []
    errors: list[dict[str, Any] | None] = []
    for main in (cli_argparse.main, app.main):
        record_dispatch.clear()
        try:
            code = main(argv)
        except SystemExit as request:
            # argparse exits directly for help and version.
            code = request.code
        outcomes.append((code, record_dispatch.copy()))
        captured = capsys.readouterr()
        errors.append(_last_error(captured.err) if code == 2 else None)
    assert outcomes[0] == outcomes[1]
    if argv in OPTION_DASH_VALUE_FORMS:
        assert outcomes[0][0] == outcomes[1][0] == 2
    if outcomes[0][0] == outcomes[1][0] == 2:
        assert errors[0] is not None and errors[1] is not None
        assert errors[0]["kind"] == errors[1]["kind"]
        location_samples = ACCEPTED_DIFFERENCES["usage-error-help-location"][0]
        if argv in location_samples:
            assert errors[0]["hint"] != errors[1]["hint"]
            assert errors[0]["next"] != errors[1]["next"]
        else:
            assert errors[0]["hint"] == errors[1]["hint"]
            assert errors[0]["next"] == errors[1]["next"]


def _last_error(stderr: str) -> dict[str, Any]:
    return json.loads(stderr.splitlines()[-1])["error"]


@pytest.mark.parametrize(
    "argv",
    ACCEPTED_DIFFERENCES["variadic-positionals-after-options"][0],
    ids=["uninstall", "install"],
)
def test_click_accepts_variadic_positionals_after_options(
    argv: tuple[str, ...], record_dispatch: list[tuple[object, ...]]
) -> None:
    # Click consumes later positionals for variadic commands; argparse rejects them.
    assert cli_argparse.main(argv) == 2
    assert not record_dispatch
    assert app.main(argv) == 0
    assert record_dispatch[-1][0] == argv[0]


@pytest.mark.parametrize(
    "argv",
    ACCEPTED_DIFFERENCES["negative-positionals"][0],
    ids=["path", "path-after-option"],
)
def test_argparse_accepts_negative_positionals(
    argv: tuple[str, ...], record_dispatch: list[tuple[object, ...]]
) -> None:
    # argparse treats negative-looking path names as positionals; click sees an option.
    assert cli_argparse.main(argv) == 0
    assert record_dispatch[-1][0] == "path"
    record_dispatch.clear()
    assert app.main(argv) == 2
    assert not record_dispatch


def test_flag_prefix_is_rejected_by_click(
    record_dispatch: list[tuple[object, ...]],
) -> None:
    # R51a, D114: argparse's unique-prefix behavior goes away on the S22 flip.
    assert cli_argparse.main(["list", "--inst"]) == 0
    assert record_dispatch[-1] == ("list", {"query": None, "installed": True})
    record_dispatch.clear()
    assert app.main(["list", "--inst"]) == 2
    assert not record_dispatch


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
        assert capsys.readouterr().out.endswith(cli_argparse._EPILOG + "\n")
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
