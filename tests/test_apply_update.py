"""Slice 10: `apply` and `update` (R27 to R27d, R31 to R31c, R46, R26a, R10j).

Upstream is a local bare repository; the network function `fetch_git_update` is
replaced by a local fetch (as `fetch_git_clone` is in the discovery tests), and the
stubs of the scan-gate tests stand in for the scanners. No test reaches the network,
OpenRouter or the real trash.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import send2trash

import seam
from conftest import HomeEnv, _git, write_skill
from seam import skillm
from skillm import app as app_module
from skillm.backend import apply as apply_backend
from skillm.backend import discovery as discovery_module
from skillm.backend import fsutil as fsutil_module
from skillm.backend import git as git_module
from skillm.backend import links as links_module
from skillm.backend import lock as lock_module
from skillm.backend import review as review_module
from skillm.backend import update as update_module
from skillm.backend import vetted as vetted_module
from skillm.backend.scan import gate as scan_gate_module
from skillm.commands import actions as actions_module
from skillm.core import errors as errors_module
from test_cli_standard import conforms, last_stderr_object
from test_scan_gate import (
    Gate,
    action_log,
    is_installed,
    lock_entry,
    nothing_installed,
    vetted_of,
)
from textrun import run_text

IN = "installed"
SH = "shelved"
LI = "library"


# --- Helpers ---


def decisions(env: HomeEnv, skills: dict[str, Any], **top: Any) -> str:
    path = env.scratch / "decisions.json"
    path.write_text(json.dumps({"skills": skills, **top}), encoding="utf-8")
    return str(path)


def raw_decisions(env: HomeEnv, text: str) -> str:
    path = env.scratch / "decisions.json"
    path.write_text(text, encoding="utf-8")
    return str(path)


def apply_args(env: HomeEnv, skills: dict[str, Any], *flags: str):
    return env.run("apply", decisions(env, skills), *flags)


def apply_text(env: HomeEnv, skills: dict[str, Any], *flags: str):
    """`apply` with stdout on a terminal: the text view (in a pipe it prints JSON)."""
    return run_text(env, "apply", decisions(env, skills), *flags)


def error_of(result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    return last_stderr_object(result.stderr)["error"]


def claude(env: HomeEnv, name: str) -> Path:
    return env.home / ".claude" / "skills" / name


def shared(env: HomeEnv, name: str) -> Path:
    return env.home / ".agents" / "skills" / name


def state_entries(env: HomeEnv) -> dict[str, Any]:
    state = env.skillm_dir / "shelves.json"
    return json.loads(state.read_text())["entries"] if state.is_file() else {}


def actions(env: HomeEnv, name: str) -> list[str]:
    return [r["action"] for r in action_log(env) if r["skill"] == name]


def snapshot(env: HomeEnv) -> dict[str, str]:
    """Every file and link under the home, with its content or link text. A clone's
    own git folder is left out: git's background upkeep and a fetch write there."""
    found: dict[str, str] = {}
    for top, dirs, files in os.walk(env.home):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in dirs + files:
            path = Path(top) / name
            if path.is_symlink():
                found[str(path)] = "link:" + os.readlink(path)
            elif path.is_file():
                found[str(path)] = path.read_text(errors="replace")
    return found


@pytest.fixture
def gate(spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch):
    yield Gate(spec_home, monkeypatch)


@pytest.fixture
def home(spec_home: HomeEnv, gate: Gate) -> HomeEnv:
    """The spec `<home>` with the gate stubs installed."""
    return spec_home


@pytest.fixture
def own(home: HomeEnv) -> HomeEnv:
    """`alpha` and `gamma` are own skills; `lib` holds delta, epsilon and beta."""
    return home


# --- apply: plan and --go (R27, R27a, R27c) ---


class TestApplyPlan:
    def test_a_plan_prints_one_line_per_change_and_changes_nothing(self, own):
        before = snapshot(own)
        result = apply_text(own, {"alpha": {"decision": IN}})
        assert result.returncode == 0
        lines = [ln for ln in result.stdout.splitlines() if ln.startswith("alpha:")]
        assert len(lines) == 2  # one per install folder
        assert "install into" in lines[0]
        assert snapshot(own) == before
        assert action_log(own) == []

    def test_json_plan_matches_the_schema(self, own):
        result = apply_args(own, {"alpha": {"decision": IN}}, "--json")
        schema = errors_module.COMMAND_META["apply"].output
        conforms(json.loads(result.stdout), schema)

    def test_go_with_dry_run_changes_nothing(self, own):
        before = snapshot(own)
        result = apply_args(own, {"alpha": {"decision": IN}}, "--go", "--dry-run")
        assert result.returncode == 0
        assert snapshot(own) == before

    def test_an_empty_file_plans_nothing(self, own):
        result = apply_text(own, {})
        assert result.returncode == 0
        assert "Nothing to change" in result.stdout

    def test_the_plan_without_go_does_not_run_the_layout_migration(self, bare_home):
        old = bare_home.home / ".agents" / "_library" / "old"
        write_skill(old, "old", "Old layout skill")
        result = apply_args(bare_home, {})
        assert result.returncode == 0
        assert old.is_dir()  # a preview moves nothing (R48)
        assert apply_args(bare_home, {}, "--go").returncode == 0
        assert not old.exists()  # --go writes, so the migration runs


