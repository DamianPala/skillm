"""Slice 4: install and uninstall of own skills (R5 to R9, R10a, R26a, R3a, R3b)."""

import json
import os
from pathlib import Path

import pytest

from conftest import HomeEnv, write_skill
from seam import skillm
from skillm.backend import links as links_module
from skillm.backend.scan import gate as scan_gate_module
from skillm.backend.scan import rule as scan_rule_module
from skillm.core import errors as errors_module
from test_cli_standard import conforms, last_stderr_object
from textrun import run_text


def _real(path: Path) -> str:
    return os.path.realpath(path)


def _project(env: HomeEnv, name: str = "proj") -> Path:
    project = env.scratch / name
    (project / ".git").mkdir(parents=True)
    return project


def _log(env: HomeEnv) -> list[dict]:
    log_file = env.skillm_dir / "actions.jsonl"
    if not log_file.is_file():
        return []
    return [json.loads(line) for line in log_file.read_text().splitlines()]


def _statuses(result) -> list[str]:
    data = json.loads(result.stdout)
    return [link["status"] for s in data["skills"] for link in s["links"]]


def _alpha(env: HomeEnv) -> Path:
    return env.sources / "own" / "alpha"


# --- R5, R5a: the global default ---


class TestGlobalDefault:
    def test_links_into_the_shared_and_claude_folders(self, spec_home: HomeEnv):
        result = spec_home.run("install", "alpha")
        assert result.returncode == 0, result.stderr
        for folder in (".claude/skills", ".agents/skills"):
            link = spec_home.home / folder / "alpha"
            assert link.is_symlink()
            assert _real(link) == _real(_alpha(spec_home))

    def test_the_claude_folder_needs_its_parent(self, bare_home: HomeEnv):
        write_skill(bare_home.sources / "alpha", "alpha", "d")
        assert bare_home.run("install", "alpha").returncode == 0
        assert (bare_home.home / ".agents" / "skills" / "alpha").is_symlink()
        assert not (bare_home.home / ".claude").exists()

    def test_claude_config_dir_is_honoured(self, spec_home: HomeEnv, tmp_path: Path):
        config = tmp_path / "claude-config"
        config.mkdir()
        spec_home.env["CLAUDE_CONFIG_DIR"] = str(config)
        assert spec_home.run("install", "alpha").returncode == 0
        assert (config / "skills" / "alpha").is_symlink()
        assert not (spec_home.home / ".claude" / "skills" / "alpha").exists()

    def test_codex_skills_is_never_written(self, spec_home: HomeEnv):
        assert (spec_home.home / ".codex").is_dir()
        assert spec_home.run("install", "alpha").returncode == 0
        assert not (spec_home.home / ".codex" / "skills").exists()

    def test_a_global_install_ignores_the_project(self, spec_home: HomeEnv):
        project = _project(spec_home)
        assert spec_home.run("install", "alpha", cwd=project).returncode == 0
        assert not (project / ".agents").exists()
        assert not (project / ".claude").exists()

    def test_dash_g_is_a_usage_error(self, spec_home: HomeEnv):
        for command in ("install", "uninstall"):
            result = spec_home.run(command, "-g", "alpha")
            assert result.returncode == 2
            assert last_stderr_object(result.stderr)["error"]["kind"] == "invalid_input"
        assert not (spec_home.home / ".agents" / "skills").exists()


# --- R7: the real folder, the copy fallback ---


class TestLinkTarget:
    def test_a_linked_source_resolves_to_the_real_folder(self, bare_home: HomeEnv):
        real = write_skill(bare_home.home / "repos" / "tool", "tool", "d")
        bare_home.sources.mkdir(parents=True)
        (bare_home.sources / "tool").symlink_to(real)
        assert bare_home.run("install", "tool").returncode == 0
        link = bare_home.home / ".agents" / "skills" / "tool"
        assert os.readlink(link) == _real(real)

    def test_a_copy_is_made_where_a_link_cannot_be(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch, caplog
    ):
        target = write_skill(bare_home.sources / "alpha", "alpha", "d")

        def no_link(self, *_args, **_kwargs):
            raise OSError("links not supported")

        monkeypatch.setattr(Path, "symlink_to", no_link)
        folder = bare_home.home / "skills"
        with caplog.at_level("WARNING"):
            [result] = links_module.install_into_folders("alpha", target, [folder])
        assert result.status == links_module.LINK_COPIED
        assert (folder / "alpha" / "SKILL.md").is_file()
        assert not (folder / "alpha").is_symlink()
        assert "Copied" in caplog.text
        assert [r["action"] for r in _log(bare_home)] == ["install"]


