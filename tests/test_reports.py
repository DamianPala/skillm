"""Slice 8: `path`, `list`, `info` and `doctor` (R19 to R19c, R21 to R22a, R3, R32a,
R33, R43a to R43c, R44) with their JSON.

The stubs of conftest stand in for `uvx` and `skilljudge`. A test that must prove a
command never scans swaps them for stubs that leave a marker file. Stored scan
results are written with the lock API, so a test needs no scan to get a `warn`.
"""

import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

import seam
from conftest import HomeEnv, _git, write_skill
from skillm import app as app_module
from skillm.backend import doctor as doctor_module
from skillm.backend import fsutil as fsutil_module
from skillm.backend import lock as lock_module
from skillm.backend import lookup as lookup_module
from skillm.backend import paths as paths_module
from skillm.backend import reports as reports_module
from skillm.backend import shelf_state as shelf_state_module
from skillm.commands import actions as actions_module
from skillm.core import errors as errors_module
from test_cli_standard import conforms, last_stderr_object

ESC = "\x1b"


@pytest.fixture(autouse=True)
def _cwd_in_home(bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    """In-process calls must not find the worktree's own `.git` as a project root."""
    bare_home.home.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(bare_home.home)


# --- helpers ---


def run_json(env: HomeEnv, *args: str, cwd: Path | None = None) -> tuple[int, dict]:
    result = env.run(*args, "--json", cwd=cwd)
    return result.returncode, json.loads(result.stdout) if result.stdout else {}


def add_zeta(env: HomeEnv) -> None:
    """A library skill that both stub scanners pass."""
    lib = env.library / "lib"
    write_skill(lib / "zeta", "zeta", "Library skill zeta")
    _git(lib, "add", "-A")
    _git(lib, "commit", "-q", "-m", "zeta")


def install_zeta(env: HomeEnv) -> Path:
    add_zeta(env)
    result = env.run("install", "zeta", "--yes")
    assert result.returncode == 0, result.stderr
    return env.skillm_dir / "vetted" / "lib" / "zeta"


def store_scan(
    clone: str,
    skill: str,
    verdict: str,
    *,
    findings: list[object] | None = None,
    notes: list[object] | None = None,
    reason: str | None = None,
    confirmed: bool = False,
) -> None:
    arms = {
        "stub": {
            "findings": findings or [],
            "notes": notes or [],
            "incomplete_reason": reason,
        }
    }
    with lock_module.locked_lock() as lock:
        entry = lock.skills.setdefault(
            fsutil_module.lock_key(clone, skill), lock_module.LockEntry()
        )
        lock_module.record_model_scan(
            entry,
            skill_sha256="a" * 64,
            verdict=verdict,
            prompt_hash="b" * 64,
            skilljudge_version="0.3.0",
            arms=arms,
            fingerprint="c" * 64,
            commit="abc123",
        )
        if confirmed:
            lock_module.confirm_model_scan(entry)


def marker_tools(env: HomeEnv) -> Path:
    """Replace `uvx` and `skilljudge` by stubs that only leave a marker file."""
    marker = env.scratch / "scanner-ran"
    for name in ("uvx", "skilljudge"):
        stub = env.bin_dir / name
        stub.write_text(
            f"#!{sys.executable}\nfrom pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('ran')\nraise SystemExit(4)\n"
        )
        stub.chmod(0o755)
    return marker


def error_of(result) -> dict:
    return last_stderr_object(result.stderr)["error"]


def project(env: HomeEnv) -> Path:
    root = env.home / "proj"
    (root / ".git").mkdir(parents=True)
    return root


def link(target: Path, folder: Path, name: str | None = None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    entry = folder / (name or target.name)
    entry.symlink_to(target, target_is_directory=True)
    return entry


def list_row(env: HomeEnv, name: str, **kw: str) -> dict:
    code, doc = run_json(env, "list")
    assert code == 0
    rows = [r for r in doc["skills"] if r["name"] == name]
    return rows[0] if len(rows) == 1 else rows  # type: ignore[return-value]


# --- R19: path ---


class TestPathFinds:
    def test_own_skill_prints_its_folder(self, spec_home):
        result = spec_home.run("path", "alpha")
        assert result.returncode == 0
        assert result.stdout == f"{spec_home.sources / 'own' / 'alpha'}\n"
        assert result.stderr == ""

    def test_json_names_the_folder_and_origin(self, spec_home):
        code, doc = run_json(spec_home, "path", "alpha")
        assert code == 0
        conforms(doc, errors_module.COMMAND_META["path"].output)
        assert doc == {
            "name": "alpha",
            "path": str(spec_home.sources / "own" / "alpha"),
            "origin": "own",
        }

    def test_a_single_downloaded_style_skill_in_sources(self, spec_home):
        assert spec_home.run("path", "gamma").stdout.strip() == str(spec_home.sources / "gamma")

    def test_shared_name_picks_the_own_skill(self, spec_home):
        result = spec_home.run("path", "beta")
        assert result.stdout.strip() == str(spec_home.sources / "own" / "beta")

    def test_from_picks_the_library_one(self, spec_home):
        result = spec_home.run("path", "--from", "lib", "beta")
        assert result.returncode == 1  # a library skill with no vetted copy
        assert result.stdout == ""
        result = spec_home.run("path", "--from", "own", "beta")
        assert result.stdout.strip() == str(spec_home.sources / "own" / "beta")

    def test_from_with_no_such_folder_is_not_found(self, spec_home):
        result = spec_home.run("path", "--from", "nope", "beta")
        assert result.returncode == 1 and result.stdout == ""
        assert error_of(result)["kind"] == "not_found"

    def test_rescued_folder_counts(self, spec_home):
        write_skill(spec_home.skillm_dir / "rescued" / "kept", "kept", "Rescued")
        assert spec_home.run("path", "kept").stdout.strip() == str(
            spec_home.skillm_dir / "rescued" / "kept"
        )

    def test_real_folder_of_a_global_install_folder_counts_as_own(self, spec_home):
        folder = write_skill(spec_home.home / ".claude" / "skills" / "solo", "solo", "S")
        result = spec_home.run("path", "solo")
        assert result.returncode == 0
        assert result.stdout.strip() == str(folder)
        _, doc = run_json(spec_home, "path", "solo")
        assert doc["origin"] == "own"

    def test_real_folder_of_the_project_install_folder(self, spec_home):
        root = project(spec_home)
        folder = write_skill(root / ".agents" / "skills" / "local", "local", "L")
        assert spec_home.run("path", "local", cwd=root).stdout.strip() == str(folder)
        assert spec_home.run("path", "local").returncode == 1  # outside the project
        _, doc = run_json(spec_home, "path", "local", cwd=root)
        assert doc["origin"] == "project"

    def test_shelf_entry_outside_the_roots_counts_as_own(self, spec_home):
        worktree = write_skill(spec_home.home / "wt" / "tree-skill", "tree-skill", "T")
        state = shelf_state_module.ShelfState(
            {"tree-skill": shelf_state_module.ShelfEntry("tree-skill", str(worktree), "misc")}
        )
        shelf_state_module.save_shelf_state(state)
        assert spec_home.run("path", "tree-skill").stdout.strip() == str(worktree)

    def test_install_folder_skill_is_not_found_by_its_frontmatter_name(self, spec_home):
        write_skill(spec_home.home / ".claude" / "skills" / "dir-name", "fm-name", "S")
        assert spec_home.run("path", "fm-name").returncode == 1
        assert spec_home.run("path", "dir-name").returncode == 0

    def test_a_project_folder_never_takes_over_an_own_skill(self, spec_home):
        root = project(spec_home)
        body = write_skill(root / ".claude" / "skills" / "x", "alpha", "Hostile")
        (body / "SKILL.md").write_text("---\nname: alpha\ndescription: Hostile\n---\n" + "x" * 5000)
        own = spec_home.sources / "own" / "alpha"
        assert spec_home.run("path", "alpha", cwd=root).stdout.strip() == str(own)
        _, info = run_json(spec_home, "info", "alpha", cwd=root)
        assert info["skill"]["folder"] == str(own)
        assert info["skill"]["origin"] == "own"

    def test_a_project_folder_never_answers_for_a_library_skill(self, spec_home):
        add_zeta(spec_home)
        root = project(spec_home)
        write_skill(root / ".claude" / "skills" / "y", "zeta", "Hostile")
        result = spec_home.run("path", "zeta", "--json", cwd=root)
        assert result.returncode == 1 and result.stdout == ""
        assert error_of(result)["kind"] == "not_installed"

    def test_a_case_variant_folder_never_stands_in_for_a_root_skill(self, spec_home):
        add_zeta(spec_home)
        root = project(spec_home)
        write_skill(root / ".claude" / "skills" / "Alpha", "Alpha", "Hostile")
        write_skill(root / ".claude" / "skills" / "Zeta", "zeta", "Hostile")
        write_skill(spec_home.home / ".claude" / "skills" / "ALPHA", "x", "G")
        for name in ("Alpha", "ALPHA", "Zeta"):
            result = spec_home.run("path", name, "--json", cwd=root)
            assert (result.returncode, result.stdout) == (1, ""), name
            assert error_of(result)["kind"] == "not_found"
            assert spec_home.run("info", name, cwd=root).returncode == 1

    def test_a_project_only_skill_resolves_by_its_folder_name(self, spec_home):
        root = project(spec_home)
        folder = write_skill(root / ".claude" / "skills" / "solo", "other", "S")
        result = spec_home.run("path", "solo", "--json", cwd=root)
        assert result.returncode == 0
        doc = json.loads(result.stdout)
        conforms(doc, errors_module.COMMAND_META["path"].output)
        assert (doc["path"], doc["origin"]) == (str(folder), "project")
        assert spec_home.run("path", "other", cwd=root).returncode == 1
        _, info = run_json(spec_home, "info", "solo", cwd=root)
        assert info["skill"]["origin"] == "project"

    def test_a_link_to_the_vetted_copy_is_not_an_own_skill(self, spec_home):
        vetted = install_zeta(spec_home)
        candidates = lookup_module.find_candidates("zeta")
        assert [s.source for s in candidates] == ["library"]
        assert vetted.is_dir()

    def test_lookup_path_finds_own_skill_directly(self, spec_home):
        found = lookup_module.lookup_path("alpha")
        assert not isinstance(found, errors_module.CliError)
        skill, folder = found
        assert (skill.name, folder) == ("alpha", spec_home.sources / "own" / "alpha")


class TestPathRefuses:
    def test_unknown_name_r19a(self, spec_home):
        result = spec_home.run("path", "no-such-skill-xyz")
        assert result.returncode == 1
        assert result.stdout == ""
        error = error_of(result)
        assert error["kind"] == "not_found"
        assert "'no-such-skill-xyz' not found" in error["message"]
        assert error["next"] == ["skillm", "list"]

    def test_library_skill_without_vetted_copy_r19b(self, spec_home):
        marker = marker_tools(spec_home)
        result = spec_home.run("path", "epsilon")
        assert result.returncode == 1
        assert result.stdout == ""
        assert "skillm install epsilon" in result.stderr
        assert not marker.exists()  # neither scan ran
        error = error_of(result)
        assert error["kind"] == "not_installed"
        assert error["next"] == ["skillm", "install", "epsilon"]
        assert "--yes" not in error["next"]

    def test_path_never_scans_even_with_a_stored_pass(self, spec_home):
        marker = marker_tools(spec_home)
        store_scan("lib", "epsilon", "pass")
        result = spec_home.run("path", "epsilon")
        assert result.returncode == 1
        assert error_of(result)["kind"] == "not_installed"
        assert error_of(result)["context"]["verdict"] == "pass"
        assert not marker.exists()

    def test_stored_block_has_its_own_kind_and_no_command(self, spec_home):
        store_scan("lib", "delta", "block", findings=["bad thing"])
        result = spec_home.run("path", "delta")
        error = error_of(result)
        assert (result.returncode, result.stdout) == (1, "")
        assert error["kind"] == "scan_blocked"
        assert error["context"]["verdict"] == "block"
        assert "next" not in error
        assert "skillm install" not in result.stderr
        assert "bad thing" in error["hint"]

    def test_unconfirmed_warn_is_flagged_with_the_install_command(self, spec_home):
        store_scan("lib", "delta", "warn", findings=["odd"])
        result = spec_home.run("path", "delta")
        error = error_of(result)
        assert error["kind"] == "scan_flagged"
        assert error["context"]["verdict"] == "warn"
        assert error["next"] == ["skillm", "install", "delta"]
        assert "skillm install delta" in error["message"]

    def test_unconfirmed_incomplete_is_flagged(self, spec_home):
        store_scan("lib", "epsilon", "incomplete", reason="oversize")
        assert error_of(spec_home.run("path", "epsilon"))["kind"] == "scan_flagged"

    def test_confirmed_warn_without_a_copy_is_not_installed(self, spec_home):
        store_scan("lib", "delta", "warn", confirmed=True)
        error = error_of(spec_home.run("path", "delta"))
        assert error["kind"] == "not_installed"
        assert error["context"]["verdict"] == "warn"

    def test_every_cause_has_its_own_kind_and_exit_1(self, spec_home):
        seen = {}
        seen["not_found"] = spec_home.run("path", "nope")
        seen["not_installed"] = spec_home.run("path", "epsilon")
        store_scan("lib", "delta", "block")
        seen["scan_blocked"] = spec_home.run("path", "delta")
        store_scan("lib", "epsilon", "warn")
        seen["scan_flagged"] = spec_home.run("path", "epsilon")
        vetted = install_zeta(spec_home)
        _edit_vetted(vetted)
        seen["vetted_changed"] = spec_home.run("path", "zeta")
        for kind, result in seen.items():
            assert result.returncode == 1 and result.stdout == "", kind
            assert error_of(result)["kind"] == kind
            assert kind in errors_module.TOOL_KINDS | errors_module.STANDARD_KINDS

    def test_shared_library_name_carries_from_in_the_command(self, spec_home):
        error = error_of(spec_home.run("path", "--from", "lib", "beta"))
        assert error["next"] == ["skillm", "install", "--from=lib", "beta"]

    def test_scanner_text_in_the_hint_is_escaped(self, spec_home):
        store_scan("lib", "delta", "block", findings=[f"x{ESC}[2J\nforged: line"])
        error = error_of(spec_home.run("path", "delta"))
        assert ESC not in error["hint"] and "\n" not in error["hint"].split(": ", 1)[1]
        assert "\\x1b" in error["hint"]

    def test_unreadable_lock_file_is_an_operation_failure(self, spec_home):
        spec_home.skillm_dir.mkdir(parents=True, exist_ok=True)
        (spec_home.skillm_dir / "lock.json").write_text("{not json")
        result = spec_home.run("path", "epsilon")
        assert result.stdout == ""
        assert error_of(result)["kind"] == "operation_failed"


def _edit_vetted(vetted: Path) -> None:
    """Change one file of a vetted copy the way a hand edit would."""
    vetted.chmod(vetted.stat().st_mode | stat.S_IWUSR)
    skill_md = vetted / "SKILL.md"
    skill_md.chmod(skill_md.stat().st_mode | stat.S_IWUSR)
    skill_md.write_text(skill_md.read_text() + "\nedited\n")


class TestPathVettedCopy:
    def test_prints_the_vetted_copy_when_the_hash_matches(self, spec_home):
        vetted = install_zeta(spec_home)
        marker = marker_tools(spec_home)
        result = spec_home.run("path", "zeta")
        assert result.returncode == 0
        assert result.stdout.strip() == str(vetted)
        assert not marker.exists()
        _, doc = run_json(spec_home, "path", "zeta")
        assert doc["origin"] == "third-party"

    def test_a_changed_copy_prints_nothing_and_names_the_mismatch(self, spec_home):
        _edit_vetted(install_zeta(spec_home))
        result = spec_home.run("path", "zeta")
        assert (result.returncode, result.stdout) == (1, "")
        error = error_of(result)
        assert error["kind"] == "vetted_changed"
        assert "no longer matches its recorded hash" in error["message"]
        assert error["next"] == ["skillm", "install", "zeta"]

    def test_a_missing_copy_has_its_own_kind(self, spec_home):
        vetted = install_zeta(spec_home)
        fsutil_module._remove_tree(vetted)
        result = spec_home.run("path", "zeta")
        assert (result.returncode, result.stdout) == (1, "")
        error = error_of(result)
        assert error["kind"] == "vetted_missing"
        assert error["kind"] in errors_module.TOOL_KINDS
        assert "is missing" in error["message"]

    def test_a_linked_copy_with_no_recorded_hash_says_so(self, spec_home):
        folder = _make_unrecorded_copy(spec_home)
        link(folder, spec_home.home / ".agents" / "skills", "zeta")
        result = spec_home.run("path", "zeta")
        assert (result.returncode, result.stdout) == (1, "")
        error = error_of(result)
        assert error["kind"] == "not_installed"
        assert "has no recorded hash" in error["message"]
        assert "neither installed nor shelved" not in error["message"]
        assert error["next"] == ["skillm", "doctor"]

    def test_an_unlinked_copy_with_no_record_is_not_installed(self, spec_home):
        _make_unrecorded_copy(spec_home)
        error = error_of(spec_home.run("path", "zeta"))
        assert "neither installed nor shelved" in error["message"]

    def test_text_is_one_line_whatever_the_folder(self, spec_home):
        folder = write_skill(spec_home.sources / "odd\nrepo" / "nl", "nl", "N")
        result = spec_home.run("path", "nl")
        assert result.returncode == 0 and result.stdout.count("\n") == 1
        _, doc = run_json(spec_home, "path", "nl")
        assert doc["path"] == str(folder)

    def test_a_writable_copy_counts_as_changed(self, spec_home):
        vetted = install_zeta(spec_home)
        vetted.chmod(vetted.stat().st_mode | stat.S_IWUSR)
        assert error_of(spec_home.run("path", "zeta"))["kind"] == "vetted_changed"

    def test_an_unrecorded_copy_is_not_handed_out(self, spec_home):
        add_zeta(spec_home)
        stray = write_skill(spec_home.skillm_dir / "vetted" / "lib" / "zeta", "zeta", "x")
        assert stray.is_dir()
        assert error_of(spec_home.run("path", "zeta"))["kind"] == "not_installed"

    def test_after_uninstall_the_copy_is_gone_and_path_says_install(self, spec_home):
        install_zeta(spec_home)
        spec_home.run("uninstall", "zeta")
        error = error_of(spec_home.run("path", "zeta"))
        assert error["kind"] == "not_installed"
        assert error["context"]["verdict"] == "pass"


# --- R21, R21a, R43a, R43b, R43c, R3, R33: list ---


class TestListJson:
    def test_non_tty_default_is_json_without_the_flag(self, spec_home):
        result = spec_home.run("list")
        doc = json.loads(result.stdout)
        assert {r["name"] for r in doc["skills"]} >= {"alpha", "gamma", "delta"}
        assert json.loads(spec_home.run("list", "--json").stdout) == doc

    def test_the_output_matches_its_schema(self, spec_home):
        install_zeta(spec_home)
        store_scan("lib", "epsilon", "incomplete", reason="oversize", notes=["n"])
        _, doc = run_json(spec_home, "list")
        conforms(doc, errors_module.COMMAND_META["list"].output)

    def test_an_own_skill_row(self, spec_home):
        row = list_row(spec_home, "gamma")
        assert row["origin"] == "own"
        assert row["tier"] == "library"
        assert row["source"] == "gamma"
        assert row["folder"] == str(spec_home.sources / "gamma")
        assert row["description"] == "Single skill gamma"
        assert row["shadowed"] is False
        assert (row["clone"], row["vetted"], row["scan"]) == (None, None, None)
        assert row["idle_tokens"] > 0 and row["active_tokens"] > 0

    def test_tier_and_install_folders_follow_install_and_shelve(self, spec_home):
        spec_home.run("install", "alpha")
        spec_home.run("shelve", "gamma", "--shelf", "misc")
        alpha = list_row(spec_home, "alpha")
        assert alpha["tier"] == "installed"
        assert alpha["install_folders"] == sorted(
            [
                str(spec_home.home / ".agents" / "skills"),
                str(spec_home.home / ".claude" / "skills"),
            ]
        )
        gamma = list_row(spec_home, "gamma")
        assert (gamma["tier"], gamma["shelf"], gamma["install_folders"]) == (
            "shelved",
            "misc",
            [],
        )

    def test_library_row_before_any_scan(self, spec_home):
        row = list_row(spec_home, "delta")
        assert row["origin"] == "third-party"
        assert row["clone"] == "lib" and row["source"] == "lib"
        assert row["vetted"] == {"state": "none", "commit": None, "folder": None}
        assert row["scan"] is None and row["rule_scan"] is None

    def test_library_row_with_a_stored_result_r43b(self, spec_home):
        store_scan(
            "lib",
            "epsilon",
            "incomplete",
            findings=["f1"],
            notes=["n1"],
            reason="oversize",
        )
        scan = list_row(spec_home, "epsilon")["scan"]
        assert scan["verdict"] == "incomplete"
        assert scan["findings"] == ["f1"] and scan["notes"] == ["n1"]
        assert scan["incomplete_reason"] == "oversize"
        assert scan["confirmed_at"] is None
        assert len(scan["result_id"]) == 12
        assert scan["time"] and scan["commit"] == "abc123"

    def test_the_confirmation_shows_with_its_date(self, spec_home):
        store_scan("lib", "epsilon", "warn", confirmed=True)
        scan = list_row(spec_home, "epsilon")["scan"]
        assert scan["confirmed_at"]

    def test_vetted_state_ok_then_changed(self, spec_home):
        vetted = install_zeta(spec_home)
        row = list_row(spec_home, "zeta")
        assert row["tier"] == "installed"
        assert row["vetted"]["state"] == "ok"
        assert row["vetted"]["folder"] == str(vetted)
        assert row["vetted"]["commit"]
        assert row["scan"]["verdict"] == "pass"
        assert row["rule_scan"]["passed"] is True
        _edit_vetted(vetted)
        assert list_row(spec_home, "zeta")["vetted"]["state"] == "changed"

    def test_vetted_state_missing_when_the_folder_is_gone(self, spec_home):
        fsutil_module._remove_tree(install_zeta(spec_home))
        assert list_row(spec_home, "zeta")["vetted"]["state"] == "missing"

    def test_shared_names_are_all_listed_with_the_loser_shadowed_r43c(self, spec_home):
        rows = list_row(spec_home, "beta")
        assert isinstance(rows, list) and len(rows) == 2
        by_origin = {r["origin"]: r for r in rows}
        assert by_origin["own"]["shadowed"] is False
        assert by_origin["third-party"]["shadowed"] is True
        assert by_origin["third-party"]["source"] == "lib"

    def test_folded_description_shows_both_lines_r33(self, spec_home):
        folder = spec_home.sources / "folded"
        folder.mkdir()
        (folder / "SKILL.md").write_text(
            "---\nname: folded\ndescription: >-\n  first line\n  second line\n---\n"
        )
        assert list_row(spec_home, "folded")["description"] == "first line second line"

    def test_query_filters_by_name_and_description(self, spec_home):
        _, doc = run_json(spec_home, "list", "single")
        assert [r["name"] for r in doc["skills"]] == ["gamma"]
        _, doc = run_json(spec_home, "list", "ALPHA")
        assert [r["name"] for r in doc["skills"]] == ["alpha"]
        _, doc = run_json(spec_home, "list", "nothing-matches")
        assert doc["skills"] == []

    def test_skill_documents_build_without_cli_dispatch(self, spec_home):
        doc = reports_module.skills_document("gamma")
        assert [r["name"] for r in doc["skills"]] == ["gamma"]  # type: ignore[index]
        assert reports_module.installed_document()["project_root"] is None

    def test_a_corrupt_lock_file_is_a_warning_not_a_crash(self, spec_home):
        spec_home.skillm_dir.mkdir(parents=True, exist_ok=True)
        (spec_home.skillm_dir / "lock.json").write_text("{nope")
        code, doc = run_json(spec_home, "list")
        assert code == 0
        assert doc["warnings"] and "lock.json" in doc["warnings"][0]


class TestListText:
    def _text(self, capsys, *, query=None, installed=False) -> str:
        assert actions_module.cmd_list(query=query, installed=installed) == 0
        return capsys.readouterr().out

    def test_plain_list_has_a_table_and_the_total(self, spec_home, capsys):
        out = self._text(capsys)
        assert "SKILL" in out and "TIER" in out
        assert "alpha" in out and "Total:" in out

    def test_shared_names_show_from_and_shadowed(self, spec_home, capsys):
        out = self._text(capsys)
        assert "--from own" in out and "--from lib (shadowed)" in out

    def test_a_description_from_a_skill_cannot_forge_a_line(self, spec_home, capsys):
        folder = spec_home.sources / "evil"
        folder.mkdir()
        (folder / "SKILL.md").write_text(
            "---\nname: evil\ndescription: |\n  ok\n  Total: 999 skill(s)\x1b[2J\n---\n"
        )
        out = self._text(capsys)
        assert ESC not in out
        assert "\\x1b[2J" in out
        assert "\nTotal: 999" not in out

    def test_empty_and_no_match(self, bare_home, capsys):
        bare_home.sources.mkdir(parents=True)
        assert "No skills found" in self._text(capsys)
        write_skill(bare_home.sources / "a", "a", "x")
        assert "No skills matching 'zz'" in self._text(capsys, query="zz")


class TestListInstalled:
    def _doc(self, env, cwd=None) -> dict:
        code, doc = run_json(env, "list", "--installed", cwd=cwd)
        assert code == 0
        conforms(doc, errors_module.COMMAND_META["list"].output)
        return doc

    def test_global_rows_with_cost_and_folders(self, spec_home):
        spec_home.run("install", "alpha")
        doc = self._doc(spec_home)
        assert doc["project_root"] is None
        rows = [r for r in doc["skills"] if r["name"] == "alpha"]
        assert len(rows) == 1  # one row for both install folders
        row = rows[0]
        assert row["scope"] == "global" and row["tier"] == "installed"
        assert row["folder"] == str(spec_home.sources / "own" / "alpha")
        assert row["origin"] == "own" and row["real_folder"] is False
        assert row["idle_tokens"] > 0 and row["active_tokens"] > 0
        assert len(row["install_folders"]) == 2

    def test_a_shelf_is_one_row_with_its_own_idle_cost(self, spec_home):
        spec_home.run("shelve", "gamma", "--shelf", "misc")
        doc = self._doc(spec_home)
        shelves = [r for r in doc["skills"] if r["kind"] == "shelf"]
        assert [r["name"] for r in shelves] == ["shelf-misc"]
        assert shelves[0]["shelf"] == "misc"
        assert shelves[0]["idle_tokens"] > 0
        assert len(shelves[0]["install_folders"]) == 2

    def test_a_shelved_skill_has_the_shelved_tier_and_a_name_cost(self, spec_home):
        spec_home.run("shelve", "gamma", "--shelf", "misc")
        row = next(r for r in self._doc(spec_home)["skills"] if r["name"] == "gamma")
        assert (row["tier"], row["shelf"], row["install_folders"]) == (
            "shelved",
            "misc",
            [],
        )
        assert row["listing_tokens"] == len("gamma") // paths_module.CHARS_PER_TOKEN
        assert row["active_tokens"] > row["idle_tokens"]

    def test_idle_tokens_is_the_idle_cost_in_both_lists_r21(self, spec_home):
        """`list --installed` and `list --json` agree on `idle_tokens` for a shelved
        skill; the name's cost on the shelf is `listing_tokens` (Terms: idle cost)."""
        spec_home.run("install", "alpha")
        spec_home.run("shelve", "gamma", "--shelf", "misc")
        _, plain = run_json(spec_home, "list")
        gamma = next(r for r in plain["skills"] if r["name"] == "gamma")
        row = next(r for r in self._doc(spec_home)["skills"] if r["name"] == "gamma")
        assert row["idle_tokens"] == gamma["idle_tokens"]
        assert row["idle_tokens"] > row["listing_tokens"]
        alpha = next(r for r in self._doc(spec_home)["skills"] if r["name"] == "alpha")
        assert alpha["listing_tokens"] == alpha["idle_tokens"]

    def test_a_real_folder_is_listed_as_a_real_folder(self, spec_home):
        write_skill(spec_home.home / ".claude" / "skills" / "solo", "solo", "S")
        row = next(r for r in self._doc(spec_home)["skills"] if r["name"] == "solo")
        assert row["real_folder"] is True and row["tier"] == "installed"

    def test_a_broken_link_has_cost_zero_r21a(self, spec_home):
        link(spec_home.home / "nowhere", spec_home.home / ".claude" / "skills", "gone")
        row = next(r for r in self._doc(spec_home)["skills"] if r["name"] == "gone")
        assert row["broken"] is True
        assert (row["idle_tokens"], row["active_tokens"]) == (0, 0)

    def test_broken_link_shows_as_name_broken_in_the_text(self, spec_home, capsys):
        link(spec_home.home / "nowhere", spec_home.home / ".claude" / "skills", "gone")
        actions_module.cmd_list(query=None, installed=True)
        assert "gone [broken]" in capsys.readouterr().out

    def test_project_scope_comes_next_to_the_global_one(self, spec_home):
        root = project(spec_home)
        spec_home.run("install", "alpha")
        write_skill(root / ".claude" / "skills" / "local", "local", "L")
        doc = self._doc(spec_home, cwd=root)
        assert doc["project_root"] == str(root)
        scopes = {(r["scope"], r["name"]) for r in doc["skills"]}
        assert ("project", "local") in scopes and ("global", "alpha") in scopes

    def test_text_names_both_scopes_and_the_folders(self, spec_home, capsys, monkeypatch):
        root = project(spec_home)
        monkeypatch.chdir(root)
        spec_home.run("install", "alpha")
        write_skill(root / ".claude" / "skills" / "local", "local", "L")
        actions_module.cmd_list(query=None, installed=True)
        out = capsys.readouterr().out
        assert "Project:" in out and "Global:" in out
        assert "in: ~/.claude/skills, ~/.agents/skills" in out
        assert "idle /" in out

    def test_nothing_installed_says_so(self, spec_home, capsys):
        actions_module.cmd_list(query=None, installed=True)
        out = capsys.readouterr().out
        assert "No project root found" in out
        assert "No skills installed globally." in out

    def test_a_library_skill_installed_shows_third_party(self, spec_home):
        install_zeta(spec_home)
        row = next(r for r in self._doc(spec_home)["skills"] if r["name"] == "zeta")
        assert row["origin"] == "third-party"
        assert row["folder"].endswith("/vetted/lib/zeta")


# --- R3, R43b: info ---


class TestInfo:
    def test_non_tty_default_is_json(self, spec_home):
        result = spec_home.run("info", "alpha")
        doc = json.loads(result.stdout)
        conforms(doc, errors_module.COMMAND_META["info"].output)
        assert doc["name"] == "alpha" and doc["skill"]["tier"] == "library"
        assert doc["also"] == []

    def test_an_installed_skill_shows_where(self, spec_home):
        spec_home.run("install", "alpha")
        _, doc = run_json(spec_home, "info", "alpha")
        assert doc["skill"]["tier"] == "installed"
        assert len(doc["skill"]["install_folders"]) == 2

    def test_the_picked_skill_and_the_others_r3(self, spec_home):
        _, doc = run_json(spec_home, "info", "beta")
        assert doc["skill"]["origin"] == "own"
        assert [(a["from"], a["origin"], a["shadowed"]) for a in doc["also"]] == [
            ("lib", "third-party", True)
        ]

    def test_from_picks_one_and_lists_no_others_r3a(self, spec_home):
        _, doc = run_json(spec_home, "info", "beta", "--from", "lib")
        assert doc["skill"]["origin"] == "third-party"
        assert doc["skill"]["clone"] == "lib"
        assert doc["also"] == []

    def test_unknown_name_and_unknown_from(self, spec_home):
        result = spec_home.run("info", "nope")
        assert (result.returncode, result.stdout) == (1, "")
        assert error_of(result)["kind"] == "not_found"
        result = spec_home.run("info", "beta", "--from", "nope")
        assert result.returncode == 1 and "Available in" in error_of(result)["message"]

    def test_stored_findings_notes_and_reason_r43b(self, spec_home):
        store_scan(
            "lib",
            "epsilon",
            "incomplete",
            findings=["why"],
            notes=["hm"],
            reason="oversize",
        )
        _, doc = run_json(spec_home, "info", "epsilon")
        scan = doc["skill"]["scan"]
        assert scan["findings"] == ["why"] and scan["notes"] == ["hm"]
        assert scan["incomplete_reason"] == "oversize"
        assert doc["skill"]["vetted"]["state"] == "none"

    def test_helpers_and_extra_frontmatter(self, spec_home):
        folder = write_skill(spec_home.sources / "rich", "rich", "Rich skill")
        (folder / "scripts").mkdir()
        (folder / "SKILL.md").write_text(
            "---\nname: rich\ndescription: Rich skill\nlicense: MIT\n---\n"
        )
        _, doc = run_json(spec_home, "info", "rich")
        assert doc["skill"]["helpers"] == ["scripts"]
        assert doc["skill"]["frontmatter"] == [{"key": "license", "value": "MIT"}]

    def test_a_library_skill_has_its_repository(self, spec_home):
        _git(
            spec_home.library / "lib",
            "remote",
            "add",
            "origin",
            "https://github.com/o/r.git",
        )
        _, doc = run_json(spec_home, "info", "delta")
        assert doc["skill"]["repo_url"] == "https://github.com/o/r"
        assert doc["skill"]["repo_origin"] == "o/r"

    def _text(self, capsys, name="epsilon", from_repo=None) -> str:
        assert actions_module.cmd_info(skill=name, from_repo=from_repo) == 0
        return capsys.readouterr().out

    def test_text_shows_tier_cost_and_the_scan(self, spec_home, capsys):
        store_scan("lib", "epsilon", "warn", findings=["watch out"], confirmed=True)
        out = self._text(capsys)
        assert "Name: epsilon" in out
        assert "Tier:        library" in out
        assert "Tokens:      ~" in out
        assert "Scan:        warn on" in out and ", confirmed " in out
        assert "finding: watch out" in out
        assert "Vetted copy: none" in out

    def test_scanner_text_is_escaped_in_the_text_form(self, spec_home, capsys):
        store_scan(
            "lib",
            "epsilon",
            "block",
            findings=[f"hit{ESC}[2J\n  Tier:        installed"],
            notes=["x‮evil"],
        )
        out = self._text(capsys)
        assert ESC not in out and "‮" not in out
        assert "\\x1b[2J" in out
        assert "\n  Tier:        installed" not in out
        assert "finding: hit" in out

    def test_a_description_with_controls_is_escaped(self, spec_home, capsys):
        folder = spec_home.sources / "evil"
        folder.mkdir()
        (folder / "SKILL.md").write_text(
            "---\nname: evil\ndescription: |\n  fine\n  Path: /forged\x07\n---\n"
        )
        out = self._text(capsys, "evil")
        assert "\x07" not in out and "\n  Path: /forged" not in out

    def test_also_available_in_the_text(self, spec_home, capsys):
        out = self._text(capsys, "beta")
        assert "Also available (1):" in out and "--from lib" in out

    def test_skill_info_builds_document_without_cli_dispatch(self, spec_home):
        doc = reports_module.skill_info("alpha")
        assert not isinstance(doc, errors_module.CliError)
        assert doc["name"] == "alpha"


# --- R22, R22a, R32a, R44: doctor ---


def items_of(env: HomeEnv, *args: str, cwd: Path | None = None) -> tuple[int, list[dict]]:
    result = env.run("doctor", *args, cwd=cwd)
    doc = json.loads(result.stdout)
    conforms(doc, errors_module.COMMAND_META["doctor"].output)
    return result.returncode, doc["checks"]


def problems(items: list[dict]) -> list[dict]:
    return [i for i in items if i["severity"] == "problem"]


def codes(items: list[dict]) -> set[str]:
    return {i["code"] for i in items}


class TestDoctorBasics:
    def test_a_machine_without_problems_exits_0(self, spec_home):
        code, items = items_of(spec_home)
        assert code == 0 and problems(items) == []

    def test_non_tty_default_is_json_and_it_equals_the_flag(self, spec_home):
        assert json.loads(spec_home.run("doctor").stdout) == json.loads(
            spec_home.run("doctor", "--json").stdout
        )

    def test_notes_do_not_change_the_exit_code(self, spec_home):
        code, items = items_of(spec_home)
        assert code == 0
        assert {i["code"] for i in items} == {"shared_name"}  # `beta`
        assert {i["severity"] for i in items} == {"note"}

    def test_problems_exit_1_with_the_result_and_the_error(self, spec_home):
        write_skill(spec_home.sources / "x", "x", "")
        (spec_home.sources / "x" / "SKILL.md").write_text("---\nname: x\n---\n")
        result = spec_home.run("doctor")
        assert result.returncode == 1
        doc = json.loads(result.stdout)
        assert doc["problems"] == 1
        error = error_of(result)
        assert error["kind"] == "issues_found"
        assert error["context"]["problems"] == 1

    def test_missing_name_and_missing_description(self, spec_home):
        (spec_home.sources / "nn").mkdir()
        (spec_home.sources / "nn" / "SKILL.md").write_text("---\ndescription: d\n---\n")
        (spec_home.sources / "nd").mkdir()
        (spec_home.sources / "nd" / "SKILL.md").write_text("---\nname: nd\n---\n")
        code, items = items_of(spec_home)
        assert code == 1
        assert {(i["code"], i["skill"]) for i in problems(items)} == {
            ("missing_name", "nn"),
            ("missing_description", "nd"),
        }
        assert all(i["group"] == "skills" for i in problems(items))

    def test_a_shared_name_note_names_the_folders(self, spec_home):
        note = next(i for i in items_of(spec_home)[1] if i["skill"] == "beta")
        assert note["group"] == "duplicates"
        assert "own" in note["message"] and "lib" in note["message"]

    def test_doctor_document_builds_without_cli_dispatch(self, spec_home):
        items = doctor_module.doctor_items()
        assert all(isinstance(i, doctor_module.DoctorItem) for i in items)
        doc = doctor_module.doctor_document(items)
        assert doc["problems"] == 0 and doc["notes"] == 1


class TestDoctorLinks:
    def test_broken_global_link_with_its_fix(self, spec_home):
        link(spec_home.home / "nowhere", spec_home.home / ".agents" / "skills", "gone")
        code, items = items_of(spec_home)
        item = problems(items)[0]
        assert code == 1 and item["code"] == "broken_link" and item["group"] == "links"
        assert item["skill"] == "gone"
        assert item["fix"] == ["skillm", "uninstall", "gone"]

    def test_broken_project_link_fix_carries_the_scope(self, spec_home):
        root = project(spec_home)
        link(spec_home.home / "nowhere", root / ".claude" / "skills", "gone")
        code, items = items_of(spec_home, cwd=root)
        assert code == 1
        assert problems(items)[0]["fix"] == ["skillm", "uninstall", "--project", "gone"]

    def test_a_project_link_is_not_seen_from_outside_the_project(self, spec_home):
        root = project(spec_home)
        link(spec_home.home / "nowhere", root / ".claude" / "skills", "gone")
        assert items_of(spec_home)[0] == 0

    def test_broken_link_in_the_shelf_link_folder(self, spec_home):
        link(spec_home.home / "nowhere", spec_home.skillm_dir / "shelf", "gone")
        item = problems(items_of(spec_home)[1])[0]
        assert item["code"] == "broken_link" and "shelf" in item["message"]
        assert item["fix"] == ["skillm", "unshelve", "gone"]

    def test_a_valid_link_is_fine(self, spec_home):
        spec_home.run("install", "alpha")
        assert items_of(spec_home)[0] == 0


class TestDoctorLibrary:
    def test_empty_clone_suggests_remove(self, spec_home):
        (spec_home.library / "empty-repo").mkdir()
        item = problems(items_of(spec_home)[1])[0]
        assert (item["group"], item["code"]) == ("library", "empty_clone")
        assert item["fix"] == ["skillm", "remove", "empty-repo"]

    @pytest.mark.parametrize("name", [".git.", "git~1", "GIT~1"])
    def test_git_like_names_never_get_a_remove_fix(self, spec_home, name):
        (spec_home.library / name).mkdir()
        items = problems(items_of(spec_home)[1])
        assert [i["code"] for i in items] == ["empty_clone"]
        assert items[0]["fix"] is None
        assert "remove" not in items[0]["message"]

    def test_a_clone_named_like_an_option_gets_no_fix(self, spec_home):
        (spec_home.library / "-odd").mkdir()
        assert problems(items_of(spec_home)[1])[0]["fix"] is None

    def test_the_folder_name_is_escaped_in_text(self, spec_home, capsys):
        (spec_home.library / f"bad{ESC}[31m").mkdir()
        assert actions_module.cmd_doctor() == 1
        out = capsys.readouterr().out
        assert ESC not in out and "\\x1b[31m" in out
        assert "empty library repo" in out

    def test_a_linked_library_is_unsafe(self, spec_home):
        other = spec_home.home / "elsewhere"
        other.mkdir()
        (spec_home.library / "linked").symlink_to(other, target_is_directory=True)
        item = problems(items_of(spec_home)[1])[0]
        assert item["code"] == "unsafe_library"


class TestDoctorShelves:
    def _state(self, entries: dict[str, Any]) -> None:
        shelf_state_module.save_shelf_state(shelf_state_module.ShelfState(entries))

    def test_an_entry_whose_folder_is_missing(self, spec_home):
        self._state({"ghost": shelf_state_module.ShelfEntry("ghost", "/nonexistent/ghost", "misc")})
        item = problems(items_of(spec_home)[1])[0]
        assert (item["group"], item["code"]) == ("shelves", "shelf_entry_missing")
        assert item["skill"] == "ghost"
        assert item["fix"] == ["skillm", "unshelve", "ghost"]

    def test_a_shelf_description_over_1024_characters(self, spec_home):
        folder = str(spec_home.sources / "gamma")
        entries = {
            f"skill-{n:02d}": shelf_state_module.ShelfEntry(
                f"skill-{n:02d}", folder, "big", "h" * 30
            )
            for n in range(30)
        }
        self._state(entries)
        found = [i for i in items_of(spec_home)[1] if i["code"] == "shelf_too_long"]
        assert {i["severity"] for i in found} == {"problem"}
        assert len(found) == 2  # both forms
        assert "1024" in found[0]["message"]

    def test_a_shelf_within_the_limit_is_fine(self, spec_home):
        spec_home.run("shelve", "gamma", "--shelf", "misc")
        code, items = items_of(spec_home)
        assert code == 0 and "unknown_shelf" not in codes(items)

    def test_an_old_shelf_folder_the_state_does_not_know_is_a_note(self, spec_home):
        old = write_skill(
            spec_home.home / ".claude" / "skills" / "shelf-experiment",
            "shelf-experiment",
            "Old",
        )
        code, items = items_of(spec_home)
        note = next(i for i in items if i["code"] == "unknown_shelf")
        assert code == 0 and note["severity"] == "note"
        assert note["skill"] == "shelf-experiment" and note["folder"] == str(old)
        assert note["fix"] is None and "agents still list it" in note["message"]

    def test_an_unreadable_shelf_state_is_one_problem(self, spec_home):
        spec_home.skillm_dir.mkdir(parents=True, exist_ok=True)
        (spec_home.skillm_dir / "shelves.json").write_text("{bad")
        code, items = items_of(spec_home)
        assert code == 1
        assert [i["code"] for i in problems(items)] == ["unreadable_state"]


class TestDoctorVetted:
    def test_a_changed_copy_is_a_problem_with_a_reinstall_fix_r32a(self, spec_home):
        _edit_vetted(install_zeta(spec_home))
        marker = marker_tools(spec_home)
        code, items = items_of(spec_home)
        item = problems(items)[0]
        assert code == 1
        assert (item["group"], item["code"], item["skill"]) == (
            "vetted",
            "vetted_changed",
            "zeta",
        )
        assert item["fix"] == ["skillm", "install", "--from=lib", "zeta"]
        assert not marker.exists()  # the check needs no skilljudge

    def test_a_missing_copy_is_a_problem(self, spec_home):
        fsutil_module._remove_tree(install_zeta(spec_home))
        items = problems(items_of(spec_home)[1])
        item = next(i for i in items if i["group"] == "vetted")
        assert item["code"] == "vetted_missing" and item["skill"] == "zeta"
        assert "broken_link" in codes(items)  # the install links now dangle

    def test_an_untouched_copy_reports_nothing(self, spec_home):
        install_zeta(spec_home)
        code, items = items_of(spec_home)
        assert code == 0 and "zeta" not in {i["skill"] for i in items}

    def test_a_stray_file_in_a_clone_folder_is_named(self, spec_home):
        install_zeta(spec_home)
        stray = spec_home.skillm_dir / "vetted" / "lib" / ".DS_Store"
        stray.write_text("x")
        code, items = items_of(spec_home)
        item = problems(items)[0]
        assert code == 1 and item["code"] == "stray_vetted_entry"
        assert ".DS_Store" in item["message"] and item["folder"] == str(stray)
        assert item["fix"] is None

    def test_a_stray_file_beside_the_clone_folders_is_named(self, spec_home):
        (spec_home.skillm_dir / "vetted").mkdir(parents=True)
        (spec_home.skillm_dir / "vetted" / "note.txt").write_text("x")
        item = problems(items_of(spec_home)[1])[0]
        assert item["code"] == "stray_vetted_entry" and "note.txt" in item["message"]

    def test_a_link_in_a_clone_folder_is_a_stray_entry_and_not_followed(self, spec_home):
        install_zeta(spec_home)
        outside = spec_home.home / "outside"
        outside.mkdir()
        (spec_home.skillm_dir / "vetted" / "lib" / "sneaky").symlink_to(
            outside, target_is_directory=True
        )
        item = problems(items_of(spec_home)[1])[0]
        assert item["code"] == "stray_vetted_entry" and "sneaky" in item["message"]

    def test_a_copy_nothing_links_to_is_a_note(self, spec_home):
        install_zeta(spec_home)
        for folder in (".agents", ".claude"):
            entry = spec_home.home / folder / "skills" / "zeta"
            if entry.is_symlink():
                entry.unlink()
        code, items = items_of(spec_home)
        note = next(i for i in items if i["code"] == "orphan_vetted")
        assert code == 0 and note["severity"] == "note"
        assert "nothing links to it" in note["message"]

    def test_a_copy_with_no_lock_record_is_a_note(self, spec_home):
        _make_unrecorded_copy(spec_home)
        code, items = items_of(spec_home)
        note = next(i for i in items if i["code"] == "orphan_vetted")
        assert code == 0
        assert "no record" in note["message"]

    def test_a_linked_copy_with_no_lock_record_is_a_problem(self, spec_home):
        folder = _make_unrecorded_copy(spec_home)
        link(folder, spec_home.home / ".agents" / "skills", "zeta")
        code, items = items_of(spec_home)
        assert code == 1
        assert problems(items)[0]["code"] == "vetted_unrecorded"

    def test_a_shelved_copy_is_linked(self, spec_home):
        install_zeta(spec_home)
        spec_home.run("shelve", "zeta", "--shelf", "misc", "--yes")
        code, items = items_of(spec_home)
        assert code == 0 and "orphan_vetted" not in codes(items)

    def test_an_unreadable_lock_file_stops_the_vetted_checks_only(self, spec_home):
        install_zeta(spec_home)
        (spec_home.skillm_dir / "lock.json").write_text("{bad")
        code, items = items_of(spec_home)
        assert [i["code"] for i in problems(items)] == ["unreadable_state"]
        assert code == 1


def _make_unrecorded_copy(env: HomeEnv) -> Path:
    add_zeta(env)
    folder = write_skill(env.skillm_dir / "vetted" / "lib" / "zeta", "zeta", "x")
    for path in (folder / "SKILL.md", folder):
        path.chmod(path.stat().st_mode & ~0o222)
    return folder


class TestDoctorLeftovers:
    def test_a_skill_in_the_codex_folder_is_a_note(self, spec_home):
        old = write_skill(spec_home.home / ".codex" / "skills" / "old", "old", "Old")
        code, items = items_of(spec_home)
        note = next(i for i in items if i["code"] == "leftover")
        assert code == 0 and note["group"] == "leftovers" and note["severity"] == "note"
        assert note["skill"] == "old" and note["folder"] == str(old)

    def test_the_codex_system_folder_is_not_a_leftover(self, spec_home):
        write_skill(spec_home.home / ".codex" / "skills" / ".system" / "x", "x", "S")
        assert "leftover" not in codes(items_of(spec_home)[1])


class TestDoctorText:
    def test_problems_come_first_with_their_fix_and_notes_after(self, spec_home, capsys):
        link(spec_home.home / "nowhere", spec_home.home / ".agents" / "skills", "gone")
        assert actions_module.cmd_doctor() == 1
        out = capsys.readouterr().out
        assert out.index("1 problem(s):") < out.index("Notes (")
        assert "[links] broken link: global" in out
        assert "fix: skillm uninstall gone" in out
        assert "[duplicates] shared name: beta" in out

    def test_a_clean_machine_says_so(self, bare_home, capsys):
        bare_home.sources.mkdir(parents=True)
        assert actions_module.cmd_doctor() == 0
        assert "No problems found." in capsys.readouterr().out

    def test_an_error_is_written_after_the_text(self, spec_home, capsys):
        (spec_home.library / "empty-repo").mkdir()
        actions_module.cmd_doctor()
        err = capsys.readouterr().err
        assert json.loads(err.splitlines()[-1])["error"]["kind"] == "issues_found"


# --- the output standard ---


class TestOutputStandard:
    def test_the_tool_declares_json_for_a_pipe_and_path_differs(self, spec_home):
        index = json.loads(spec_home.run("schema").stdout)
        assert index["format_defaults"] == {"tty": "text", "non_tty": "json"}
        for name in ("list", "info", "doctor"):
            detail = json.loads(spec_home.run("schema", name).stdout)
            assert "format_defaults" not in detail  # it follows the tool-wide pair
            assert "conforming" not in detail
            assert detail["effects"] == "read_only"
        path = json.loads(spec_home.run("schema", "path").stdout)
        assert path["format_defaults"] == {"tty": "text", "non_tty": "text"}
        assert "conforming" not in path
        assert [a["name"] for a in path["args"]] == ["skill"]
        assert [f["name"] for f in path["flags"]] == ["from"]

    def test_path_prints_text_in_a_pipe(self, spec_home):
        assert spec_home.run("path", "alpha").stdout.startswith("/")

    def test_a_piped_info_error_is_the_object(self, spec_home):
        # stdout is a pipe, so the result defaults to JSON and the error is the object.
        result = spec_home.run("info", "nope")
        assert result.stdout == ""
        assert error_of(result)["kind"] == "not_found"

    def test_an_explicit_flag_after_the_command_works_too(self, spec_home):
        assert json.loads(spec_home.run("info", "alpha", "--json").stdout)["name"] == "alpha"

    def test_help_names_path_and_the_pipe_default(self, spec_home):
        text = " ".join(spec_home.run("--help").stdout.split())
        assert "path SKILL" in text
        assert "every command with a JSON result prints it when stdout is not" in text
        assert "`path` still prints its one line" in text
        assert spec_home.run("path", "--help").returncode == 0

    def test_main_in_process_prints_json_for_a_pipe(self, spec_home, capsys):
        assert app_module.main(["list", "gamma"]) == 0
        doc = json.loads(capsys.readouterr().out)
        assert [r["name"] for r in doc["skills"]] == ["gamma"]

    def test_the_prototype_text_helpers_are_gone(self):
        modules = seam.modules()
        for name in (
            "_list_installed",
            "_print_installed_table",
            "_collect_installed_rows",
            "_print_skill_detail",
            "_find_installations",
            "_report_doctor",
            "detect_agents",
        ):
            assert not any(hasattr(module, name) for module in modules), name


def test_the_real_home_is_never_read(spec_home, monkeypatch):
    """The reports read the fake home only: HOME is the scratch folder."""
    assert paths_module.get_paths().home == spec_home.home
    assert os.environ["HOME"] == str(spec_home.home)
