"""Shared test setup: a fake home, stub tools on PATH, and a CLI runner.

Every test that touches skillm paths goes through `bare_home` or `spec_home`.
Both set HOME to a folder under pytest's tmp_path, clear the env variables that
move skill folders, and put stub `uvx` and `skilljudge` first on PATH. Send2Trash
uses a trash under the fake home, so no test writes to the real home or trash.

The suite must pass on a non-tmpfs filesystem too (the owner's home is Btrfs, where a
folder descriptor opened before a write can list the old state): run it once with
`pytest --basetemp=/var/tmp/<some-folder>` as well as with the default `/tmp`.
"""

import importlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest
import send2trash
import send2trash.plat_other as freedesktop_trash
from send2trash.util import preprocess_paths

import seam
from seam import skillm
from skillm.backend import paths as paths_module
from skillm.core import errors as errors_module

# Env variables that move skill folders, pick keys or redirect the trash.
CLEARED_ENV = (
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "OPENROUTER_API_KEY",
)

# --- Stub tools ---

UVX_STUB = """\
#!{python}
\"\"\"Stub rule-based scanner: exit 1 for the skill `delta`, 0 for every other.\"\"\"
import re
import sys
from pathlib import Path

args = sys.argv[1:]
for cmd in ("scan", "scan-all"):
    if cmd in args:
        target = Path(args[args.index(cmd) + 1])
        break
else:
    sys.exit(0)
if cmd == "scan-all":
    sys.exit(0)
skill_md = target / "SKILL.md"
name = target.name
if skill_md.is_file():
    match = re.search(r"^name:\\s*(\\S+)", skill_md.read_text(), re.MULTILINE)
    if match:
        name = match.group(1)
if name == "delta":
    print("stub scanner: delta refused\\nMax Severity: HIGH\\nTotal Findings: 1")
    sys.exit(1)
print("stub scanner: ok\\nMax Severity: SAFE\\nTotal Findings: 0")
"""

SKILLJUDGE_STUB = """\
#!{python}
\"\"\"Stub skilljudge: `scan` gives block/2 for beta, incomplete/3 for epsilon and for a
folder without SKILL.md (reason missing_skill_md), pass/0 otherwise; `hash` prints a
hash of the folder's file contents.\"\"\"
import hashlib
import json
import re
import sys
from pathlib import Path

PROMPT_HASH = hashlib.sha256(b"stub prompt").hexdigest()
VERDICT_EXIT = {{"pass": 0, "warn": 1, "block": 2, "incomplete": 3}}


def folder_hash(folder):
    digest = hashlib.sha256()
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        name = str(path.relative_to(folder)).encode()
        data = path.read_bytes()
        digest.update(len(name).to_bytes(8, "big") + name)
        digest.update(len(data).to_bytes(8, "big") + data)
    return digest.hexdigest()


def skill_name(folder):
    skill_md = folder / "SKILL.md"
    if skill_md.is_file():
        match = re.search(r"^name:\\s*(\\S+)", skill_md.read_text(), re.MULTILINE)
        if match:
            return match.group(1)
    return folder.name


args = sys.argv[1:]
if len(args) < 2 or args[0] not in ("scan", "hash"):
    sys.exit(4)
folder = Path(args[1])
if not folder.is_dir():
    sys.exit(4)
digest = folder_hash(folder)
if args[0] == "hash":
    if not (folder / "SKILL.md").is_file():
        sys.exit(4)
    print(json.dumps({{"skill_sha256": digest, "prompt_hash": PROMPT_HASH, "version": "0.3.0"}}))
    sys.exit(0)
name = skill_name(folder)
verdict = {{"beta": "block", "epsilon": "incomplete"}}.get(name, "pass")
if not (folder / "SKILL.md").is_file():
    verdict = "incomplete"  # like the real tool: a folder without SKILL.md
arm = {{"verdict": verdict, "findings": [], "notes": [], "incomplete_reason": None}}
if verdict == "block":
    arm["findings"] = ["stub finding for " + name]
if verdict == "incomplete":
    arm["incomplete_reason"] = (
        "oversize" if (folder / "SKILL.md").is_file() else "missing_skill_md"
    )
if verdict == "pass":
    arm["notes"] = ["stub note for " + name]
print(json.dumps({{
    "verdict": verdict,
    "skill_sha256": digest,
    "prompt_hash": PROMPT_HASH,
    "arms": {{"stub": arm}},
}}))
sys.exit(VERDICT_EXIT[verdict])
"""


def _write_stub(bin_dir: Path, name: str, template: str) -> None:
    path = bin_dir / name
    path.write_text(template.format(python=sys.executable), encoding="utf-8")
    path.chmod(0o755)


# --- Fixture content ---