class TestApplyGo:
    def test_installed_installs_into_the_global_install_folders(self, own):
        result = apply_args(own, {"alpha": {"decision": IN}}, "--go")
        assert result.returncode == 0, result.stderr
        assert is_installed(own, "alpha")
        assert actions(own, "alpha") == ["install", "install"]

    def test_a_second_run_plans_nothing_and_logs_nothing(self, own):
        skills = {"alpha": {"decision": IN}, "gamma": {"decision": SH, "shelf": "misc"}}
        assert apply_text(own, skills, "--go").returncode == 0
        logged = len(action_log(own))
        again = apply_text(own, skills)
        assert "Nothing to change" in again.stdout
        again = apply_text(own, skills, "--go")
        assert again.returncode == 0 and "Nothing to change" in again.stdout
        assert len(action_log(own)) == logged

    def test_shelved_uninstalls_and_shelves_on_the_topic(self, own):
        apply_args(own, {"alpha": {"decision": IN}}, "--go")
        result = apply_args(own, {"alpha": {"decision": SH, "shelf": "web"}}, "--go")
        assert result.returncode == 0, result.stderr
        assert nothing_installed(own, "alpha")
        assert state_entries(own)["alpha"]["topic"] == "web"
        assert (shared(own, "shelf-web") / "SKILL.md").is_file()
        assert {"uninstall", "shelve"} <= set(actions(own, "alpha"))

    def test_shelved_moves_a_skill_to_another_topic(self, own):
        apply_args(own, {"alpha": {"decision": SH, "shelf": "web"}}, "--go")
        result = apply_args(own, {"alpha": {"decision": SH, "shelf": "writing"}}, "--go")
        assert result.returncode == 0, result.stderr
        assert state_entries(own)["alpha"]["topic"] == "writing"

    def test_installed_takes_a_shelved_skill_off_its_shelf(self, own):
        apply_args(own, {"alpha": {"decision": SH, "shelf": "web"}}, "--go")
        result = apply_args(own, {"alpha": {"decision": IN}}, "--go")
        assert result.returncode == 0, result.stderr
        assert is_installed(own, "alpha")
        assert "alpha" not in state_entries(own)
        assert "unshelve" in actions(own, "alpha")

    def test_library_uninstalls_and_takes_the_skill_off_its_shelf(self, own):
        apply_args(
            own,
            {"alpha": {"decision": IN}, "gamma": {"decision": SH, "shelf": "w"}},
            "--go",
        )
        result = apply_args(own, {"alpha": {"decision": LI}, "gamma": {"decision": LI}}, "--go")
        assert result.returncode == 0, result.stderr
        assert nothing_installed(own, "alpha")
        assert state_entries(own) == {}
        assert not (shared(own, "shelf-w")).exists()

    def test_the_installer_column_still_sees_skillm(self, own):
        apply_args(
            own,
            {"alpha": {"decision": IN}, "gamma": {"decision": SH, "shelf": "w"}},
            "--go",
        )
        index, problems = review_module.index_action_log()
        assert not problems
        assert {"alpha", "gamma"} <= index.put_by_skillm

    def test_a_failed_decision_does_not_stop_the_others(self, own, monkeypatch):
        real = links_module.uninstall_from_folders

        def flaky(name, folders, **kw):
            if name == "alpha":
                raise OSError(5, "disk error")
            return real(name, folders, **kw)

        apply_args(own, {"alpha": {"decision": IN}, "gamma": {"decision": IN}}, "--go")
        monkeypatch.setattr(skillm, "uninstall_from_folders", flaky)
        errors_module.set_run_context(errors_module.RunContext())
        code = app_module.main(
            [
                "apply",
                decisions(own, {"alpha": {"decision": LI}, "gamma": {"decision": LI}}),
                "--go",
            ]
        )
        assert code == 1
        assert not is_installed(own, "gamma")  # done although alpha stopped
        assert is_installed(own, "alpha")
        monkeypatch.undo()
        again = apply_args(own, {"alpha": {"decision": LI}, "gamma": {"decision": LI}}, "--go")
        assert again.returncode == 0  # only the rest was planned and made
        assert nothing_installed(own, "alpha")

    def test_go_json_result_matches_the_schema(self, own):
        result = apply_args(own, {"alpha": {"decision": IN}}, "--go", "--json")
        data = json.loads(result.stdout)
        conforms(data, errors_module.COMMAND_META["apply"].output)
        assert data["go"] is True and data["failed"] == 0

    def test_the_saved_folder_keeps_a_rerun_valid(self, own):
        folder = str((own.sources / "own" / "alpha").resolve())
        skills = {"alpha": {"decision": IN, "folder": folder}}
        assert apply_text(own, skills, "--go").returncode == 0
        again = apply_text(own, skills, "--go")
        assert again.returncode == 0 and "Nothing to change" in again.stdout

    def test_members_other_than_the_documented_are_ignored(self, own):
        skills = {"alpha": {"decision": IN, "note": "x", "extra": [1]}}
        result = apply_args(own, skills, "--go")
        assert result.returncode == 0 and is_installed(own, "alpha")


# --- apply: library skills (R46, R10j, R10e) ---


class TestApplyLibrary:
    @pytest.mark.parametrize(
        ("command", "missing", "kind"),
        [
            ("install", "git", "operation_failed"),
            ("install", "skilljudge", "scan_failed"),
            ("install", "uvx", "scan_failed"),
            ("install", "lock", "operation_failed"),
            ("shelve", "lock", "operation_failed"),
            ("apply", "lock", "operation_failed"),
            ("confirm", "lock", "operation_failed"),
            ("update", "git", "operation_failed"),
        ],
    )
    def test_local_precondition_error_matches_preview(self, home, gate, command, missing, kind):
        """R4b, R10, R10i, R31c, R32: report local failures without running a scan."""
        path = home.scratch / "limited-bin"
        path.mkdir()
        tools = {
            "git": shutil.which("git"),
            "uvx": home.bin_dir / "uvx",
            "skilljudge": home.bin_dir / "skilljudge",
        }
        for tool, target in tools.items():
            if tool != missing:
                assert target is not None
                (path / tool).symlink_to(target)
        home.env["PATH"] = str(path)
        if missing == "lock":
            (home.skillm_dir / "lock.json").write_text("{")
        args = {
            "install": ("install", "epsilon"),
            "shelve": ("shelve", "epsilon", "--shelf", "web"),
            "apply": ("apply", decisions(home, {"epsilon": {"decision": IN}}), "--go"),
            "confirm": ("confirm", "epsilon"),
            "update": ("update", "lib"),
        }[command]
        before = snapshot(home)
        preview = home.run(*args, "--yes", "--json", "--dry-run")
        assert gate.calls() == []
        result = home.run(*args, "--yes", "--json")
        assert preview.returncode == result.returncode == 1
        assert error_of(preview) == error_of(result)
        assert error_of(preview)["kind"] == kind
        assert snapshot(home) == before

    def test_go_without_yes_changes_nothing_and_runs_no_scanner(self, home, gate):
        gate.uvx_passes("delta")
        before = snapshot(home)
        result = apply_args(home, {"delta": {"decision": IN}, "alpha": {"decision": IN}}, "--go")
        assert result.returncode == 1
        assert error_of(result)["kind"] == "confirmation_required"
        assert "ask the owner in this conversation" in error_of(result)["hint"]
        assert gate.calls() == []
        assert snapshot(home) == before  # alpha, an own skill, waited too

    def test_the_plan_without_go_needs_no_yes(self, home, gate):
        result = apply_text(home, {"delta": {"decision": IN}})
        assert result.returncode == 0 and "delta:" in result.stdout
        assert gate.calls() == []

    def test_with_yes_a_library_skill_goes_through_the_scans(self, home, gate):
        gate.uvx_passes("delta")
        result = apply_text(home, {"delta": {"decision": IN}}, "--go", "--yes")
        assert result.returncode == 0, result.stderr
        assert is_installed(home, "delta")
        assert len(gate.scans("delta")) == 1
        assert (vetted_of(home, "delta") / "SKILL.md").is_file()
        assert (claude(home, "delta").resolve()) == vetted_of(home, "delta").resolve()
        again = apply_text(home, {"delta": {"decision": IN}}, "--go", "--yes")
        assert "Nothing to change" in again.stdout
        assert len(gate.scans("delta")) == 1

    def test_shelved_library_skill_goes_through_the_scans(self, home, gate):
        gate.uvx_passes("delta")
        result = apply_text(home, {"delta": {"decision": SH, "shelf": "web"}}, "--go", "--yes")
        assert result.returncode == 0, result.stderr
        assert state_entries(home)["delta"]["folder"] == str(vetted_of(home, "delta"))
        assert len(gate.scans("delta")) == 1
        again = apply_text(home, {"delta": {"decision": SH, "shelf": "web"}}, "--go", "--yes")
        assert "Nothing to change" in again.stdout

    def test_library_decision_drops_the_vetted_copy(self, home, gate):
        gate.uvx_passes("delta")
        apply_args(home, {"delta": {"decision": IN}}, "--go", "--yes")
        result = apply_args(home, {"delta": {"decision": LI}}, "--go")  # no scan: no yes
        assert result.returncode == 0, result.stderr
        assert nothing_installed(home, "delta")
        assert not vetted_of(home, "delta").exists()

    def test_a_refused_skill_fails_the_run_and_the_others_go_on(self, home, gate):
        result = apply_args(
            home,
            {"delta": {"decision": IN}, "alpha": {"decision": IN}},
            "--go",
            "--yes",
        )
        assert result.returncode == 1  # the stub rule scanner refuses delta
        assert nothing_installed(home, "delta")
        assert is_installed(home, "alpha")
        assert "delta" in error_of(result)["message"] + error_of(result).get("hint", "")

    def test_a_flagged_result_waits_for_confirm_then_goes_with_the_flag(self, home, gate):
        first = apply_args(home, {"epsilon": {"decision": IN}}, "--go", "--yes")
        assert first.returncode == 1
        assert "skillm install --confirm=" in first.stderr
        assert nothing_installed(home, "epsilon")
        scans = len(gate.scans("epsilon"))
        second = apply_args(home, {"epsilon": {"decision": IN}}, "--go", "--yes", "--confirm")
        assert second.returncode == 0, second.stderr
        assert is_installed(home, "epsilon")
        assert len(gate.scans("epsilon")) == scans  # the stored result was reused

    def test_a_block_is_never_confirmed_by_the_flag(self, home, gate):
        gate.uvx_passes("delta")
        gate.judge("delta", verdict="block")
        result = apply_args(home, {"delta": {"decision": IN}}, "--go", "--yes", "--confirm")
        assert result.returncode == 1
        assert nothing_installed(home, "delta")

    def test_eu_goes_to_the_model_scan(self, home, gate):
        gate.uvx_passes("delta")
        apply_args(home, {"delta": {"decision": IN}}, "--go", "--yes", "--eu")
        args = gate.scans("delta")[0]["args"]
        assert args[args.index("--base-url") + 1] == "https://eu.openrouter.ai"


