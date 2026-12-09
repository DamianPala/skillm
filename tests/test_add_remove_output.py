"""R4, R50, R4b, R4c and R5a: add/remove previews and structured results."""

import json
from pathlib import Path

import pytest

from conftest import HomeEnv, _git, _write_stub, write_skill
from seam import skillm
from skillm.core.errors import COMMAND_META
from test_cli_standard import conforms, last_stderr_object
from test_mutation_output import assert_preview, assert_real, result


def home_bytes(env: HomeEnv) -> dict[Path, bytes | str | int]:
    """Include directories, link text and binary files such as Git's index."""
    state = {}
    for path in env.home.rglob("*"):
        if path.is_symlink():
            state[path] = str(path.readlink())
        elif path.is_file():
            state[path] = path.read_bytes()
        else:
            state[path] = path.stat().st_mode
    return state


def library_document(command: str, document: dict) -> dict:
    conforms(document, COMMAND_META[command].output)
    return document


def assert_add_pair(preview: dict, actual: dict, source: str, kind: str, path: Path) -> None:
    library_document("add", preview)
    library_document("add", actual)
    assert_preview(preview, [actual["entry"]["path"]])
    assert_real(actual, changed=True)
    for document in (preview, actual):
        assert document["entry"] == {"name": path.name, "path": str(path)}
        assert document["source"] == source
        assert document["kind"] == kind
    assert "skills" not in preview


@pytest.mark.parametrize("force", [False, True], ids=["create", "replace"])
def test_add_local_r4_r4c_r5a(bare_home: HomeEnv, force: bool):
    source = write_skill(bare_home.home / "new" / "own", "alpha", "local")
    entry = bare_home.sources / "own"
    if force:
        write_skill(entry, "old", "old")
    flags = ("--force",) if force else ()
    args = ("add", str(source), "--json", *flags)
    before = home_bytes(bare_home)
    preview = result(bare_home.run(*args, "--dry-run"))
    assert home_bytes(bare_home) == before
    assert bare_home.trash_calls() == []
    actual = result(bare_home.run(*args))
    assert_add_pair(preview, actual, str(source), "local", entry)
    assert actual["skills"] == ["alpha"]
    assert entry.resolve() == source
    if force:
        assert preview["replaced"] == actual["replaced"] == actual["entry"]
        assert bare_home.trash_calls() == [["--", str(entry)]]
        assert (bare_home.trash / "own" / "SKILL.md").is_file()
    else:
        assert "replaced" not in preview and "replaced" not in actual