def write_skill(folder: Path, name: str, description: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n",
        encoding="utf-8",
    )
    return folder


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-C",
            str(repo),
            *args,
        ],
        check=True,
        capture_output=True,
    )


def _zstd_compress(data: bytes) -> bytes:
    try:
        zstd = importlib.import_module("compression.zstd")  # Python 3.14+
    except ImportError:
        exe = shutil.which("zstd")
        if exe is None:
            pytest.skip("no zstd support (Python 3.14 or the zstd tool) for the Codex session")
        return subprocess.run([exe, "-q", "-c"], input=data, check=True, capture_output=True).stdout
    return zstd.compress(data)


def build_spec_home(home: Path) -> None:
    """Fill `home` with the spec's `<home>` (SPEC.md, Terms).

    A `.claude/` folder; a sources folder with the own repository `own/` holding
    `alpha` and `beta` and the single skill `gamma`; a library clone `lib/` (a git
    repository with one commit) holding `beta`, `delta` and `epsilon`; one Claude
    Code transcript that calls `alpha`; one compressed Codex session that reads
    `alpha/SKILL.md`. The transcript and session line shapes are placeholders until
    the usage reader's slice fixes the formats it parses.
    """
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    sources = home / ".agents" / "sources"
    write_skill(sources / "own" / "alpha", "alpha", "Own skill alpha")
    write_skill(sources / "own" / "beta", "beta", "Own skill beta")
    write_skill(sources / "gamma", "gamma", "Single skill gamma")

    lib = home / ".agents" / "_skillm" / "library" / "lib"
    write_skill(lib / "beta", "beta", "Library skill beta")
    write_skill(lib / "delta", "delta", "Library skill delta")
    write_skill(lib / "epsilon", "epsilon", "Library skill epsilon")
    _git(lib, "init", "-q")
    _git(lib, "add", "-A")
    _git(lib, "commit", "-q", "-m", "initial")

    transcript = home / ".claude" / "projects" / "proj" / "session-1.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    call = {
        "type": "assistant",
        "message": {
            "content": [{"type": "tool_use", "name": "Skill", "input": {"skill": "alpha"}}]
        },
    }
    transcript.write_text(json.dumps(call) + "\n", encoding="utf-8")

    session = home / ".codex" / "sessions" / "2026" / "12" / "05" / "rollout-1.jsonl.zst"
    session.parent.mkdir(parents=True, exist_ok=True)
    read = {
        "type": "response_item",
        "payload": {
            "type": "function_call",
            "name": "shell",
            "arguments": json.dumps(
                {"command": ["cat", str(sources / "own" / "alpha" / "SKILL.md")]}
            ),
        },
    }
    session.write_bytes(_zstd_compress((json.dumps(read) + "\n").encode("utf-8")))


# --- Fixtures ---