# --- apply: real folders, the rescued folder, the trash (R27b, R41) ---


def real_folder(env: HomeEnv, name: str, where: str = "claude") -> Path:
    base = env.home / ".claude" / "skills" if where == "claude" else env.home / ".agents" / "skills"
    return write_skill(base / name, name, f"Copy-only {name}")


class TestApplyTrash:
    def test_a_copy_only_skill_is_rescued_then_trashed(self, own, gate):
        real_folder(own, "solo")
        result = apply_args(own, {"solo": {"decision": LI}}, "--go")
        assert result.returncode == 0, result.stderr
        assert not claude(own, "solo").exists()
        rescued = own.skillm_dir / "rescued" / "solo"
        assert (rescued / "SKILL.md").is_file()
        assert claude(own, "solo") in own.trashed_sources()
        assert gate.calls() == []  # a rescued skill is the owner's own: never scanned
        found = discovery_module.find_all_by_name("solo")
        assert [s.source for s in found] == ["local"]  # not third-party
        assert "apply" in actions(own, "solo")

    def test_the_rescue_copy_is_made_before_the_trash(self, own):
        real_folder(own, "solo")
        apply_args(own, {"solo": {"decision": LI}}, "--go")
        assert len(own.trashed_sources()) == 1
        # the trash holds the original; the copy stayed behind
        trashed = own.trashed_file(claude(own, "solo"))
        assert trashed is not None and (trashed / "SKILL.md").is_file()
        assert (own.skillm_dir / "rescued" / "solo" / "SKILL.md").is_file()

    def test_shelving_a_copy_only_skill_shelves_the_rescued_copy(self, own):
        real_folder(own, "solo")
        real_folder(own, "solo", "shared")
        result = apply_args(own, {"solo": {"decision": SH, "shelf": "web"}}, "--go")
        assert result.returncode == 0, result.stderr
        assert not claude(own, "solo").exists() and not shared(own, "solo").exists()
        folder = state_entries(own)["solo"]["folder"]
        assert folder == str((own.skillm_dir / "rescued" / "solo").resolve())

    def test_installed_leaves_a_real_folder_alone(self, own):
        real_folder(own, "solo")
        result = apply_args(own, {"solo": {"decision": IN}}, "--go")
        assert result.returncode == 0
        assert claude(own, "solo").is_dir() and own.trashed_sources() == []

    def test_a_real_folder_with_a_source_behind_it_is_trashed_without_a_rescue(self, own):
        real_folder(own, "alpha")  # `alpha` also exists in the sources
        result = apply_args(own, {"alpha": {"decision": LI}}, "--go")
        assert result.returncode == 0, result.stderr
        assert not (own.skillm_dir / "rescued").exists()
        assert not claude(own, "alpha").exists()

    def test_preview_of_go_refuses_an_unsafe_managed_folder(self, own):
        """R4b: apply --go checks managed paths in both modes."""
        (own.library / "linked-clone").symlink_to(own.sources)
        decisions = {"alpha": {"decision": IN}}
        before = snapshot(own)
        result = apply_args(own, decisions, "--go")
        preview = apply_args(own, decisions, "--go", "--dry-run")
        assert result.returncode == preview.returncode == 1
        assert result.stderr == preview.stderr
        assert "Refusing to write" in result.stderr
        assert snapshot(own) == before

    def test_a_failed_trash_is_finished_by_a_rerun(self, own, monkeypatch, capsys):
        real_folder(own, "solo")
        original = send2trash.send2trash

        def fail(_path: str) -> None:
            raise OSError("trash is unavailable")

        monkeypatch.setattr(send2trash, "send2trash", fail)
        path = decisions(own, {"solo": {"decision": LI}})
        assert actions_module.cmd_apply(file=path, go=True, eu=False, confirm=False) == 1
        err = capsys.readouterr().err
        assert err.count("trash is unavailable") == 1
        assert "'solo': could not send" in err
        assert claude(own, "solo").is_dir()  # still there
        assert (own.skillm_dir / "rescued" / "solo" / "SKILL.md").is_file()
        monkeypatch.setattr(send2trash, "send2trash", original)
        assert actions_module.cmd_apply(file=path, go=True, eu=False, confirm=False) == 0
        assert not claude(own, "solo").exists()
        assert actions_module.cmd_apply(file=path, go=True, eu=False, confirm=False) == 0
        assert "Nothing to change" in capsys.readouterr().out

    def test_a_different_copy_in_the_rescued_folder_blocks_the_trash(self, own):
        real_folder(own, "solo")
        write_skill(own.skillm_dir / "rescued" / "solo", "solo", "Another solo")
        result = apply_args(own, {"solo": {"decision": LI}}, "--go")
        assert result.returncode == 1
        assert claude(own, "solo").is_dir()
        assert own.trashed_sources() == []

    def test_a_folder_that_is_no_skill_is_not_trashed_for_a_shelf(self, own):
        folder = claude(own, "junk")
        folder.mkdir(parents=True)
        (folder / "notes.txt").write_text("not a skill")
        result = apply_args(own, {"junk": {"decision": SH, "shelf": "web"}}, "--go")
        assert result.returncode != 0
        assert folder.is_dir()

    def test_a_leftover_goes_to_the_trash_under_library(self, own):
        left = write_skill(own.home / ".codex" / "skills" / "old", "old", "Old one")
        result = apply_args(own, {"old": {"decision": LI}}, "--go")
        assert result.returncode == 0, result.stderr
        assert not left.exists()
        assert (own.skillm_dir / "rescued" / "old" / "SKILL.md").is_file()
        assert "leftover_remove" in actions(own, "old")

    def test_a_leftover_link_logs_its_target_before_removing_it_r26a(
        self, own: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        target = write_skill(own.home / "external" / "old", "old", "Old one")
        link = own.home / ".codex" / "skills" / "old"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target, target_is_directory=True)
        append_log = apply_backend.append_action_log

        def log_before_remove(action, skill, folder, logged_target, when=None):
            assert link.is_symlink()
            assert (action, skill, folder, logged_target) == (
                "leftover_remove",
                "old",
                link.parent,
                str(target),
            )
            append_log(action, skill, folder, logged_target, when)

        monkeypatch.setattr(apply_backend, "append_action_log", log_before_remove)
        notes: list[str] = []

        assert (
            apply_backend._trash_entry("old", link, action="leftover_remove", notes=notes) is None
        )

        assert not os.path.lexists(link)
        assert (target / "SKILL.md").is_file()
        assert action_log(own)[-1]["target"] == str(target)

    def test_a_leftover_name_that_is_a_skill_follows_the_tier_rules_only(self, own):
        folder = own.home / ".codex" / "skills"
        folder.mkdir(parents=True)
        link = folder / "alpha"
        link.symlink_to(own.sources / "own" / "alpha")
        result = apply_args(own, {"alpha": {"decision": LI}}, "--go")
        assert result.returncode == 0
        assert link.is_symlink()  # `alpha` is a skill: its own tier rules, no leftover change

    def test_a_leftover_only_name_under_shelved_plans_nothing_r27(self, own):
        left = write_skill(own.home / ".codex" / "skills" / "old", "old", "Old one")
        plan = json.loads(apply_args(own, {"old": {"decision": SH, "shelf": "web"}}).stdout)
        assert [c for item in plan["plan"] for c in item["changes"]] == []
        result = apply_args(own, {"old": {"decision": SH, "shelf": "web"}}, "--go")
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["failed"] == 0
        assert left.is_dir() and "old" not in state_entries(own)
        assert actions(own, "old") == []

    def test_a_planned_uninstall_without_a_skill_is_never_reported_done_r27(self, own):
        link = claude(own, "ghost")
        link.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(own.home / "nowhere", link)
        result = apply_args(own, {"ghost": {"decision": SH, "shelf": "web"}}, "--go")
        failed = json.loads(result.stdout)["failed"]
        assert failed == 1 or not os.path.lexists(link)  # done, or said it was not