def test_add_git_r4_r4c_r5a(bare_home: HomeEnv, monkeypatch, capsys):
    checkout = bare_home.home / "upstream"
    write_skill(checkout / "beta", "beta", "from a bare repository")
    _git(checkout, "init", "-q")
    _git(checkout, "add", ".")
    _git(checkout, "commit", "-qm", "fixture")
    upstream = bare_home.home / "upstream.git"
    _git(checkout, "clone", "--bare", str(checkout), str(upstream))

    def clone_local(source: str, target: Path) -> tuple[bool, str]:
        assert source == "https://github.com/acme/repo.git"
        _git(checkout, "clone", "--no-local", "--depth", "1", str(upstream), str(target))
        return True, ""

    args = ["add", "acme/repo", "--json"]
    before = home_bytes(bare_home)
    with monkeypatch.context() as mp:
        mp.setattr(skillm, "fetch_git_clone", lambda *_: pytest.fail("preview cloned a repository"))
        assert skillm.main([*args, "--dry-run"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert home_bytes(bare_home) == before
    monkeypatch.setattr(skillm, "fetch_git_clone", clone_local)
    assert skillm.main(args) == 0
    actual = json.loads(capsys.readouterr().out)
    entry = bare_home.library / "repo"
    assert_add_pair(preview, actual, "acme/repo", "git", entry)
    assert actual["skills"] == ["beta"]
    assert (entry / ".git").is_dir()


@pytest.mark.parametrize("name", ["own", "lib"])
def test_remove_r50_r4c_r5a(spec_home: HomeEnv, name: str):
    entry = (spec_home.library if name == "lib" else spec_home.sources) / name
    vetted = []
    keys = []
    if name == "lib":
        copy = write_skill(spec_home.skillm_dir / "vetted" / name / "delta", "delta", "vetted")
        lock = spec_home.skillm_dir / "lock.json"
        keys = ["lib/delta"]
        lock.write_text(
            json.dumps(
                {"version": 1, "skills": {"lib/delta": {"repo_url": "https://example.invalid"}}}
            )
        )
        vetted = [str(copy)]
    args = ("remove", name, "--json")
    before = home_bytes(spec_home)
    preview = library_document("remove", result(spec_home.run(*args, "--dry-run")))
    assert home_bytes(spec_home) == before
    assert spec_home.trash_calls() == []
    actual = library_document("remove", result(spec_home.run(*args)))
    assert_real(actual, changed=True)
    assert_preview(preview, [*actual["trashed"], *actual["vetted_copies"], *actual["lock_entries"]])
    for document in (preview, actual):
        assert document["entry"] == {"name": name, "path": str(entry)}
        assert document["trashed"] == [str(entry)]
        assert document["vetted_copies"] == vetted
        assert document["lock_entries"] == keys
    assert spec_home.trash_calls() == [["--", str(entry)]]
    assert not entry.exists()
    if name == "lib":
        assert not copy.exists()
        assert json.loads(lock.read_text())["skills"] == {}


def refusal_pair(home: HomeEnv, args: tuple[str, ...], kind: str, code: int) -> dict:
    before = home_bytes(home)
    preview = home.run(*args, "--json", "--dry-run")
    actual = home.run(*args, "--json")
    assert preview.returncode == actual.returncode == code
    assert preview.stdout == actual.stdout == ""
    error = last_stderr_object(preview.stderr)["error"]
    assert error == last_stderr_object(actual.stderr)["error"]
    assert error["kind"] == kind
    assert "completed" not in error.get("context", {})
    assert home_bytes(home) == before
    assert home.trash_calls() == []
    return error


@pytest.mark.parametrize(
    ("args", "kind", "code"),
    [
        (("add", "https://example.invalid/team/lib.git"), "conflict", 1),
        (("add", "file:///bad/repo.git"), "invalid_input", 2),
        (("add", "https://example.invalid:bad/repo.git"), "operation_failed", 1),
        (("add", "https://example.invalid:bad/skill.md"), "operation_failed", 1),
        (("add", "ftp://example.invalid/skill.md"), "precondition_failed", 1),
        (("add", "https:///skill.md"), "operation_failed", 1),
        (("add", "http://127.0.0.1/skill.md"), "operation_failed", 1),
        (("add", "./missing"), "precondition_failed", 1),
        (("remove", "missing"), "not_found", 1),
    ],
)
def test_local_refusals_match_r4b(spec_home, args, kind, code):
    refusal_pair(spec_home, args, kind, code)


@pytest.mark.parametrize("where", [".agents/skills", ".agents/_skillm/shelf", ".agents/shelf"])
def test_remove_in_use_r50_r4b(spec_home: HomeEnv, where: str):
    if where == ".agents/shelf":
        old = spec_home.home / ".agents" / "_library"
        spec_home.library.rename(old)
        entry = old / "lib" / "delta"
    else:
        entry = spec_home.library / "lib" / "delta"
    folder = spec_home.home / where
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "delta").symlink_to(entry, target_is_directory=True)
    error = refusal_pair(spec_home, ("remove", "lib"), "precondition_failed", 1)
    assert error["context"]["skills_in_use"] == ["delta"]


def test_remove_legacy_entry_preview_names_the_post_migration_target_r48_r50(bare_home):
    legacy = bare_home.home / ".agents" / "_library" / "lib"
    write_skill(legacy / "delta", "delta", "old layout")
    before = home_bytes(bare_home)
    args = ("remove", "lib", "--json")
    preview = result(bare_home.run(*args, "--dry-run"))
    assert home_bytes(bare_home) == before
    actual = result(bare_home.run(*args))
    assert_preview(preview, actual["trashed"])
    assert actual["trashed"] == [str(bare_home.library / "lib")]


@pytest.mark.parametrize("command", ["add", "remove"])
def test_missing_trash_is_a_refusal_in_both_modes_r27b_r4b(spec_home: HomeEnv, command: str):
    (spec_home.bin_dir / "trash-put").unlink()
    spec_home.env["PATH"] = str(spec_home.bin_dir)
    args = ("add", "https://example.invalid/team/lib.git", "--force")
    if command == "remove":
        args = ("remove", "lib")
    error = refusal_pair(spec_home, args, "precondition_failed", 1)
    assert "trash-put" in error["message"]


@pytest.mark.parametrize("kind", ["git", "url"])
def test_force_add_reports_the_old_entry_when_fetch_fails_f4b(
    spec_home: HomeEnv, monkeypatch, capsys, kind: str
):
    if kind == "git":
        source = "https://example.invalid/lib.git"
        name = "lib"
        monkeypatch.setattr(skillm, "fetch_git_clone", lambda *_: (False, "clone failed"))
    else:
        source = "https://example.invalid/delta.md"
        name = skillm.url_slug(source)
        write_skill(spec_home.library / name / "delta", "delta", "old download")
        monkeypatch.setattr(skillm, "fetch_url_text", lambda *_: (None, "HTTP 404"))
    entry = spec_home.library / name

    assert skillm.main(["add", source, "--force", "--json"]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    error = last_stderr_object(output.err)["error"]
    assert error["kind"] == "operation_failed"
    assert error["context"]["completed"] == [str(entry)]
    assert spec_home.trash_calls() == [["--", str(entry)]]
    assert (spec_home.trash / name / "delta" / "SKILL.md").is_file()
    assert not entry.exists()


@pytest.fixture
def clone_extras(spec_home: HomeEnv) -> tuple[Path, Path]:
    copy = write_skill(spec_home.skillm_dir / "vetted" / "lib" / "delta", "delta", "vetted")
    lock = spec_home.skillm_dir / "lock.json"
    lock.write_text(
        json.dumps({"version": 1, "skills": {"lib/delta": {"repo_url": "https://example.invalid"}}})
    )
    return copy, lock


@pytest.fixture
def failing_trash(spec_home: HomeEnv) -> None:
    _write_stub(
        spec_home.bin_dir,
        "trash-put",
        "#!{python}\nprint('output from trash-put')\nraise SystemExit(1)\n",
    )


def test_remove_reports_dropped_extras_when_trash_fails_f4b(
    spec_home: HomeEnv, clone_extras: tuple[Path, Path], failing_trash: None
):
    copy, lock = clone_extras
    result = spec_home.run("remove", "lib", "--json")
    assert result.returncode == 1
    assert result.stdout == ""
    error = last_stderr_object(result.stderr)["error"]
    assert error["kind"] == "operation_failed"
    assert error["context"]["completed"] == [str(copy), "lib/delta"]
    assert len(result.stderr.splitlines()) == 1
    assert "trash-put failed for" in error["message"]
    assert not copy.exists()
    assert json.loads(lock.read_text())["skills"] == {}
    assert (spec_home.library / "lib").is_dir()


def test_add_trash_failure_emits_one_error_without_completed_f4b(
    spec_home: HomeEnv, failing_trash: None
):
    source = write_skill(spec_home.home / "own", "new", "replacement")
    before = home_bytes(spec_home)
    result = spec_home.run("add", str(source), "--force", "--json")
    assert result.returncode == 1
    assert result.stdout == ""
    error = last_stderr_object(result.stderr)["error"]
    assert error["kind"] == "operation_failed"
    assert "completed" not in error.get("context", {})
    assert "trash-put failed for" in error["message"]
    assert result.stderr.count("trash-put failed for") == 1
    assert home_bytes(spec_home) == before


def test_remove_reports_the_trashed_clone_when_the_action_log_fails_f4b(
    spec_home: HomeEnv, clone_extras: tuple[Path, Path], monkeypatch, capsys
):
    def deny_log(*_args):
        raise OSError("cannot write the action log")

    monkeypatch.setattr(skillm, "append_action_log", deny_log)
    copy, lock = clone_extras
    entry = spec_home.library / "lib"

    assert skillm.main(["remove", "lib", "--json"]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    error = last_stderr_object(output.err)["error"]
    assert error["kind"] == "operation_failed"
    assert error["context"]["completed"] == [str(copy), "lib/delta", str(entry)]
    assert "cannot write the action log" in error["message"]
    assert not copy.exists()
    assert json.loads(lock.read_text())["skills"] == {}
    assert not entry.exists()
    assert spec_home.trash_calls() == [["--", str(entry)]]


def test_remove_reports_dropped_copies_when_saving_the_lock_fails_f4b(
    spec_home: HomeEnv, clone_extras: tuple[Path, Path], monkeypatch, capsys
):
    def deny_lock_write(*_args):
        raise OSError("cannot save the lock")

    monkeypatch.setattr(skillm, "save_lock", deny_lock_write)
    copy, lock = clone_extras
    before = lock.read_bytes()

    assert skillm.main(["remove", "lib", "--json"]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    error = last_stderr_object(output.err)["error"]
    assert error["kind"] == "operation_failed"
    assert error["context"]["completed"] == [str(copy)]
    assert "cannot save the lock; the clone is kept" in error["message"]
    assert not copy.exists()
    assert lock.read_bytes() == before
    assert (spec_home.library / "lib").is_dir()
    assert spec_home.trash_calls() == []
