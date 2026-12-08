"""The test-side seam between the tests and the code under test.

Tests use `from seam import skillm` in place of `import skillm`, so a test keeps
reading `skillm.X` and writing `skillm.X = value` (what `monkeypatch.setattr` and its
undo do) whether the code is one module or a package of many:

- a read finds the one object bound to `X` across all loaded `skillm` modules, and
  raises `AttributeError` if no module binds it or two bind different objects;
- a write rebinds `X` in every module that binds it, and raises if none does, so a
  patch can never silently miss the code that calls the name.

`CLI` is the argv prefix of the child process, `source_text()` the text of all the
code, for the tests that read the source. Set `SKILLM_SEAM_CENSUS=<file>` to append one
line per write (test id, name, number of modules rebound), to compare runs.
"""

import os
import pkgutil
import sys
from collections.abc import Callable, Iterator, Mapping
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Any


ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))
_package = import_module("skillm")
for _module in pkgutil.walk_packages(_package.__path__, "skillm."):
    import_module(_module.name)

CLI: list[str] = [sys.executable, "-m", "skillm"]

CENSUS_ENV = "SKILLM_SEAM_CENSUS"

# Module metadata differs per module: no test may read it through the seam.
_METADATA = frozenset(
    {
        "__file__",
        "__name__",
        "__path__",
        "__spec__",
        "__loader__",
        "__package__",
        "__cached__",
        "__doc__",
    }
)


def modules() -> list[ModuleType]:
    """The loaded modules of the code under test, by name."""
    return [
        module
        for name, module in sorted(sys.modules.items())
        if (name == "skillm" or name.startswith("skillm.")) and module is not None
    ]


def source_text() -> str:
    """The text of every module of the code under test, joined by newlines."""
    files: set[Path] = set()
    for module in modules():
        file = getattr(module, "__file__", None)
        if file is None:
            continue
        path = Path(file)
        if hasattr(module, "__path__"):  # a package: every module below it
            files.update(path.parent.rglob("*.py"))
        else:
            files.add(path)
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted(files))


def _census(name: str, rebound: int) -> None:
    target = os.environ.get(CENSUS_ENV)
    if not target:
        return
    test = os.environ.get("PYTEST_CURRENT_TEST", "-")
    with open(target, "a", encoding="utf-8") as census:
        census.write(f"{test}\t{name}\t{rebound}\n")


class _Names(Mapping[str, Any]):
    """What `seam.skillm.__dict__` shows: the names the seam can read, with their values.

    `monkeypatch.setattr` and `unittest.mock.patch.object` read the old value of a name
    from the target's `__dict__` and restore it with a plain write; backed by the same
    lookup as a read, an ambiguous or missing name is simply not in it.
    """

    def __getitem__(self, name: str) -> Any:
        try:
            return getattr(skillm, name)
        except AttributeError:
            raise KeyError(name) from None

    def __iter__(self) -> Iterator[str]:
        return iter(dir(skillm))

    def __len__(self) -> int:
        return len(dir(skillm))


class _Seam:
    """Stands in for the `skillm` module; see the module docstring."""

    # No instance dict: `__dict__` below is the view of the names instead.
    __slots__ = ()

    @property
    def __dict__(self) -> _Names:
        return _Names()

    def __getattr__(self, name: str) -> Any:
        if name in _METADATA:
            raise AttributeError(
                f"skillm.{name} differs per module: use seam.source_text() or seam.CLI"
            )
        holders = [m for m in modules() if name in vars(m)]
        if not holders:
            raise AttributeError(f"no loaded skillm module binds {name!r}")
        value = vars(holders[0])[name]
        if any(vars(m)[name] is not value for m in holders):
            names = ", ".join(m.__name__ for m in holders)
            raise AttributeError(f"{name!r} is bound to different objects in: {names}")
        return value

    def __setattr__(self, name: str, value: Any) -> None:
        holders = [m for m in modules() if name in vars(m)]
        if not holders:
            raise AttributeError(
                f"no loaded skillm module binds {name!r}; nothing to patch"
            )
        for module in holders:
            setattr(module, name, value)
        _census(name, len(holders))

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"skillm.{name}: the seam does not delete names")

    def __dir__(self) -> list[str]:
        return sorted({name for module in modules() for name in vars(module)})

    def __repr__(self) -> str:
        return f"<skillm seam over {', '.join(m.__name__ for m in modules())}>"


skillm: Any = _Seam()


def extra_command(
    monkeypatch: Any,
    *,
    name: str,
    help_text: str,
    handler: Callable[[], int] | None = None,
) -> None:
    """Register an in-process command for a test, restored by monkeypatch."""

    from skillm import app
    from skillm.commands.click_tree import _adapt
    from skillm.core.registry import RegisteredCommand

    original = app.click_commands

    def commands() -> list[RegisteredCommand]:
        command = RegisteredCommand(
            name,
            help=help_text,
            params=[],
            callback=_adapt(handler or (lambda: 0), writes=False),
        )
        return [*original(), command]

    monkeypatch.setattr(app, "click_commands", commands)