# --- R8: idempotence, nothing is overwritten ---


class TestIdempotence:
    def test_installing_again_says_already_installed(self, spec_home: HomeEnv):
        spec_home.run("install", "alpha")
        again = spec_home.run("install", "alpha", "--json")
        assert again.returncode == 0
        assert _statuses(again) == ["already_installed"] * 2
        assert len(_log(spec_home)) == 2  # the second call logged nothing

    def test_text_output_says_already_installed(self, spec_home: HomeEnv):
        spec_home.run("install", "alpha")
        assert "already installed" in run_text(spec_home, "install", "alpha").stdout

    def test_a_link_to_another_folder_is_replaced(self, spec_home: HomeEnv):
        other = write_skill(spec_home.home / "other" / "alpha", "alpha", "other")
        shared = spec_home.home / ".agents" / "skills"
        shared.mkdir(parents=True)
        (shared / "alpha").symlink_to(other)
        result = spec_home.run("install", "alpha", "--json")
        assert result.returncode == 0, result.stderr
        assert os.readlink(shared / "alpha") == _real(_alpha(spec_home))
        assert sorted(_statuses(result)) == ["installed", "replaced"]
        assert other.is_dir()  # the old folder itself is untouched
        assert [p.name for p in shared.iterdir()] == ["alpha"]  # no temp link left
        replaced = [r for r in _log(spec_home) if r["folder"] == str(shared)]
        assert [(r["action"], r["target"]) for r in replaced] == [
            ("install", _real(_alpha(spec_home)))
        ]

    def test_a_replaced_link_is_swapped_atomically(
        self, spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        other = write_skill(spec_home.home / "other" / "alpha", "alpha", "other")
        folder = spec_home.home / "skills"
        folder.mkdir()
        (folder / "alpha").symlink_to(other)
        calls = []
        real_replace = os.replace

        def spy(src, dst):
            calls.append((Path(src).name, Path(dst).name))
            real_replace(src, dst)

        monkeypatch.setattr(links_module.os, "replace", spy)
        [result] = links_module.install_into_folders("alpha", _alpha(spec_home), [folder])
        assert result.status == links_module.LINK_REPLACED
        assert calls and calls[0][1] == "alpha" and calls[0][0] != "alpha"

    def test_a_real_folder_is_left_alone_with_a_warning(self, spec_home: HomeEnv):
        real = write_skill(spec_home.home / ".agents" / "skills" / "alpha", "alpha", "x")
        result = spec_home.run("install", "alpha")
        assert result.returncode == 0, result.stderr
        assert not real.is_symlink()
        assert (real / "SKILL.md").read_text().count("alpha") >= 1
        assert "not a link, skipping" in result.stdout
        assert [r["folder"] for r in _log(spec_home)] == [
            str(spec_home.home / ".claude" / "skills")
        ]

    def test_a_file_in_the_way_is_left_alone(self, spec_home: HomeEnv):
        shared = spec_home.home / ".agents" / "skills"
        shared.mkdir(parents=True)
        (shared / "alpha").write_text("keep me")
        result = spec_home.run("install", "alpha", "--json")
        assert result.returncode == 0
        assert (shared / "alpha").read_text() == "keep me"
        assert "not_a_link" in _statuses(result)

    def test_a_broken_link_is_replaced(self, spec_home: HomeEnv):
        shared = spec_home.home / ".agents" / "skills"
        shared.mkdir(parents=True)
        (shared / "alpha").symlink_to(spec_home.home / "gone")
        assert spec_home.run("install", "alpha").returncode == 0
        assert os.readlink(shared / "alpha") == _real(_alpha(spec_home))


# --- R6, R6a: the project scope and --agent ---


class TestProjectScope:
    def test_project_writes_the_project_folders_only(self, spec_home: HomeEnv):
        project = _project(spec_home)
        result = spec_home.run("install", "--project", "alpha", cwd=project)
        assert result.returncode == 0, result.stderr
        for folder in (".claude/skills", ".agents/skills"):
            assert (project / folder / "alpha").is_symlink()
        assert not (spec_home.home / ".agents" / "skills").exists()
        assert not (spec_home.home / ".claude" / "skills").exists()

    def test_project_from_a_subfolder_uses_the_root(self, spec_home: HomeEnv):
        project = _project(spec_home)
        sub = project / "src" / "deep"
        sub.mkdir(parents=True)
        assert spec_home.run("install", "--project", "alpha", cwd=sub).returncode == 0
        assert (project / ".agents" / "skills" / "alpha").is_symlink()
        assert not (sub / ".agents").exists()

    def test_outside_a_project_root_it_fails_with_exit_1(self, spec_home: HomeEnv):
        result = spec_home.run("install", "--project", "alpha")  # cwd is home
        assert result.returncode == 1
        error = last_stderr_object(result.stderr)["error"]
        assert error["kind"] == "precondition_failed"
        assert "project root" in error["message"]
        assert not (spec_home.home / ".agents" / "skills").exists()

    def test_a_git_folder_in_home_is_no_project_root(self, spec_home: HomeEnv):
        (spec_home.home / ".git").mkdir()
        assert spec_home.run("install", "--project", "alpha").returncode == 1


class TestAgentFlag:
    def test_agent_adds_one_more_global_folder(self, spec_home: HomeEnv):
        result = spec_home.run("install", "--agent", "cursor", "alpha")
        assert result.returncode == 0, result.stderr
        assert (spec_home.home / ".cursor" / "skills" / "alpha").is_symlink()
        assert (spec_home.home / ".agents" / "skills" / "alpha").is_symlink()
        assert not (spec_home.home / ".windsurf").exists()
        assert not (spec_home.home / ".gemini").exists()

    def test_agent_adds_one_more_project_folder(self, spec_home: HomeEnv):
        project = _project(spec_home)
        argv = ("install", "--project", "--agent", "cursor", "alpha")
        assert spec_home.run(*argv, cwd=project).returncode == 0
        assert (project / ".cursor" / "skills" / "alpha").is_symlink()
        assert not (spec_home.home / ".cursor").exists()

    @pytest.mark.parametrize("agent", ["codex", "claude-code", "no-such-harness"])
    def test_other_names_are_usage_errors(self, spec_home: HomeEnv, agent: str):
        result = spec_home.run("install", "--agent", agent, "alpha")
        assert result.returncode == 2
        assert not (spec_home.home / ".agents" / "skills").exists()
        assert not (spec_home.home / ".codex" / "skills").exists()

    def test_resolve_scope_refuses_codex_as_agent(self, spec_home: HomeEnv):
        err = links_module.resolve_scope(project=False, agent="codex")
        assert isinstance(err, errors_module.CliError) and err.exit_code == 2


# --- R10a, R3a, R3b: several names, the exit code, shared names ---


class TestSeveralNames:
    def test_an_unknown_name_is_reported_and_skipped(self, spec_home: HomeEnv):
        result = spec_home.run("install", "no-such-skill-xyz")
        assert result.returncode == 1
        error = last_stderr_object(result.stderr)["error"]
        assert error["kind"] == "not_found"
        assert (
            error["message"] == "'no-such-skill-xyz' not found. Run 'skillm list' to see available."
        )

    def test_one_failure_fails_the_call_the_others_are_installed(self, spec_home: HomeEnv):
        result = spec_home.run("install", "gamma", "no-such-skill-xyz", "alpha")
        assert result.returncode == 1
        assert (spec_home.home / ".agents" / "skills" / "gamma").is_symlink()
        assert (spec_home.home / ".agents" / "skills" / "alpha").is_symlink()
        data = json.loads(spec_home.run("install", "gamma", "nope", "--json").stdout)
        assert [s["ok"] for s in data["skills"]] == [True, False]
        assert data["failed"] == 1

    def test_two_failures_are_one_error_naming_both(self, spec_home: HomeEnv):
        result = spec_home.run("install", "nope1", "nope2")
        assert result.returncode == 1
        error = last_stderr_object(result.stderr)["error"]
        assert error["kind"] == "not_found"
        assert [f["skill"] for f in error["context"]["failed"]] == ["nope1", "nope2"]

    def test_all_names_ok_exits_0(self, spec_home: HomeEnv):
        assert spec_home.run("install", "alpha", "gamma").returncode == 0

    def test_a_repeated_name_is_installed_once(self, spec_home: HomeEnv):
        result = spec_home.run("install", "alpha", "alpha", "--json")
        assert len(json.loads(result.stdout)["skills"]) == 1


class TestSharedNames:
    def test_a_shared_name_is_skipped_and_the_candidates_listed(self, spec_home: HomeEnv):
        result = spec_home.run("install", "beta")
        assert result.returncode == 1
        error = last_stderr_object(result.stderr)["error"]
        assert error["kind"] == "conflict"
        assert "--from own" in error["hint"] and "--from lib" in error["hint"]
        assert not (spec_home.home / ".agents" / "skills" / "beta").exists()

    def test_other_names_still_install_next_to_a_shared_one(self, spec_home: HomeEnv):
        result = spec_home.run("install", "beta", "alpha")
        assert result.returncode == 1
        assert (spec_home.home / ".agents" / "skills" / "alpha").is_symlink()

    def test_from_picks_the_own_skill(self, spec_home: HomeEnv):
        result = spec_home.run("install", "--from", "own", "beta")
        assert result.returncode == 0, result.stderr
        link = spec_home.home / ".agents" / "skills" / "beta"
        assert os.readlink(link) == _real(spec_home.sources / "own" / "beta")

    def test_from_with_a_wrong_folder_fails(self, spec_home: HomeEnv):
        result = spec_home.run("install", "--from", "nowhere", "beta")
        assert result.returncode == 1
        assert last_stderr_object(result.stderr)["error"]["kind"] == "not_found"


# --- R42: output, --json, --dry-run ---


class TestOutput:
    def test_json_result_matches_the_declared_schema(self, spec_home: HomeEnv):
        meta = errors_module.COMMAND_META["install"]
        assert meta.conforming
        for argv in (("alpha",), ("alpha",), ("nope",), ("alpha", "--dry-run")):
            result = spec_home.run("install", *argv, "--json")
            conforms(json.loads(result.stdout), meta.output)

    def test_uninstall_json_matches_its_schema(self, spec_home: HomeEnv):
        spec_home.run("install", "alpha")
        meta = errors_module.COMMAND_META["uninstall"]
        assert meta.conforming
        result = spec_home.run("uninstall", "alpha", "--json")
        conforms(json.loads(result.stdout), meta.output)

    def test_both_commands_are_in_the_conformance_claim(self, spec_home: HomeEnv):
        index = json.loads(spec_home.run("schema").stdout)
        entries = {c["name"]: c for c in index["commands"]}
        for name in ("install", "uninstall"):
            assert "conforming" not in entries[name]
            assert entries[name]["effects"] == "idempotent"

    def test_a_failed_call_prints_the_error_as_the_last_stderr_line(self, spec_home: HomeEnv):
        result = spec_home.run("install", "nope")
        assert result.returncode == 1
        assert "error" in last_stderr_object(result.stderr)


class TestDryRun:
    def test_install_writes_nothing(self, spec_home: HomeEnv):
        result = spec_home.run("install", "alpha", "--dry-run", "--json")
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        assert data["dry_run"] is True
        assert _statuses(result) == ["would_install"] * 2
        assert not (spec_home.home / ".agents" / "skills").exists()
        assert not (spec_home.home / ".claude" / "skills").exists()
        assert _log(spec_home) == []

    def test_install_dry_run_text_says_would(self, spec_home: HomeEnv):
        result = run_text(spec_home, "install", "alpha", "--dry-run")
        assert "would install" in result.stdout
        assert "Would install 2 link(s)" in result.stdout

    def test_dry_run_reports_a_real_folder_and_writes_nothing(self, spec_home: HomeEnv):
        shared = spec_home.home / ".agents" / "skills"
        write_skill(shared / "alpha", "alpha", "x")
        result = spec_home.run("install", "alpha", "--dry-run", "--json")
        assert result.returncode == 0
        assert _statuses(result) == ["would_install", "not_a_link"]
        assert not (shared / "alpha").is_symlink()

    def test_dry_run_does_not_replace_a_link(self, spec_home: HomeEnv):
        shared = spec_home.home / ".agents" / "skills"
        shared.mkdir(parents=True)
        (shared / "alpha").symlink_to(spec_home.home / "gone")
        result = spec_home.run("install", "alpha", "--dry-run", "--json")
        assert result.returncode == 0
        assert "would_replace" in _statuses(result)
        assert os.readlink(shared / "alpha") == str(spec_home.home / "gone")
        assert _log(spec_home) == []

    def test_dry_run_does_not_run_the_layout_migration(self, bare_home: HomeEnv):
        write_skill(bare_home.sources / "alpha", "alpha", "d")
        old = bare_home.home / ".agents" / "_library"
        write_skill(old / "lib" / "delta", "delta", "d")
        assert bare_home.run("install", "alpha", "--dry-run").returncode == 0
        assert old.is_dir()
        assert not bare_home.skillm_dir.exists()
        assert bare_home.run("install", "alpha").returncode == 0
        assert not old.exists()  # the real run moves it

    def test_dry_run_refuses_a_conflicting_layout_migration(self, bare_home: HomeEnv):
        """R48, R4b: old and new libraries cannot coexist during an install."""
        write_skill(bare_home.sources / "alpha", "alpha", "d")
        old = bare_home.home / ".agents" / "_library"
        write_skill(old / "old-clone" / "delta", "delta", "old")
        write_skill(bare_home.library / "new-clone" / "gamma", "gamma", "new")
        before = sorted(bare_home.home.rglob("*"))
        result = bare_home.run("install", "alpha")
        preview = bare_home.run("install", "alpha", "--dry-run")
        assert result.returncode == preview.returncode == 1
        assert result.stderr == preview.stderr
        assert "both exist" in result.stderr
        assert sorted(bare_home.home.rglob("*")) == before

    def test_uninstall_removes_nothing(self, spec_home: HomeEnv):
        spec_home.run("install", "alpha")
        before = len(_log(spec_home))
        result = spec_home.run("uninstall", "alpha", "--dry-run", "--json")
        assert result.returncode == 0
        assert _statuses(result) == ["would_remove"] * 2
        assert (spec_home.home / ".agents" / "skills" / "alpha").is_symlink()
        assert len(_log(spec_home)) == before


# --- R26a: the action log ---


class TestActionLog:
    def test_install_logs_one_line_per_link(self, spec_home: HomeEnv):
        spec_home.run("install", "alpha")
        records = _log(spec_home)
        assert {(r["action"], r["skill"], r["folder"]) for r in records} == {
            ("install", "alpha", str(spec_home.home / ".claude" / "skills")),
            ("install", "alpha", str(spec_home.home / ".agents" / "skills")),
        }
        assert {r["target"] for r in records} == {_real(_alpha(spec_home))}

    def test_a_project_install_logs_the_project_folder(self, spec_home: HomeEnv):
        project = _project(spec_home)
        spec_home.run("install", "--project", "alpha", cwd=project)
        assert {r["folder"] for r in _log(spec_home)} == {
            str(project / ".claude" / "skills"),
            str(project / ".agents" / "skills"),
        }

    def test_uninstall_logs_one_line_per_link_removed(self, spec_home: HomeEnv):
        spec_home.run("install", "alpha")
        spec_home.run("uninstall", "alpha")
        removed = [r for r in _log(spec_home) if r["action"] == "uninstall"]
        assert {r["folder"] for r in removed} == {
            str(spec_home.home / ".claude" / "skills"),
            str(spec_home.home / ".agents" / "skills"),
        }
        assert {r["skill"] for r in removed} == {"alpha"}
        assert {r["target"] for r in removed} == {_real(_alpha(spec_home))}

    def test_a_failed_log_write_fails_that_skill(
        self, spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        def broken(*_a, **_k):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(skillm, "append_action_log", broken)
        [result] = links_module.install_into_folders(
            "alpha", _alpha(spec_home), [spec_home.home / "skills"]
        )
        assert result.status == links_module.LINK_FAILED
        assert "action log" in result.message


# --- The remove guard reads the install entries of the log ---


class TestRemoveSeesProjectInstalls:
    def test_install_in_project_a_remove_from_project_b_is_refused(self, spec_home: HomeEnv):
        project_a = _project(spec_home, "proj-a")
        project_b = _project(spec_home, "proj-b")
        installed = spec_home.run("install", "--project", "alpha", cwd=project_a)
        assert installed.returncode == 0, installed.stderr
        refused = spec_home.run("remove", "own", cwd=project_b)
        assert refused.returncode == 1
        assert (spec_home.sources / "own").is_dir()
        assert spec_home.trashed_sources() == []

    def test_after_the_uninstall_the_remove_goes_through(self, spec_home: HomeEnv):
        project_a = _project(spec_home, "proj-a")
        project_b = _project(spec_home, "proj-b")
        spec_home.run("install", "--project", "alpha", cwd=project_a)
        spec_home.run("uninstall", "--project", "alpha", cwd=project_a)
        assert spec_home.run("remove", "own", cwd=project_b).returncode == 0


# --- The seam ---


class TestSeam:
    def test_an_own_skill_target_is_its_resolved_folder(self, spec_home: HomeEnv):
        skill = links_module.resolve_skill("alpha", None)
        assert not isinstance(skill, errors_module.CliError)
        target = scan_gate_module.prepare_target(skill, links_module.TargetOptions())
        assert target == _alpha(spec_home).resolve()

    def test_a_library_skill_goes_through_the_scan_gate(
        self, spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        seen = []

        def gate(skill, opts):
            seen.append((skill.name, opts.force))
            return scan_rule_module.GateOutcome(target=Path("/replaced"))

        monkeypatch.setattr(skillm, "scan_gate", gate)
        skill = links_module.resolve_skill("delta", None)
        assert not isinstance(skill, errors_module.CliError)
        assert scan_gate_module.prepare_target(
            skill, links_module.TargetOptions(force=True)
        ) == Path("/replaced")
        assert seen == [("delta", True)]

    def test_install_into_folders_links_directly(self, spec_home: HomeEnv, tmp_path: Path):
        folders = [tmp_path / "a", tmp_path / "b"]
        results = links_module.install_into_folders("alpha", _alpha(spec_home), folders)
        assert [r.status for r in results] == [links_module.LINK_INSTALLED] * 2
        again = links_module.install_into_folders("alpha", _alpha(spec_home), folders)
        assert [r.status for r in again] == [links_module.LINK_ALREADY] * 2
        assert (
            links_module.install_into_folders(
                "alpha", _alpha(spec_home), [tmp_path / "c"], dry_run=True
            )[0].status
            == links_module.LINK_WOULD_INSTALL
        )
        assert not (tmp_path / "c").exists()

    def test_uninstall_from_folders_reports_removed_and_absent_links(
        self, spec_home: HomeEnv, tmp_path: Path
    ):
        folders = [tmp_path / "a", tmp_path / "b"]
        links_module.install_into_folders("alpha", _alpha(spec_home), folders[:1])
        results = links_module.uninstall_from_folders("alpha", folders)
        assert [r.status for r in results] == [links_module.LINK_REMOVED, links_module.LINK_ABSENT]


# --- R9: uninstall ---


class TestUninstall:
    def test_removes_the_links_from_every_global_folder(self, spec_home: HomeEnv):
        spec_home.run("install", "alpha", "gamma")
        result = run_text(spec_home, "uninstall", "alpha")
        assert result.returncode == 0
        assert not (spec_home.home / ".claude" / "skills" / "alpha").exists()
        assert not (spec_home.home / ".agents" / "skills" / "alpha").exists()
        assert (spec_home.home / ".agents" / "skills" / "gamma").is_symlink()
        assert "Removed 2 link(s)" in result.stdout

    def test_several_names(self, spec_home: HomeEnv):
        spec_home.run("install", "alpha", "gamma")
        assert spec_home.run("uninstall", "alpha", "gamma").returncode == 0
        assert not (spec_home.home / ".agents" / "skills" / "gamma").exists()

    def test_a_real_folder_is_warned_about_and_kept(self, spec_home: HomeEnv):
        real = write_skill(spec_home.home / ".agents" / "skills" / "alpha", "alpha", "x")
        result = spec_home.run("uninstall", "alpha")
        assert result.returncode == 0
        assert real.is_dir() and not real.is_symlink()
        assert "not a link, skipping" in result.stdout

    def test_nothing_to_remove_exits_0(self, spec_home: HomeEnv):
        result = run_text(spec_home, "uninstall", "no-such-skill-xyz")
        assert result.returncode == 0
        assert "Nothing to uninstall" in result.stdout

    def test_a_broken_link_can_be_removed(self, spec_home: HomeEnv):
        shared = spec_home.home / ".agents" / "skills"
        shared.mkdir(parents=True)
        (shared / "gone").symlink_to(spec_home.home / "nowhere")
        assert spec_home.run("uninstall", "gone").returncode == 0
        assert not os.path.lexists(shared / "gone")

    def test_the_default_scope_leaves_project_links_alone(self, spec_home: HomeEnv):
        project = _project(spec_home)
        spec_home.run("install", "--project", "alpha", cwd=project)
        spec_home.run("install", "alpha", cwd=project)
        assert spec_home.run("uninstall", "alpha", cwd=project).returncode == 0
        assert (project / ".agents" / "skills" / "alpha").is_symlink()
        assert not (spec_home.home / ".agents" / "skills" / "alpha").exists()

    def test_project_scope_leaves_global_links_alone(self, spec_home: HomeEnv):
        project = _project(spec_home)
        spec_home.run("install", "--project", "alpha", cwd=project)
        spec_home.run("install", "alpha", cwd=project)
        result = spec_home.run("uninstall", "--project", "alpha", cwd=project)
        assert result.returncode == 0
        assert not (project / ".agents" / "skills" / "alpha").exists()
        assert not (project / ".claude" / "skills" / "alpha").exists()
        assert (spec_home.home / ".agents" / "skills" / "alpha").is_symlink()

    def test_project_outside_a_project_root_exits_1(self, spec_home: HomeEnv):
        spec_home.run("install", "alpha")
        result = spec_home.run("uninstall", "--project", "alpha")
        assert result.returncode == 1
        assert last_stderr_object(result.stderr)["error"]["kind"] == ("precondition_failed")
        assert (spec_home.home / ".agents" / "skills" / "alpha").is_symlink()

    def test_agent_removes_the_link_made_with_agent(self, spec_home: HomeEnv):
        spec_home.run("install", "--agent", "cursor", "alpha")
        cursor = spec_home.home / ".cursor" / "skills" / "alpha"
        assert cursor.is_symlink()
        assert spec_home.run("uninstall", "alpha").returncode == 0
        assert cursor.is_symlink()  # without --agent the extra folder stays
        result = spec_home.run("uninstall", "--agent", "cursor", "alpha")
        assert result.returncode == 0
        assert not os.path.lexists(cursor)

    @pytest.mark.parametrize("agent", ["codex", "claude-code"])
    def test_uninstall_agent_takes_the_install_choices(self, spec_home: HomeEnv, agent: str):
        assert spec_home.run("uninstall", "--agent", agent, "alpha").returncode == 2

    def test_the_codex_folder_is_not_touched(self, spec_home: HomeEnv):
        codex = spec_home.home / ".codex" / "skills"
        codex.mkdir(parents=True)
        (codex / "alpha").symlink_to(_alpha(spec_home))
        assert spec_home.run("uninstall", "alpha").returncode == 0
        assert (codex / "alpha").is_symlink()

    def test_a_path_in_the_name_is_a_usage_error(self, spec_home: HomeEnv):
        spec_home.run("install", "alpha")
        result = spec_home.run("uninstall", "../skills/alpha")
        assert result.returncode == 2
        assert (spec_home.home / ".agents" / "skills" / "alpha").is_symlink()

    def test_the_global_scope_has_install_folders_even_when_empty(self, bare_home: HomeEnv):
        assert bare_home.run("uninstall", "alpha").returncode == 0