# --- apply: the decisions file (R27d) ---


class TestApplyFile:
    @pytest.mark.parametrize(
        "text",
        [
            "",
            "{",
            "[]",
            "null",
            '{"skills": []}',
            "{}",
            '{"skills": 3}',
            '{"skills": {"alpha": {"decision": "installed"}, "alpha": {"decision": "library"}}}',
        ],
    )
    def test_a_file_that_is_no_decisions_object_exits_2(self, own, text):
        before = snapshot(own)
        result = own.run("apply", raw_decisions(own, text), "--go")
        assert result.returncode == 2
        assert error_of(result)["kind"] == "invalid_input"
        assert snapshot(own) == before

    def test_a_missing_file_exits_2(self, own):
        result = own.run("apply", str(own.scratch / "nope.json"))
        assert result.returncode == 2 and "does not exist" in error_of(result)["message"]

    def test_an_oversize_file_exits_2(self, own):
        big = '{"skills": {}, "pad": "' + "x" * (review_module.RECORD_MAX_BYTES + 10) + '"}'
        result = own.run("apply", raw_decisions(own, big))
        assert result.returncode == 2

    def test_a_folder_in_place_of_the_file_exits_2(self, own):
        assert own.run("apply", str(own.scratch)).returncode == 2

    @pytest.mark.parametrize(
        ("entry", "needle"),
        [
            ({"decision": "remove"}, "decision must be one of"),
            ({"decision": 3}, "decision must be one of"),
            ({}, "decision must be one of"),
            ("installed", "not an object"),
            ({"decision": SH}, "valid `shelf` topic"),
            ({"decision": SH, "shelf": "Web Site"}, "valid `shelf` topic"),
            ({"decision": SH, "shelf": 4}, "valid `shelf` topic"),
            ({"decision": IN, "folder": "relative/path"}, "absolute path"),
            ({"decision": IN, "folder": 7}, "absolute path"),
            ({"decision": IN, "folder": "/somewhere/else"}, "another folder"),
        ],
    )
    def test_a_bad_entry_exits_2_names_itself_and_changes_nothing(self, own, entry, needle):
        before = snapshot(own)
        skills = {"alpha": entry, "gamma": {"decision": IN}}
        result = apply_args(own, skills, "--go")
        assert result.returncode == 2
        error = error_of(result)
        assert error["kind"] == "invalid_input"
        assert "alpha:" in error["hint"] and needle in error["hint"]
        assert "gamma" not in error["hint"]  # the good entry is not named
        assert snapshot(own) == before  # gamma was not installed either

    def test_an_unknown_name_is_refused(self, own):
        result = apply_args(own, {"nosuch": {"decision": IN}})
        assert result.returncode == 2 and "nosuch" in error_of(result)["hint"]

    @pytest.mark.parametrize("name", ["../evil", "a/b", ".hidden", "", "x" * 300])
    def test_a_name_that_is_no_folder_name_is_refused(self, own, name):
        result = apply_args(own, {name: {"decision": LI}}, "--go")
        assert result.returncode == 2
        assert "not a skill folder name" in error_of(result)["hint"]

    def test_a_shared_name_is_refused_with_its_folders(self, own):
        result = apply_args(own, {"beta": {"decision": IN}}, "--go")
        assert result.returncode == 2
        hint = error_of(result)["hint"]
        assert "shared" in hint
        assert str(own.sources / "own" / "beta") in hint
        assert str(own.library / "lib" / "beta") in hint
        context = error_of(result)["context"]["bad_entries"][0]
        assert len(context["folders"]) == 2

    def test_a_name_that_now_resolves_elsewhere_is_refused(self, own):
        saved = str((own.sources / "own" / "alpha").resolve())
        # `alpha` is installed from `own`; now another skill takes the name over
        apply_args(own, {"alpha": {"decision": IN, "folder": saved}}, "--go")
        write_skill(own.sources / "alpha", "alpha", "Another alpha")
        result = apply_args(own, {"alpha": {"decision": LI, "folder": saved}}, "--go")
        assert result.returncode == 2
        assert is_installed(own, "alpha")

    def test_a_generated_shelf_is_no_skill_to_decide_on(self, own):
        apply_args(own, {"alpha": {"decision": SH, "shelf": "web"}}, "--go")
        result = apply_args(own, {"shelf-web": {"decision": LI}}, "--go")
        assert result.returncode == 2 and "generated shelf" in error_of(result)["hint"]

    def test_a_topic_that_clashes_with_a_skill_is_refused(self, own):
        write_skill(own.sources / "shelf-web", "shelf-web", "Clash")
        result = apply_args(own, {"alpha": {"decision": SH, "shelf": "web"}})
        assert result.returncode == 2

    def test_every_bad_entry_is_named_and_the_list_is_capped(self, own):
        skills = {f"nosuch{i}": {"decision": IN} for i in range(80)}
        result = apply_args(own, skills)
        assert result.returncode == 2
        error = error_of(result)
        assert len(error["context"]["bad_entries"]) == 80
        assert "and 30 more" in error["hint"]

    def test_control_characters_in_names_show_as_text(self, own):
        result = apply_args(own, {"x\u001b[31m": {"decision": IN}})
        assert result.returncode == 2
        assert "\u001b" not in result.stderr