@dataclass
class HomeEnv:
    """A fake home under tmp_path with stubs on PATH and a CLI runner."""

    scratch: Path
    home: Path
    bin_dir: Path
    trash: Path
    env: dict[str, str]

    @property
    def sources(self) -> Path:
        return self.home / ".agents" / "sources"

    @property
    def skillm_dir(self) -> Path:
        return self.home / ".agents" / "_skillm"

    @property
    def library(self) -> Path:
        return self.skillm_dir / "library"

    @property
    def trash_info(self) -> Path:
        return self.trash.parent / "info"

    def trashed_sources(self) -> list[Path]:
        paths = []
        for info in self.trash_info.glob("*.trashinfo"):
            for line in info.read_text(encoding="utf-8").splitlines():
                if line.startswith("Path="):
                    paths.append(Path(unquote(line.removeprefix("Path="))))
                    break
        return paths

    def trashed_file(self, source: Path) -> Path | None:
        for info in self.trash_info.glob("*.trashinfo"):
            for line in info.read_text(encoding="utf-8").splitlines():
                if line.startswith("Path=") and Path(unquote(line.removeprefix("Path="))) == source:
                    return self.trash / info.name.removesuffix(".trashinfo")
        return None

    def argv(self, *args: str) -> list[str]:
        """The command line of the code under test, never the skillm on PATH."""
        return [*seam.CLI, *args]

    def run(
        self,
        *args: str,
        cwd: Path | None = None,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run the CLI of this worktree with ARGS, never the skillm on PATH."""
        return subprocess.run(
            self.argv(*args),
            env=self.env,
            cwd=cwd or self.home,
            input=input_text,
            capture_output=True,
            text=True,
            check=False,
        )


@pytest.fixture
def bare_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HomeEnv:
    """An empty fake home; HOME, PATH and the cleared env apply in-process too."""
    scratch = tmp_path / "scratch"
    home = scratch / "home"
    bin_dir = scratch / "bin"
    trash = home / ".local" / "share" / "Trash" / "files"
    for folder in (home, bin_dir):
        folder.mkdir(parents=True)
    _write_stub(bin_dir, "uvx", UVX_STUB)
    _write_stub(bin_dir, "skilljudge", SKILLJUDGE_STUB)

    for var in CLEARED_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(home))
    # Path.home() reads USERPROFILE on Windows; unset, it falls back to the real
    # HOMEDRIVE/HOMEPATH, so point it at the fake home instead of clearing it.
    monkeypatch.setenv("USERPROFILE", str(home))
    xdg_data_home = home / ".local" / "share"
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data_home))
    # Send2Trash reads XDG_DATA_HOME once, at import: point its cached trash here too.
    trash_bytes = os.path.join(os.fsencode(xdg_data_home), b"Trash")
    monkeypatch.setattr(freedesktop_trash, "XDG_DATA_HOME", os.fsencode(xdg_data_home))
    monkeypatch.setattr(freedesktop_trash, "HOMETRASH_B", trash_bytes)
    monkeypatch.setattr(freedesktop_trash, "HOMETRASH", os.fsdecode(trash_bytes))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.setattr(skillm, "_sources_override", None)
    child_env = {**os.environ, "PYTHONPATH": str(seam.SRC)}
    return HomeEnv(scratch, home, bin_dir, trash, child_env)


@pytest.fixture
def spec_home(bare_home: HomeEnv) -> HomeEnv:
    """The spec's `<home>` built on top of `bare_home`."""
    build_spec_home(bare_home.home)
    return bare_home


@pytest.fixture(autouse=True)
def _isolated_home(bare_home: HomeEnv, tmp_path_factory: pytest.TempPathFactory) -> HomeEnv:
    """Every test runs with the fake home, so none can reach the real one."""
    root = tmp_path_factory.getbasetemp().resolve()
    for variable in ("HOME", "XDG_DATA_HOME"):
        value = os.environ.get(variable)
        if value is None or not Path(value).resolve().is_relative_to(root):
            raise AssertionError(f"{variable} is outside the test's temp root {root}: {value}")
    return bare_home


@pytest.fixture(autouse=True)
def _fresh_run_context() -> Iterator[None]:
    errors_module.set_run_context(errors_module.RunContext())
    yield
    errors_module.set_run_context(errors_module.RunContext())


def trash_route_problem(path: Path, root: Path) -> str | None:
    """Where a Send2Trash move of `path` would leave `root`, else None. A path on another
    filesystem than HOME goes to that mount's own `.Trash-<uid>`, so it is refused too."""
    home = Path(os.path.expanduser("~")).resolve()
    places = {
        "the path": Path(os.path.abspath(path)).parent.resolve(),
        "HOME": home,
        "the home trash": Path(os.fsdecode(freedesktop_trash.HOMETRASH_B)).resolve(),
    }
    for name, place in places.items():
        if not place.is_relative_to(root):
            return f"{name} is {place}"
    if os.path.lexists(path) and os.lstat(path).st_dev != os.stat(home).st_dev:
        return f"{path} is on another filesystem than HOME, so it would go to its mount's trash"
    return None


@pytest.fixture(autouse=True, scope="session")
def _home_guard(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Fail any in-process path lookup or trash move outside pytest's temp root: a
    `monkeypatch.undo()` or a thread that outlives its test would otherwise reach the
    real home or the real trash. The trash runs Send2Trash's freedesktop code, never GIO."""
    root = tmp_path_factory.getbasetemp().resolve()
    real = paths_module.get_paths
    real_trash = send2trash.send2trash

    def guarded() -> Any:
        home = Path.home().resolve()
        if not home.is_relative_to(root):
            raise AssertionError(f"a test reached a home outside {root}: {home}")
        return real()

    def guarded_trash(paths: Any) -> None:
        for path in preprocess_paths(paths):
            if problem := trash_route_problem(Path(os.fsdecode(path)), root):
                pytest.fail(f"a test reached a trash outside {root}: {problem}")
        freedesktop_trash.send2trash(paths)

    skillm.get_paths = guarded
    send2trash.send2trash = guarded_trash
    yield
    skillm.get_paths = real
    send2trash.send2trash = real_trash


@pytest.fixture
def usage_home(bare_home: HomeEnv) -> HomeEnv:
    """`bare_home` with Claude Code transcripts and Codex sessions for the readers.

    Alongside the placeholder shapes of `build_spec_home`; use it instead of
    `spec_home`. The expected counts are in tests/test_usage.py.
    """
    import usage_fixtures

    usage_fixtures.build_claude_transcripts(bare_home.home)
    usage_fixtures.build_codex_sessions(bare_home.home, _zstd_compress)
    return bare_home