# --- update: helpers ---


def local_fetch(clone: Path) -> tuple[bool, str]:
    """The network function of the tests: a real fetch from a local bare upstream."""
    done = subprocess.run(
        [
            "git",
            "-c",
            "protocol.file.allow=always",
            "-C",
            str(clone),
            "fetch",
            "--no-tags",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode == 0, done.stderr.strip()


def git_out(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


class Upstream:
    """A bare upstream for the `lib` clone, and a work clone to change it through."""

    def __init__(self, env: HomeEnv) -> None:
        self.env = env
        self.lib = env.library / "lib"
        self.bare = env.scratch / "upstream.git"
        self.work = env.scratch / "work"
        subprocess.run(["git", "clone", "-q", "--bare", str(self.lib), str(self.bare)], check=True)
        branch = git_out(self.lib, "rev-parse", "--abbrev-ref", "HEAD")
        _git(self.lib, "remote", "add", "origin", str(self.bare))
        _git(self.lib, "fetch", "-q", "origin")
        _git(self.lib, "branch", f"--set-upstream-to=origin/{branch}")
        subprocess.run(["git", "clone", "-q", str(self.bare), str(self.work)], check=True)

    def commit(self, files: dict[str, str | None], message: str = "change") -> None:
        for rel, text in files.items():
            path = self.work / rel
            if text is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        _git(self.work, "add", "-A")
        _git(self.work, "commit", "-q", "-m", message)

    def push(self, *, force: bool = False) -> None:
        _git(self.work, "push", "-q", *(["--force"] if force else []), "origin", "HEAD")

    def change(self, files: dict[str, str | None]) -> None:
        self.commit(files)
        self.push()

    def head(self) -> str:
        return git_out(self.lib, "rev-parse", "HEAD")

    def upstream_head(self) -> str:
        return git_out(self.bare, "rev-parse", "HEAD")


def skill_text(name: str, body: str = "changed") -> str:
    return f"---\nname: {name}\ndescription: Library skill {name}\n---\n\n# {name}\n{body}\n"


@pytest.fixture
def up(home: HomeEnv, monkeypatch: pytest.MonkeyPatch) -> Upstream:
    monkeypatch.setattr(skillm, "fetch_git_update", local_fetch)
    return Upstream(home)


def run_update(capsys, *argv: str) -> tuple[int, str, str]:
    """`update` in process with stdout on a terminal: the text view (JSON in a pipe)."""
    with mock.patch.object(sys.stdout, "isatty", return_value=True, create=True):
        code = app_module.main(["update", *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def update_json(capsys, *argv: str) -> tuple[int, dict[str, Any]]:
    code, out, _ = run_update(capsys, *argv, "--json")
    return code, (json.loads(out) if out.strip() else {})


def install_delta(env: HomeEnv, gate: Gate) -> None:
    gate.uvx_passes("delta")
    result = env.run("install", "delta", "--from", "lib", "--yes")
    assert result.returncode == 0, result.stderr
    gate.set(uvx_refuse=[])


def installed_text(env: HomeEnv, name: str) -> str:
    return (shared(env, name) / "SKILL.md").read_text()


# --- update: R31 scenarios ---


class TestUpdateScenarios:
    def test_a_changed_skill_that_fails_the_scan_keeps_its_old_files(self, home, gate, up, capsys):
        install_delta(home, gate)
        old = installed_text(home, "delta")
        gate.set(uvx_refuse=["delta"])
        up.change({"delta/SKILL.md": skill_text("delta")})
        code, out, err = run_update(capsys, "lib", "--yes")
        assert code == 1
        assert installed_text(home, "delta") == old
        assert "delta" in out + err
        assert up.head() == up.upstream_head()  # the clone itself moved
        assert (
            "bad" not in old
            and "changed" in (home.library / "lib" / "delta" / "SKILL.md").read_text()
        )

    def test_an_unconfirmed_warn_waits_and_a_confirm_lets_the_next_update_through(
        self, home, gate, up, capsys
    ):
        install_delta(home, gate)
        old = installed_text(home, "delta")
        up.change({"delta/SKILL.md": skill_text("delta")})
        gate.judge("delta", verdict="warn")
        code, out, err = run_update(capsys, "lib", "--yes")
        assert code == 1
        assert installed_text(home, "delta") == old
        # the confirm command is printed on a line of its own, and it is `confirm`
        assert "skillm confirm --yes -- delta " in out + err
        assert home.run("confirm", "delta", "--yes").returncode == 0
        scans = len(gate.scans("delta"))
        code, data = update_json(capsys, "lib", "--yes")
        assert code == 0
        assert data["clones"][0]["status"] == "up_to_date"  # no new upstream commit
        assert data["clones"][0]["skills"][0]["status"] == "replaced"
        assert "changed" in installed_text(home, "delta")
        assert len(gate.scans("delta")) == scans  # the stored result was reused

    def test_a_changed_skill_that_now_warns_is_kept_with_its_findings(self, home, gate, up, capsys):
        install_delta(home, gate)
        up.change({"delta/SKILL.md": skill_text("delta")})
        gate.judge("delta", verdict="warn", findings=["odd network call"])
        code, out, err = run_update(capsys, "lib", "--yes")
        assert code == 1
        assert "odd network call" in out + err
        lock = lock_entry("delta")
        assert lock is not None and lock.vetted is not None
        assert lock.model_scan is not None and lock.model_scan.verdict == "warn"

    def test_a_pass_replaces_the_vetted_copy_that_every_link_shows(self, home, gate, up, capsys):
        install_delta(home, gate)
        up.change({"delta/SKILL.md": skill_text("delta"), "delta/extra.md": "more\n"})
        code, data = update_json(capsys, "lib", "--yes")
        assert code == 0
        skill = data["clones"][0]["skills"][0]
        assert skill["status"] == "replaced"
        assert skill["changed_files"] == ["SKILL.md", "extra.md"]
        for folder in (shared(home, "delta"), claude(home, "delta")):
            assert (folder / "extra.md").read_text() == "more\n"
        lock = lock_entry("delta")
        assert lock is not None and lock.vetted is not None
        assert vetted_module.check_vetted_copy(vetted_of(home, "delta"), lock.vetted.sha256) == "ok"

    def test_update_rescans_only_what_changed(self, home, gate, up, capsys):
        install_delta(home, gate)
        assert home.run("install", "epsilon", "--yes", "--confirm").returncode == 1
        up.change({"delta/SKILL.md": skill_text("delta")})
        before = len(gate.scans())
        run_update(capsys, "lib", "--yes")
        assert [Path(c["args"][1]).name for c in gate.scans()[before:]] == ["delta"]

    def test_a_shelved_skill_is_updated_too(self, home, gate, up, capsys):
        gate.uvx_passes("delta")
        assert home.run("shelve", "delta", "--shelf", "web", "--yes").returncode == 0
        gate.set(uvx_refuse=[])
        up.change({"delta/SKILL.md": skill_text("delta")})
        code, _, _ = run_update(capsys, "lib", "--yes")
        assert code == 0
        assert "changed" in (vetted_of(home, "delta") / "SKILL.md").read_text()

    def test_an_installed_skill_that_is_not_installed_any_more_is_not_scanned(
        self, home, gate, up, capsys
    ):
        install_delta(home, gate)
        assert home.run("uninstall", "delta").returncode == 0  # D78: no vetted copy left
        up.change({"delta/SKILL.md": skill_text("delta")})
        before = len(gate.scans())
        code, _, _ = run_update(capsys, "lib")
        assert code == 0 and len(gate.scans()) == before


# --- update: R31, R31a, R31c, R46 ---


class TestUpdateRules:
    def test_without_yes_a_changed_skill_moves_nothing(self, home, gate, up, capsys):
        install_delta(home, gate)
        old, head = installed_text(home, "delta"), up.head()
        up.change({"delta/SKILL.md": skill_text("delta")})
        scans, rule_scans = len(gate.scans()), len(gate.rule_scans())
        code, _, err = run_update(capsys, "lib")
        assert code == 1
        assert last_stderr_object(err)["error"]["kind"] == "confirmation_required"
        assert "ask the owner in this conversation" in err
        assert up.head() == head  # the clone did not move
        assert installed_text(home, "delta") == old
        assert (len(gate.scans()), len(gate.rule_scans())) == (scans, rule_scans)

    def test_the_refusal_after_a_confirm_names_the_stored_result_r46(self, home, gate, up, capsys):
        install_delta(home, gate)
        up.change({"delta/SKILL.md": skill_text("delta")})
        gate.judge("delta", verdict="warn")
        assert run_update(capsys, "lib", "--yes")[0] == 1  # stores the warn, keeps old
        assert home.run("confirm", "delta", "--yes").returncode == 0
        scans = len(gate.scans("delta"))
        code, _, err = run_update(capsys, "lib")
        error = last_stderr_object(err)["error"]
        assert code == 1 and error["kind"] == "confirmation_required"
        (line,) = error["context"]["would_change"]
        assert line.startswith("delta (from lib): ")
        assert "a stored warn covers these files" in line
        assert "would be scanned again" not in error["context"]["cost"]
        assert len(gate.scans("delta")) == scans  # a refusal scans nothing

    def test_a_stored_pass_for_the_new_files_is_no_paid_scan_r46(self, home, gate, up, capsys):
        install_delta(home, gate)
        up.change({"delta/SKILL.md": skill_text("delta")})
        gate.judge("delta", verdict="warn")
        run_update(capsys, "lib", "--yes")
        with lock_module.locked_lock() as lock:
            scan = lock.skills["lib/delta"].model_scan
            assert scan is not None
            scan.verdict = "pass"
        code, _, err = run_update(capsys, "lib")
        error = last_stderr_object(err)["error"]
        assert code == 1 and error["kind"] == "confirmation_required"
        assert error["context"]["cost"].startswith("0 of 1 skill(s) need a paid")
        assert "a stored pass covers these files" in error["context"]["would_change"][0]

    def test_a_changed_skill_without_a_stored_result_is_a_paid_scan_r46(
        self, home, gate, up, capsys
    ):
        install_delta(home, gate)
        up.change({"delta/SKILL.md": skill_text("delta")})
        code, _, err = run_update(capsys, "lib")
        error = last_stderr_object(err)["error"]
        assert code == 1
        assert error["context"]["cost"].startswith("1 of 1 skill(s) need a paid")
        assert "needs a paid model scan" in error["context"]["would_change"][0]

    def test_without_a_changed_skill_no_yes_is_needed(self, home, gate, up, capsys):
        install_delta(home, gate)
        up.change({"epsilon/SKILL.md": skill_text("epsilon")})  # not installed
        code, data = update_json(capsys, "lib")
        assert code == 0
        assert data["clones"][0]["status"] == "moved"
        assert up.head() == up.upstream_head()

    def test_a_clone_with_no_change_is_up_to_date_and_still_compared(self, home, gate, up, capsys):
        install_delta(home, gate)
        code, out, _ = run_update(capsys, "lib")
        assert code == 0 and "lib: up to date" in out
        up.change({"delta/SKILL.md": skill_text("delta")})
        gate.judge("delta", verdict="warn")
        assert run_update(capsys, "lib", "--yes")[0] == 1  # the clone moved, the copy stayed
        code, data = update_json(capsys, "lib", "--dry-run")
        clone = data["clones"][0]
        assert clone["status"] == "up_to_date"  # nothing new upstream
        assert [(s["skill"], s["status"]) for s in clone["skills"]] == [("delta", "changed")]
        assert clone["skills"][0]["changed_files"] == ["SKILL.md"]

    def test_a_fetch_failure_names_the_clone_and_changes_nothing(
        self, home, gate, up, monkeypatch, capsys
    ):
        install_delta(home, gate)
        up.change({"delta/SKILL.md": skill_text("delta")})
        head, before = up.head(), snapshot(home)
        monkeypatch.setattr(skillm, "fetch_git_update", lambda c: (False, "no route"))
        code, _, err = run_update(capsys, "lib", "--yes")
        assert code == 1
        assert "lib" in err and "no route" in err
        assert up.head() == head
        assert snapshot(home) == before

    def test_one_failed_clone_does_not_stop_the_others(self, home, gate, up, monkeypatch, capsys):
        other = home.library / "other"
        write_skill(other / "zeta", "zeta", "Zeta")
        _git(other, "init", "-q")
        _git(other, "add", "-A")
        _git(other, "commit", "-q", "-m", "x")
        up.change({"epsilon/SKILL.md": skill_text("epsilon")})

        def fetch(clone: Path) -> tuple[bool, str]:
            return (False, "boom") if clone.name == "other" else local_fetch(clone)

        monkeypatch.setattr(skillm, "fetch_git_update", fetch)
        code, data = update_json(capsys)
        by_name = {c["clone"]: c for c in data["clones"]}
        assert code == 1
        assert by_name["other"]["status"] == "failed"
        assert by_name["lib"]["status"] == "moved"

    def test_the_real_fetch_refuses_a_local_remote(self, home, gate, capsys):
        Upstream(home)  # `lib` now follows a local path, which update must not use
        code, _, err = run_update(capsys, "lib")
        assert code == 1 and "lib" in err and "git fetch failed" in err

    def test_dry_run_lists_clones_and_changed_files_and_moves_nothing(self, home, gate, up, capsys):
        install_delta(home, gate)
        up.change({"delta/SKILL.md": skill_text("delta"), "delta/new.md": "x\n"})
        before, head = snapshot(home), up.head()
        scans, rule_scans = len(gate.scans()), len(gate.rule_scans())
        code, out, _ = run_update(capsys, "--dry-run")
        assert code == 0
        assert "lib: would move" in out
        assert "delta: changed (SKILL.md, new.md)" in out
        assert up.head() == head
        # the fetch only brings objects into the clone's own git folder (R31c)
        assert snapshot(home) == before
        assert (len(gate.scans()), len(gate.rule_scans())) == (scans, rule_scans)

    def test_preview_of_an_unmoved_clone_checks_local_scan_tools(
        self, home, gate, up, capsys, monkeypatch
    ):
        """R31c, R4b: a local failure blocks refreshing a copy when HEAD already matches."""
        install_delta(home, gate)
        up.change({"delta/SKILL.md": skill_text("delta")})
        assert local_fetch(up.lib)[0]
        _git(up.lib, "reset", "--hard", "@{upstream}")
        tools = home.scratch / "git-only"
        tools.mkdir()
        git = shutil.which("git")
        assert git is not None
        (tools / "git").symlink_to(git)
        monkeypatch.setenv("PATH", str(tools))
        before = snapshot(home)
        preview, _, preview_error = run_update(capsys, "lib", "--dry-run")
        actual, _, actual_error = run_update(capsys, "lib", "--yes")
        assert preview == actual == 1
        assert last_stderr_object(preview_error) == last_stderr_object(actual_error)
        assert snapshot(home) == before

    def test_dry_run_needs_no_yes_and_shows_json(self, home, gate, up, capsys):
        install_delta(home, gate)
        up.change({"delta/SKILL.md": skill_text("delta")})
        code, data = update_json(capsys, "--dry-run")
        assert code == 0 and data["dry_run"] is True
        assert data["clones"][0]["status"] == "would_move"
        conforms(data, errors_module.COMMAND_META["update"].output)

    def test_an_upstream_that_rewrites_history_is_followed(self, home, gate, up, capsys):
        install_delta(home, gate)
        up.change({"delta/SKILL.md": skill_text("delta", "first")})
        assert run_update(capsys, "lib", "--yes")[0] == 0
        _git(up.work, "reset", "-q", "--hard", "HEAD~1")
        up.commit({"delta/SKILL.md": skill_text("delta", "rewritten")}, "rewrite")
        up.push(force=True)
        code, data = update_json(capsys, "lib", "--yes")
        assert code == 0, data
        assert up.head() == up.upstream_head()
        assert "rewritten" in installed_text(home, "delta")
        assert "first" not in installed_text(home, "delta")

    def test_a_skill_taken_out_of_the_clone_keeps_its_vetted_copy(self, home, gate, up, capsys):
        install_delta(home, gate)
        up.change({"delta/SKILL.md": None})
        code, data = update_json(capsys, "lib", "--yes")
        assert code == 0
        assert data["clones"][0]["skills"][0]["status"] == "gone"
        assert (vetted_of(home, "delta") / "SKILL.md").is_file()

    def test_force_takes_the_new_files_without_a_scan(self, home, gate, up, capsys):
        install_delta(home, gate)
        up.change({"delta/SKILL.md": skill_text("delta")})
        gate.set(uvx_refuse=["delta"])
        scans = len(gate.scans())
        code, _, _ = run_update(capsys, "lib", "--yes", "--force")
        assert code == 0 and len(gate.scans()) == scans
        assert "changed" in installed_text(home, "delta")

    def test_eu_goes_to_the_model_scan(self, home, gate, up, capsys):
        install_delta(home, gate)
        up.change({"delta/SKILL.md": skill_text("delta")})
        run_update(capsys, "lib", "--yes", "--eu")
        args = gate.scans("delta")[-1]["args"]
        assert args[args.index("--base-url") + 1] == "https://eu.openrouter.ai"

    def test_the_action_log_records_the_move_and_the_replaced_copy(self, home, gate, up, capsys):
        install_delta(home, gate)
        up.change({"delta/SKILL.md": skill_text("delta")})
        run_update(capsys, "lib", "--yes")
        updates = [r for r in action_log(home) if r["action"] == "update"]
        assert {r["skill"] for r in updates} == {"lib", "delta"}
        move = next(r for r in updates if r["skill"] == "lib")
        assert move["target"].endswith(up.head())
        copy = next(r for r in updates if r["skill"] == "delta")
        assert copy["target"] == str(vetted_of(home, "delta"))

    def test_an_unknown_or_non_git_repo_is_refused(self, home, up, capsys):
        code, _, err = run_update(capsys, "nosuch")
        assert code == 1 and last_stderr_object(err)["error"]["kind"] == "not_found"
        write_skill(home.library / "solo", "solo", "Downloaded")
        code, _, err = run_update(capsys, "solo")
        assert code == 1
        assert last_stderr_object(err)["error"]["kind"] == "precondition_failed"
        code, _, err = run_update(capsys, "../x")
        assert code == 2

    def test_downloaded_skills_are_left_out_of_a_full_update(self, home, up, capsys):
        write_skill(home.library / "solo", "solo", "Downloaded")
        code, data = update_json(capsys)
        assert code == 0
        assert [c["clone"] for c in data["clones"]] == ["lib"]

    def test_an_empty_library_is_not_an_error(self, bare_home, capsys):
        code, out, _ = run_update(capsys)
        assert code == 0 and "No git clones" in out

    def test_a_clone_config_that_runs_a_program_is_refused(self, home, gate, up, capsys):
        _git(home.library / "lib", "config", "filter.x.smudge", "cat")
        code, _, err = run_update(capsys, "lib", "--yes")
        assert code == 1 and "filter.x.smudge" in err

    def test_a_clone_config_that_allows_another_protocol_is_refused(self, home, gate, up, capsys):
        _git(home.library / "lib", "config", "protocol.http.allow", "always")
        code, _, err = run_update(capsys, "lib", "--yes")
        assert code == 1 and "protocol.http.allow" in err

    def test_the_clone_stays_put_when_the_move_fails(self, home, gate, up, monkeypatch, capsys):
        install_delta(home, gate)
        up.change({"delta/SKILL.md": skill_text("delta")})
        head = up.head()
        real = git_module._git_out

        def failing(root, args, deadline):
            if args[0] == "reset":
                raise fsutil_module.CopyError("reset refused")
            return real(root, args, deadline)

        monkeypatch.setattr(skillm, "_git_out", failing)
        code, _, err = run_update(capsys, "lib", "--yes")
        assert code == 1 and "reset refused" in err
        assert up.head() == head


# --- update: the fetch itself ---


class FakeProc:
    pid = 4242
    returncode = 0

    def communicate(self) -> tuple[bytes, bytes]:
        return b"", b""


class TestFetchGitUpdate:
    def capture(self, monkeypatch) -> dict[str, Any]:
        seen: dict[str, Any] = {}

        def popen(args, **kw):
            seen.update(args=list(args), **kw)
            return FakeProc()

        monkeypatch.setattr(git_module.subprocess, "Popen", popen)
        return seen

    def test_the_fetch_is_hardened(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i /owner/key")
        seen = self.capture(monkeypatch)
        assert update_module.fetch_git_update(tmp_path) == (True, "")
        args = seen["args"]
        for needed in (
            "protocol.allow=never",
            "protocol.file.allow=never",
            "protocol.ext.allow=never",
            f"core.hooksPath={os.devnull}",
            "core.fsmonitor=false",
            "--no-recurse-submodules",
            "--no-tags",
        ):
            assert needed in args
        assert args[args.index("fetch") - 1] == str(tmp_path)
        assert "--depth=1" not in args  # a full clone stays full
        env = seen["env"]
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert "GIT_CONFIG_COUNT" not in env
        assert env["GIT_SSH_COMMAND"] == "ssh -i /owner/key"
        assert seen["stdin"] == subprocess.DEVNULL
        assert seen["start_new_session"] is True

    def test_a_shallow_clone_stays_shallow(self, tmp_path, monkeypatch):
        (tmp_path / ".git").mkdir()
        (tmp_path / ".git" / "shallow").write_text("0" * 40 + "\n")
        seen = self.capture(monkeypatch)
        update_module.fetch_git_update(tmp_path)
        assert "--depth=1" in seen["args"]

    def test_git_is_looked_up_in_absolute_path_entries_only(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PATH", "relative-bin" + os.pathsep + "")
        ok, error = update_module.fetch_git_update(tmp_path)
        assert not ok and "git was not found" in error

    def test_a_fetch_that_hangs_is_killed(self, tmp_path, monkeypatch):
        stub = tmp_path / "bin"
        stub.mkdir()
        (stub / "git").write_text(
            f"#!{sys.executable}\nimport time\ntime.sleep(60)\n", encoding="utf-8"
        )
        (stub / "git").chmod(0o755)
        monkeypatch.setenv("PATH", f"{stub}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setattr(skillm, "FETCH_TIMEOUT_SECONDS", 0.5)
        ok, error = update_module.fetch_git_update(tmp_path)
        assert not ok and "did not finish" in error

    def test_the_move_goes_through_the_hardened_git_path(self, home, gate, up, monkeypatch, capsys):
        seen: list[tuple[str, ...]] = []
        real = git_module._git_out

        def spy(root, args, deadline):
            seen.append(tuple(args))
            return real(root, args, deadline)

        monkeypatch.setattr(skillm, "_git_out", spy)
        up.change({"epsilon/SKILL.md": skill_text("epsilon")})
        run_update(capsys, "lib")
        assert ("reset", "--hard", "--quiet", up.upstream_head()) in seen
        args = git_module._git_args(Path("/x"), "reset")
        assert "protocol.allow=never" in args and f"core.hooksPath={os.devnull}" in args


class TestHelpers:
    def test_changed_files_lists_added_removed_and_changed(self, tmp_path):
        old, new = tmp_path / "old", tmp_path / "new"
        for root in (old, new):
            (root / "d").mkdir(parents=True)
        (old / "same").write_text("a")
        (new / "same").write_text("a")
        (old / "gone").write_text("a")
        (new / "added").write_text("a")
        (old / "d" / "x").write_text("1")
        (new / "d" / "x").write_text("2")
        (old / "link").symlink_to("one")
        (new / "link").symlink_to("two")
        assert update_module.changed_files(old, new) == ["added", "d/x", "gone", "link"]

    def test_the_confirm_command_for_update_is_confirm(self, home):
        skill = discovery_module.find_all_by_name("delta")[0]
        opts = links_module.TargetOptions(command="update")
        text = scan_gate_module.repeat_command(skill, opts, "a" * 12)
        assert text == "skillm confirm --yes -- delta " + "a" * 12

    def test_without_a_safe_line_the_update_hint_gives_the_argument_list(
        self, home, gate, up, monkeypatch, capsys
    ):
        install_delta(home, gate)
        up.change({"delta/SKILL.md": skill_text("delta")})
        gate.judge("delta", verdict="warn")
        monkeypatch.setattr(skillm, "render_command", lambda argv: None)
        code, out, err = run_update(capsys, "lib", "--yes")
        assert code == 1
        argv = json.dumps(["skillm", "confirm", "--yes", "--", "delta"], ensure_ascii=True)
        assert argv[:-1] in out + err  # the list, with the result id after the name

    def test_prototype_update_is_gone(self):
        assert "git pull" not in seam.source_text()
