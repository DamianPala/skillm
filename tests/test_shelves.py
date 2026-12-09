"""Slice 7: shelves (R11 to R18, R37 to R40, R26a, R42, R48)."""

import errno
import json
import os
import shutil
from pathlib import Path

import pytest

from conftest import HomeEnv, write_skill
from seam import skillm
from skillm.backend import frontmatter as frontmatter_module
from skillm.backend import shelf_state as shelf_state_module
from skillm.backend import shelves as shelves_module
from skillm.backend.scan import gate as scan_gate_module
from skillm.core import errors as errors_module
from test_cli_standard import conforms, last_stderr_object
from textrun import run_text


def _state_file(env: HomeEnv) -> Path:
    return env.skillm_dir / "shelves.json"


def _state(env: HomeEnv) -> dict:
    return json.loads(_state_file(env).read_text())


def _shared(env: HomeEnv, topic: str) -> Path:
    return env.home / ".agents" / "skills" / f"shelf-{topic}" / "SKILL.md"


def _claude(env: HomeEnv, topic: str) -> Path:
    return env.home / ".claude" / "skills" / f"shelf-{topic}" / "SKILL.md"


def _description(path: Path) -> str:
    fm = frontmatter_module.parse_frontmatter(path.read_text())
    return frontmatter_module.unquote(fm["description"])


def _links(env: HomeEnv) -> str:
    return str(env.skillm_dir / "shelf")


def _log(env: HomeEnv) -> list[dict]:
    log_file = env.skillm_dir / "actions.jsonl"
    if not log_file.is_file():
        return []
    return [json.loads(line) for line in log_file.read_text().splitlines()]


def _shelve(env: HomeEnv, name: str, topic: str, *extra: str):
    return env.run("shelve", name, "--shelf", topic, *extra)


def _zeta(env: HomeEnv) -> Path:
    return write_skill(env.sources / "zeta", "zeta", "Zeta skill")


# --- R11: shelving ---


class TestShelve:
    def test_creates_the_shelf_in_both_install_folders(self, spec_home: HomeEnv):
        result = _shelve(spec_home, "gamma", "misc")
        assert result.returncode == 0, result.stderr
        for shelf in (_shared(spec_home, "misc"), _claude(spec_home, "misc")):
            assert "gamma" in shelf.read_text()
        link = spec_home.skillm_dir / "shelf" / "gamma"
        assert link.is_symlink()
        assert os.path.realpath(link) == os.path.realpath(spec_home.sources / "gamma")

    def test_the_state_holds_topic_hint_folder_and_lead(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc", "--hint", "one thing", "--about", "Odds.")
        state = _state(spec_home)
        folder = os.path.realpath(spec_home.sources / "gamma")
        assert state["entries"]["gamma"] == {
            "folder": folder,
            "topic": "misc",
            "hint": "one thing",
        }
        assert state["topics"]["misc"] == {"lead": "Odds."}

    def test_without_the_claude_folder_only_the_shared_shelf_is_written(self, bare_home: HomeEnv):
        write_skill(bare_home.sources / "gamma", "gamma", "d")
        assert _shelve(bare_home, "gamma", "misc").returncode == 0
        assert _shared(bare_home, "misc").is_file()
        assert not (bare_home.home / ".claude").exists()

    def test_creates_a_missing_skills_folder(self, spec_home: HomeEnv):
        assert not (spec_home.home / ".agents" / "skills").exists()
        assert not (spec_home.home / ".claude" / "skills").exists()
        assert _shelve(spec_home, "gamma", "misc").returncode == 0
        assert _shared(spec_home, "misc").is_file()
        assert _claude(spec_home, "misc").is_file()

    def test_shelves_are_global_only(self, spec_home: HomeEnv):
        result = spec_home.run("shelve", "gamma", "--shelf", "misc", "--project")
        assert result.returncode == 2

    def test_a_skill_is_required_and_a_shelf_too(self, spec_home: HomeEnv):
        assert spec_home.run("shelve", "gamma").returncode == 2
        assert spec_home.run("shelve", "--shelf", "misc").returncode == 2

    def test_unknown_skill_exits_1_and_changes_nothing(self, spec_home: HomeEnv):
        result = _shelve(spec_home, "no-such-skill-xyz", "misc")
        assert result.returncode == 1
        assert not _state_file(spec_home).exists()
        assert not (spec_home.home / ".agents" / "skills").exists()

    def test_a_shared_name_needs_from(self, spec_home: HomeEnv):
        result = _shelve(spec_home, "beta", "misc")
        assert result.returncode == 1
        assert "--from" in result.stderr
        assert not _state_file(spec_home).exists()
        assert _shelve(spec_home, "beta", "misc", "--from", "own").returncode == 0

    def test_shelving_twice_is_harmless(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc")
        before = _shared(spec_home, "misc").read_bytes()
        state = _state_file(spec_home).read_bytes()
        result = _shelve(spec_home, "gamma", "misc", "--json")
        assert result.returncode == 0
        assert json.loads(result.stdout)["action"] == "already_shelved"
        assert _shared(spec_home, "misc").read_bytes() == before
        assert _state_file(spec_home).read_bytes() == state

    def test_a_new_hint_updates_the_entry(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc", "--hint", "old")
        _shelve(spec_home, "gamma", "misc", "--hint", "new")
        assert "gamma (new)" in _description(_shared(spec_home, "misc"))
        _shelve(spec_home, "gamma", "misc")  # no --hint keeps it
        assert "gamma (new)" in _description(_shared(spec_home, "misc"))
        _shelve(spec_home, "gamma", "misc", "--hint", "")  # empty clears
        assert "(new)" not in _description(_shared(spec_home, "misc"))
        _shelve(spec_home, "gamma", "misc", "--hint", "x")
        assert _shelve(spec_home, "gamma", "misc", "--hint", " ").returncode == 0
        assert "(x)" not in _description(_shared(spec_home, "misc"))

    def test_a_bad_hint_is_a_usage_error(self, spec_home: HomeEnv):
        result = _shelve(spec_home, "gamma", "misc", "--hint", "a\x1bb")
        assert result.returncode == 2
        assert not _state_file(spec_home).exists()

    @pytest.mark.parametrize(
        ("flag", "text", "char"),
        [("--hint", "run !`id`", "`"), ("--about", "Use $ARGUMENTS.", "$")],
    )
    def test_a_character_claude_code_expands_is_refused(
        self, spec_home: HomeEnv, flag: str, text: str, char: str
    ):
        result = _shelve(spec_home, "gamma", "misc", flag, text)
        assert result.returncode == 2
        assert f"'{char}'" in result.stderr and flag in result.stderr
        assert not _state_file(spec_home).exists()

    def test_a_state_hint_with_a_dollar_is_refused(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc", "--hint", "plain")
        state = _state(spec_home)
        state["entries"]["gamma"]["hint"] = "$0"
        _state_file(spec_home).write_text(json.dumps(state))
        assert _shelve(spec_home, "alpha", "misc").returncode == 1
        assert "$0" not in _shared(spec_home, "misc").read_text()

    def test_a_hint_with_a_quote_or_a_colon_reads_back_whole(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc", "--hint", 'it\'s: odd\n"q"')
        assert 'gamma (it\'s: odd "q")' in _description(_shared(spec_home, "misc"))

    def test_a_skill_name_outside_the_alphabet_is_refused(self, spec_home: HomeEnv):
        write_skill(spec_home.sources / "odd", "odd skill name", "d")
        result = _shelve(spec_home, "odd skill name", "misc")
        assert result.returncode == 2
        assert not _state_file(spec_home).exists()


# --- R11a: library skills ---


class TestLibrarySkill:
    def test_a_library_skill_goes_through_the_scan_seam(self, spec_home: HomeEnv):
        result = _shelve(spec_home, "epsilon", "lib", "--yes", "--confirm")
        assert result.returncode == 1  # the stub judge flags epsilon: it waits
        result = _shelve(spec_home, "epsilon", "lib", "--yes", "--confirm")
        assert result.returncode == 0, result.stderr
        entry = _state(spec_home)["entries"]["epsilon"]
        assert entry["folder"] == os.path.realpath(
            spec_home.skillm_dir / "vetted" / "lib" / "epsilon"
        )

    def test_a_failed_scan_leaves_every_shelf_unchanged(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc")
        before = (
            _state_file(spec_home).read_bytes(),
            _shared(spec_home, "misc").read_bytes(),
        )
        result = _shelve(spec_home, "delta", "misc", "--yes")  # the scanner refuses it
        assert result.returncode == 1
        assert "scan_blocked" in result.stderr
        assert (
            _state_file(spec_home).read_bytes(),
            _shared(spec_home, "misc").read_bytes(),
        ) == before
        assert not (spec_home.skillm_dir / "shelf" / "delta").exists()

    def test_force_skips_the_scan(self, spec_home: HomeEnv):
        assert _shelve(spec_home, "delta", "misc", "--force", "--yes").returncode == 0
        assert "delta" in _state(spec_home)["entries"]

    def _count_prepares(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
        """Count calls of the scan gate."""
        calls: list[str] = []
        real = scan_gate_module.scan_gate

        def gate(skill, opts):
            calls.append(skill.name)
            return real(skill, opts)

        monkeypatch.setattr(skillm, "scan_gate", gate)
        return calls

    def test_a_name_clash_is_refused_before_any_scan(
        self, spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        _shelve(spec_home, "beta", "misc", "--from", "own")
        calls = self._count_prepares(monkeypatch)
        req = shelf_state_module.ShelveRequest("beta", "misc", from_repo="lib")
        assert isinstance(shelves_module.shelve_skill(req), errors_module.CliError)  # R11b
        assert calls == []

    def test_a_real_installed_folder_is_refused_before_any_scan(
        self, spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        write_skill(spec_home.home / ".agents" / "skills" / "epsilon", "epsilon", "d")
        calls = self._count_prepares(monkeypatch)
        result = shelves_module.shelve_skill(shelf_state_module.ShelveRequest("epsilon", "lib"))
        assert isinstance(result, errors_module.CliError)  # R11c
        assert calls == []

    def test_an_oversized_shelf_is_refused_before_any_scan(
        self, spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        calls = self._count_prepares(monkeypatch)
        req = shelf_state_module.ShelveRequest("epsilon", "lib", hint="x" * 1100)
        assert isinstance(shelves_module.shelve_skill(req), errors_module.CliError)  # R14
        assert calls == []
        errors_module.set_run_context(errors_module.RunContext(yes=True))
        try:
            assert shelves_module.shelve_skill(shelf_state_module.ShelveRequest("epsilon", "lib"))
        finally:
            errors_module.set_run_context(errors_module.RunContext())
        assert calls == ["epsilon"]


# --- R11b to R11e: one tier, one name ---


class TestOneTier:
    def test_two_folders_never_share_a_name(self, spec_home: HomeEnv):
        assert _shelve(spec_home, "beta", "misc", "--from", "own").returncode == 0
        before = _state_file(spec_home).read_bytes()
        result = _shelve(spec_home, "beta", "other", "--from", "lib")
        assert result.returncode == 1
        assert str(spec_home.sources / "own" / "beta") in result.stderr
        assert str(spec_home.skillm_dir / "vetted" / "lib" / "beta") in result.stderr
        assert _state_file(spec_home).read_bytes() == before
        assert not _shared(spec_home, "other").exists()

    def test_shelving_an_installed_skill_uninstalls_it_globally(self, spec_home: HomeEnv):
        spec_home.run("install", "alpha")
        assert (spec_home.home / ".agents" / "skills" / "alpha").is_symlink()
        assert _shelve(spec_home, "alpha", "misc").returncode == 0
        assert not (spec_home.home / ".agents" / "skills" / "alpha").exists()
        assert not (spec_home.home / ".claude" / "skills" / "alpha").exists()
        actions = [(r["action"], r["skill"]) for r in _log(spec_home)]
        assert actions.count(("uninstall", "alpha")) == 2

    def test_a_project_install_stays(self, spec_home: HomeEnv):
        project = spec_home.scratch / "proj"
        (project / ".git").mkdir(parents=True)
        spec_home.run("install", "--project", "alpha", cwd=project)
        assert _shelve(spec_home, "alpha", "misc").returncode == 0
        assert (project / ".agents" / "skills" / "alpha").is_symlink()

    def test_a_real_folder_in_an_install_folder_blocks_the_shelving(self, spec_home: HomeEnv):
        real = spec_home.home / ".agents" / "skills" / "alpha"
        write_skill(real, "alpha", "a real folder")
        result = _shelve(spec_home, "alpha", "misc")
        assert result.returncode == 1
        assert real.is_dir() and not real.is_symlink()
        assert not _state_file(spec_home).exists()

    def test_a_link_to_another_folder_is_uninstalled_too(self, spec_home: HomeEnv):
        other = write_skill(spec_home.scratch / "elsewhere" / "alpha", "alpha", "d")
        folder = spec_home.home / ".agents" / "skills"
        folder.mkdir(parents=True)
        (folder / "alpha").symlink_to(other)
        assert _shelve(spec_home, "alpha", "misc").returncode == 0
        assert not os.path.lexists(folder / "alpha")
        assert other.is_dir()
        assert "alpha" in _state(spec_home)["entries"]

    def test_a_global_install_takes_the_skill_off_its_shelf(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc")
        result = spec_home.run("install", "gamma")
        assert result.returncode == 0, result.stderr
        assert "gamma" not in _state(spec_home)["entries"]
        assert not (spec_home.skillm_dir / "shelf" / "gamma").exists()
        assert not _shared(spec_home, "misc").exists()  # the empty shelf went
        assert (spec_home.home / ".agents" / "skills" / "gamma").is_symlink()
        assert ("unshelve", "gamma") in [(r["action"], r["skill"]) for r in _log(spec_home)]

    def test_a_project_install_leaves_the_shelf_alone(self, spec_home: HomeEnv):
        project = spec_home.scratch / "proj"
        (project / ".git").mkdir(parents=True)
        _shelve(spec_home, "gamma", "misc")
        assert spec_home.run("install", "--project", "gamma", cwd=project).returncode == 0
        assert "gamma" in _state(spec_home)["entries"]

    def test_installing_another_skill_of_a_shelved_name_conflicts(self, spec_home: HomeEnv):
        _shelve(spec_home, "beta", "misc", "--from", "own")
        result = spec_home.run("install", "beta", "--from", "lib")
        assert result.returncode == 1
        assert "beta" in _state(spec_home)["entries"]
        assert not (spec_home.home / ".agents" / "skills" / "beta").exists()

    def test_a_dry_run_install_does_not_unshelve(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc")
        assert spec_home.run("install", "gamma", "--dry-run").returncode == 0
        assert "gamma" in _state(spec_home)["entries"]
        assert _shared(spec_home, "misc").is_file()

    def test_moving_a_skill_to_another_topic_regenerates_both_shelves(self, spec_home: HomeEnv):
        _zeta(spec_home)
        _shelve(spec_home, "gamma", "misc")
        _shelve(spec_home, "zeta", "misc")
        result = _shelve(spec_home, "zeta", "other", "--json")
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        assert (data["action"], data["previous_topic"]) == ("moved", "misc")
        assert "zeta" not in _description(_shared(spec_home, "misc"))
        assert "zeta" in _description(_shared(spec_home, "other"))
        assert "zeta" in _description(_claude(spec_home, "other"))
        assert _state(spec_home)["entries"]["zeta"]["topic"] == "other"

    def test_a_move_that_empties_a_shelf_removes_it(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc")
        result = _shelve(spec_home, "gamma", "other", "--json")
        shelves = json.loads(result.stdout)["shelves"]
        removed = {(s["topic"], s["form"]) for s in shelves if s["status"] == "removed"}
        assert removed == {("misc", "shared"), ("misc", "claude")}
        assert not _shared(spec_home, "misc").parent.exists()
        assert not _claude(spec_home, "misc").parent.exists()
        assert _shared(spec_home, "other").is_file()


# --- R37, R38: topics and leads ---


class TestTopics:
    @pytest.mark.parametrize("topic", ["Web", "a b", "web_x", "-web", "web-", "a--b", "/x"])
    def test_a_bad_topic_is_a_usage_error(self, spec_home: HomeEnv, topic: str):
        assert _shelve(spec_home, "gamma", topic).returncode == 2
        assert not _state_file(spec_home).exists()

    def test_a_topic_may_hold_digits_and_hyphens(self, spec_home: HomeEnv):
        assert _shelve(spec_home, "gamma", "web-2").returncode == 0

    def test_a_topic_named_like_another_skill_exits_1(self, spec_home: HomeEnv):
        write_skill(spec_home.sources / "shelf-web", "shelf-web", "a real skill")
        result = _shelve(spec_home, "gamma", "web")
        assert result.returncode == 1
        assert "shelf-web" in result.stderr
        assert not _state_file(spec_home).exists()

    def test_a_topic_named_like_a_codex_system_skill_exits_1(self, spec_home: HomeEnv):
        system = spec_home.home / ".codex" / "skills" / ".system"
        write_skill(system / "shelf-web", "shelf-web", "built in")
        assert _shelve(spec_home, "gamma", "web").returncode == 1
        write_skill(system / "folder-x", "shelf-docs", "built in, other folder")
        assert _shelve(spec_home, "gamma", "docs").returncode == 1
        assert not _state_file(spec_home).exists()

    def test_a_folder_already_in_an_install_folder_blocks_a_new_topic(self, spec_home: HomeEnv):
        write_skill(spec_home.home / ".claude" / "skills" / "shelf-web", "shelf-web", "x")
        assert _shelve(spec_home, "gamma", "web").returncode == 1

    def test_an_existing_topic_is_not_a_clash_with_its_own_shelf(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "web")
        assert _shelve(spec_home, "alpha", "web").returncode == 0

    def test_the_default_lead(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc")
        assert _description(_shared(spec_home, "misc")).startswith("misc skills, by name. ")
        assert "topics" not in _state(spec_home) or "misc" not in _state(spec_home)["topics"]

    def test_about_sets_the_lead_and_keeps_it(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc", "--about", "Odds and ends.")
        assert _description(_claude(spec_home, "misc")).startswith("Odds and ends. ")
        _shelve(spec_home, "alpha", "misc")  # no --about: the lead stays
        assert _description(_claude(spec_home, "misc")).startswith("Odds and ends. ")
        _shelve(spec_home, "alpha", "misc", "--about", "")  # empty restores the default
        assert _description(_claude(spec_home, "misc")).startswith("misc skills, by name. ")


# --- R39, R40, R13, R15: the two forms ---


class TestForms:
    def _two(self, env: HomeEnv) -> None:
        _zeta(env)
        _shelve(env, "zeta", "misc", "--hint", "last one", "--about", "Odds.")
        _shelve(env, "alpha", "misc")

    def test_the_shared_shelf_follows_r39(self, spec_home: HomeEnv):
        self._two(spec_home)
        links = _links(spec_home)
        shelf = _shared(spec_home, "misc")
        assert _description(shelf) == (
            f"Odds. If a task fits one, read {links}/[name]/SKILL.md directly and "
            "follow it; you need not open this skill first. "
            "Skills: alpha, zeta (last one)."
        )
        text = shelf.read_text()
        assert text.startswith("---\nname: shelf-misc\ndescription: '")
        body = text.split("\n---\n", 1)[1]
        assert f"read `{links}/[name]/SKILL.md` directly" in body
        assert "you need not open this skill first" in body
        assert "The skill's relative paths resolve from its folder." in body
        assert body.index("- alpha\n") < body.index("- zeta (last one)\n")

    def test_the_claude_shelf_follows_r40(self, spec_home: HomeEnv):
        self._two(spec_home)
        links = _links(spec_home)
        shelf = _claude(spec_home, "misc")
        assert _description(shelf) == (
            "Odds. To use one, invoke this skill with the skill's name as its "
            "argument. Skills: alpha, zeta (last one)."
        )
        body = shelf.read_text().split("\n---\n", 1)[1].lstrip("\n")
        assert body.startswith(f"Read `{links}/$0/SKILL.md` now and follow it.\n")
        assert "The skill's relative paths resolve from its folder." in body
        assert "- zeta (last one)" in body

    def test_entries_are_sorted_whatever_the_shelving_order(self, spec_home: HomeEnv):
        _zeta(spec_home)
        for name in ("zeta", "gamma", "alpha"):
            _shelve(spec_home, name, "misc")
        assert _description(_shared(spec_home, "misc")).endswith("Skills: alpha, gamma, zeta.")

    def test_every_path_is_absolute_and_leads_to_the_skill(self, spec_home: HomeEnv):
        self._two(spec_home)
        links = _links(spec_home)
        assert os.path.isabs(links)
        for shelf in (_shared(spec_home, "misc"), _claude(spec_home, "misc")):
            assert "~" not in shelf.read_text()
        for name in ("alpha", "zeta"):
            assert (Path(links) / name / "SKILL.md").is_file()

    def test_a_vetted_or_worktree_style_folder_is_reached_by_the_link(self, spec_home: HomeEnv):
        _shelve(spec_home, "epsilon", "lib", "--yes")
        _shelve(spec_home, "epsilon", "lib", "--yes", "--confirm")
        assert (spec_home.skillm_dir / "shelf" / "epsilon" / "SKILL.md").is_file()

    def test_regenerating_unchanged_entries_gives_the_same_bytes(self, spec_home: HomeEnv):
        self._two(spec_home)
        files = [_shared(spec_home, "misc"), _claude(spec_home, "misc")]
        before = [f.read_bytes() for f in files]
        _shelve(spec_home, "alpha", "misc")
        assert [f.read_bytes() for f in files] == before

    def test_the_frontmatter_description_is_one_line(self, spec_home: HomeEnv):
        self._two(spec_home)
        head = _shared(spec_home, "misc").read_text().split("\n---\n", 1)[0]
        assert len(head.splitlines()) == 3  # ---, name, description


# --- R14: the size limit ---


class TestSizeLimit:
    def test_a_shelve_over_1024_characters_fails_and_changes_nothing(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc", "--hint", "x" * 300)
        _shelve(spec_home, "alpha", "misc", "--hint", "y" * 300)
        files = [_shared(spec_home, "misc"), _claude(spec_home, "misc")]
        before = [f.read_bytes() for f in files] + [_state_file(spec_home).read_bytes()]
        link_folder = sorted(p.name for p in (spec_home.skillm_dir / "shelf").iterdir())
        result = _shelve(spec_home, "beta", "misc", "--from", "own", "--hint", "z" * 500)
        assert result.returncode == 1
        assert "1024" in result.stderr
        after = [f.read_bytes() for f in files] + [_state_file(spec_home).read_bytes()]
        assert after == before
        assert sorted(p.name for p in (spec_home.skillm_dir / "shelf").iterdir()) == link_folder

    def test_the_limit_is_exact(self, spec_home: HomeEnv):
        lead = "L" * 10
        base = len(
            shelf_state_module.shelf_description(
                shelf_state_module.SHELF_FORM_SHARED,
                lead,
                [shelf_state_module.ShelfEntry("gamma", "/x", "misc", "")],
            )
        )
        # One more character in the hint than the limit allows fails; one fewer passes.
        room = shelf_state_module.SHELF_DESCRIPTION_LIMIT - base
        assert (
            _shelve(
                spec_home, "gamma", "misc", "--about", lead, "--hint", "h" * (room - 3)
            ).returncode
            == 0
        )
        assert len(_description(_shared(spec_home, "misc"))) <= 1024
        assert _shelve(spec_home, "gamma", "misc", "--hint", "h" * (room + 100)).returncode == 1


# --- R12: unshelve ---


class TestUnshelve:
    def test_removes_the_entry_the_link_and_regenerates(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc")
        _shelve(spec_home, "alpha", "misc")
        result = spec_home.run("unshelve", "gamma")
        assert result.returncode == 0, result.stderr
        assert "gamma" not in _state(spec_home)["entries"]
        assert not (spec_home.skillm_dir / "shelf" / "gamma").exists()
        assert (spec_home.skillm_dir / "shelf" / "alpha").is_symlink()
        assert "gamma" not in _description(_shared(spec_home, "misc"))
        assert "gamma" not in _description(_claude(spec_home, "misc"))

    def test_the_last_entry_removes_the_shelf_from_both_folders(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc", "--about", "Odds.")
        assert spec_home.run("unshelve", "gamma").returncode == 0
        assert not _shared(spec_home, "misc").parent.exists()
        assert not _claude(spec_home, "misc").parent.exists()
        assert _state(spec_home) == {"version": 1, "topics": {}, "entries": {}}

    def test_a_name_not_on_a_shelf_exits_1(self, spec_home: HomeEnv):
        result = spec_home.run("unshelve", "gamma", "--json")
        assert result.returncode == 1
        assert last_stderr_object(result.stderr)["error"]["kind"] == "not_found"

    def test_the_skill_itself_stays_untouched(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc")
        spec_home.run("unshelve", "gamma")
        assert (spec_home.sources / "gamma" / "SKILL.md").is_file()
        assert not (spec_home.home / ".agents" / "skills" / "gamma").exists()

    def test_unshelving_twice_exits_1_the_second_time(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc")
        assert spec_home.run("unshelve", "gamma").returncode == 0
        assert spec_home.run("unshelve", "gamma").returncode == 1


# --- R16, R17: missing folders and the state file ---


class TestStateFile:
    def test_a_missing_folder_stays_out_of_the_shelf(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc")
        _shelve(spec_home, "alpha", "misc")
        shutil.rmtree(spec_home.sources / "gamma")
        _shelve(spec_home, "alpha", "misc")  # any shelve regenerates
        for shelf in (_shared(spec_home, "misc"), _claude(spec_home, "misc")):
            assert "gamma" not in _description(shelf)
            assert "alpha" in _description(shelf)
        assert "gamma" in _state(spec_home)["entries"]  # doctor reports it (slice 8)

    def test_a_shelf_with_no_live_entry_goes(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc")
        _shelve(spec_home, "alpha", "other")
        shutil.rmtree(spec_home.sources / "gamma")
        _shelve(spec_home, "alpha", "other")
        assert not _shared(spec_home, "misc").parent.exists()
        assert _shared(spec_home, "other").is_file()

    def test_the_state_alone_reproduces_every_shelf(self, spec_home: HomeEnv):
        _zeta(spec_home)
        _shelve(spec_home, "zeta", "misc", "--hint", "h", "--about", "Odds.")
        _shelve(spec_home, "alpha", "web")
        files = [
            _shared(spec_home, "misc"),
            _claude(spec_home, "misc"),
            _shared(spec_home, "web"),
            _claude(spec_home, "web"),
        ]
        before = [f.read_bytes() for f in files]
        for f in files:
            shutil.rmtree(f.parent)
        state = shelf_state_module.load_shelf_state()
        assert isinstance(state, shelf_state_module.ShelfState)
        shelf_state_module.write_shelves(state)
        assert [f.read_bytes() for f in files] == before

    def test_the_state_is_written_with_owner_only_mode(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc")
        assert _state_file(spec_home).stat().st_mode & 0o077 == 0
        assert not list(spec_home.skillm_dir.glob(".*skillm-tmp"))

    @pytest.mark.parametrize(
        "content",
        [
            "{not json",
            "[]",
            "",
            '{"version": 2, "entries": {}}',
            '{"entries": {"alpha": {"topic": "t", "folder": "relative"}}}',
            '{"entries": {"alpha": {"topic": "Bad Topic", "folder": "/x"}}}',
            '{"entries": {"../x": {"topic": "t", "folder": "/x"}}}',
            '{"entries": {"alpha": {"topic": "t", "folder": "/x", "hint": "a\\nb"}}}',
            '{"entries": [], "topics": {}}',
            '{"entries": {}, "topics": {"t": {"lead": ""}}}',
        ],
    )
    def test_a_corrupt_state_is_refused_and_never_reset(self, spec_home: HomeEnv, content: str):
        _state_file(spec_home).parent.mkdir(parents=True, exist_ok=True)
        _state_file(spec_home).write_text(content)
        for args in (
            ("shelve", "gamma", "--shelf", "misc"),
            ("unshelve", "gamma"),
            ("install", "gamma"),
        ):
            result = spec_home.run(*args)
            assert result.returncode == 1, (args, result.stderr)
            assert "shelf state" in result.stderr
            assert _state_file(spec_home).read_text() == content
        assert not (spec_home.home / ".agents" / "skills").exists()

    def test_remove_still_sees_a_shelved_skill_by_its_folder(self, spec_home: HomeEnv):
        _shelve(spec_home, "alpha", "misc")
        # slice 3's check: a string of the state file equals the skill folder
        assert spec_home.run("remove", "own").returncode == 1
        assert (spec_home.sources / "own").is_dir()


# --- R18: interrupted runs ---


class TestInterrupted:
    def _break_replace(self, monkeypatch: pytest.MonkeyPatch, fail_on: int):
        """Make the `fail_on`-th replace of a SKILL.md fail; returns (seen, mend)."""
        real = os.replace
        seen: list[str] = []
        broken = [True]

        def replace(src, dst):
            if broken[0] and os.path.basename(dst) == "SKILL.md":
                seen.append(str(dst))
                if len(seen) == fail_on:
                    raise OSError(errno.EIO, "Input/output error")
            return real(src, dst)

        monkeypatch.setattr(os, "replace", replace)
        return seen, lambda: broken.__setitem__(0, False)

    @pytest.mark.parametrize("fail_on", [1, 2])
    def test_a_stop_leaves_the_old_or_the_new_shelf_and_a_rerun_finishes(
        self, spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch, fail_on: int
    ):
        _shelve(spec_home, "gamma", "misc")
        files = [_claude(spec_home, "misc"), _shared(spec_home, "misc")]
        old = [f.read_text() for f in files]
        seen, mend = self._break_replace(monkeypatch, fail_on)
        req = shelf_state_module.ShelveRequest("alpha", "misc")
        result = shelves_module.shelve_skill(req)
        assert isinstance(result, errors_module.CliError)
        assert result.kind == errors_module.KIND_OPERATION_FAILED
        assert "again" in (result.hint or "")
        assert len(seen) == fail_on
        for f, was in zip(files, old, strict=True):
            text = f.read_text()
            assert text == was or "alpha" in text  # whole old or whole new
            assert text.startswith("---\n") and text.endswith("\n")
        mend()
        change = shelves_module.shelve_skill(req)
        assert isinstance(change, shelves_module.ShelfChange)
        for f in files:
            assert "Skills: alpha, gamma." in _description(f)
        assert not list(spec_home.home.rglob("*.skillm-tmp"))

    def test_a_rerun_equals_one_uninterrupted_run(
        self, spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        _, mend = self._break_replace(monkeypatch, 1)
        shelves_module.shelve_skill(shelf_state_module.ShelveRequest("gamma", "misc"))
        mend()
        shelves_module.shelve_skill(shelf_state_module.ShelveRequest("gamma", "misc"))
        interrupted = [
            _shared(spec_home, "misc").read_bytes(),
            _claude(spec_home, "misc").read_bytes(),
            _state_file(spec_home).read_bytes(),
        ]
        shutil.rmtree(spec_home.skillm_dir)
        shutil.rmtree(spec_home.home / ".agents" / "skills")
        shutil.rmtree(spec_home.home / ".claude" / "skills")
        shelves_module.shelve_skill(shelf_state_module.ShelveRequest("gamma", "misc"))
        clean = [
            _shared(spec_home, "misc").read_bytes(),
            _claude(spec_home, "misc").read_bytes(),
            _state_file(spec_home).read_bytes(),
        ]
        assert interrupted == clean

    def test_an_unshelve_stopped_before_the_state_is_repeated_whole(
        self, spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        _shelve(spec_home, "gamma", "misc")
        _shelve(spec_home, "alpha", "misc")
        _, mend = self._break_replace(monkeypatch, 2)
        result = shelves_module.unshelve_skill("gamma")
        assert isinstance(result, errors_module.CliError)
        assert "gamma" in _state(spec_home)["entries"]  # the state goes last
        mend()
        assert isinstance(shelves_module.unshelve_skill("gamma"), shelves_module.ShelfChange)
        assert "gamma" not in _description(_shared(spec_home, "misc"))
        assert not (spec_home.skillm_dir / "shelf" / "gamma").exists()

    @pytest.mark.parametrize(
        ("keep_zeta", "fail_on"),
        [(False, 1), (False, 2), (True, 1), (True, 2), (True, 3)],
    )
    def test_an_interrupted_move_and_its_rerun_leave_no_stale_shelf(
        self,
        spec_home: HomeEnv,
        monkeypatch: pytest.MonkeyPatch,
        keep_zeta: bool,
        fail_on: int,
    ):
        _shelve(spec_home, "gamma", "misc")
        if keep_zeta:
            _zeta(spec_home)
            _shelve(spec_home, "zeta", "misc")
        _, mend = self._break_replace(monkeypatch, fail_on)
        req = shelf_state_module.ShelveRequest("gamma", "other")
        assert isinstance(shelves_module.shelve_skill(req), errors_module.CliError)
        mend()
        assert isinstance(shelves_module.shelve_skill(req), shelves_module.ShelfChange)
        for shelf in (_shared, _claude):
            assert _description(shelf(spec_home, "other")).endswith("Skills: gamma.")
            if keep_zeta:
                assert _description(shelf(spec_home, "misc")).endswith("Skills: zeta.")
            else:
                assert not shelf(spec_home, "misc").parent.exists()

    def test_the_state_replace_is_atomic(self, spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch):
        _shelve(spec_home, "gamma", "misc")
        before = _state_file(spec_home).read_bytes()
        real = os.replace

        def replace(src, dst):
            if os.path.basename(dst) == "shelves.json":
                raise OSError(errno.EIO, "Input/output error")
            return real(src, dst)

        monkeypatch.setattr(os, "replace", replace)
        result = shelves_module.shelve_skill(shelf_state_module.ShelveRequest("alpha", "misc"))
        assert isinstance(result, errors_module.CliError)
        assert _state_file(spec_home).read_bytes() == before
        assert not list(spec_home.skillm_dir.glob("*.skillm-tmp"))


# --- R26a: the action log ---


class TestActionLog:
    def test_shelve_unshelve_and_move_each_log_one_line(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc")
        _shelve(spec_home, "gamma", "other")
        spec_home.run("unshelve", "gamma")
        shelf_dir = str(spec_home.skillm_dir / "shelf")
        lines = [r for r in _log(spec_home) if r["skill"] == "gamma"]
        assert [r["action"] for r in lines] == ["shelve", "move", "unshelve"]
        assert all(r["folder"] == shelf_dir for r in lines)
        assert lines[0]["target"] == os.path.realpath(spec_home.sources / "gamma")
        assert lines[1]["target"] == "misc -> other"
        assert all("time" in r for r in lines)

    def test_a_shelf_link_is_never_logged_as_an_install(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc")
        assert "install" not in [r["action"] for r in _log(spec_home)]

    def test_a_repeat_logs_nothing_new(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc")
        count = len(_log(spec_home))
        _shelve(spec_home, "gamma", "misc")
        assert len(_log(spec_home)) == count

    def test_a_dry_run_logs_nothing(self, spec_home: HomeEnv):
        assert _shelve(spec_home, "gamma", "misc", "--dry-run").returncode == 0
        assert _log(spec_home) == []

    def test_a_new_hint_or_lead_logs_one_line(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc")
        _shelve(spec_home, "gamma", "misc", "--hint", "new")
        _shelve(spec_home, "gamma", "misc", "--about", "Odds.")
        lines = [r for r in _log(spec_home) if r["skill"] == "gamma"]
        assert [r["action"] for r in lines] == ["shelve", "shelve", "shelve"]

    def test_install_json_names_the_shelf_it_took_the_skill_off(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc")
        result = spec_home.run("install", "gamma", "alpha", "--json")
        assert result.returncode == 0, result.stderr
        skills = {s["skill"]: s for s in json.loads(result.stdout)["skills"]}
        assert skills["gamma"]["unshelved_from"] == "misc"
        assert "unshelved_from" not in skills["alpha"]


# --- R42: the standard layer ---


class TestStandard:
    def test_dry_run_changes_nothing(self, spec_home: HomeEnv):
        spec_home.run("install", "gamma")
        before = sorted(str(p) for p in spec_home.home.rglob("*"))
        result = spec_home.run("shelve", "gamma", "--shelf", "misc", "--dry-run", "--json")
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        assert data["dry_run"] is True
        assert data["uninstalled"][0]["status"] == "would_remove"
        assert sorted(str(p) for p in spec_home.home.rglob("*")) == before

    def test_unshelve_dry_run_changes_nothing(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc")
        before = _state_file(spec_home).read_bytes()
        result = run_text(spec_home, "unshelve", "gamma", "--dry-run")
        assert result.returncode == 0
        assert "Would unshelve" in result.stdout
        assert _state_file(spec_home).read_bytes() == before
        assert (spec_home.skillm_dir / "shelf" / "gamma").is_symlink()

    @pytest.mark.parametrize("command", ["shelve", "unshelve"])
    def test_the_command_is_registered_as_conforming(self, spec_home: HomeEnv, command: str):
        result = spec_home.run("schema", command)
        detail = json.loads(result.stdout)
        assert detail["effects"] == "idempotent"
        assert "conforming" not in detail
        assert "output" in detail

    def test_the_json_output_matches_its_schema(self, spec_home: HomeEnv):
        meta = errors_module.COMMAND_META["shelve"]
        spec_home.run("install", "gamma")
        first = json.loads(_shelve(spec_home, "gamma", "misc", "--json").stdout)
        conforms(first, meta.output)
        assert first["shelves"][0]["description_length"] > 0
        _zeta(spec_home)
        conforms(json.loads(_shelve(spec_home, "zeta", "misc", "--json").stdout), meta.output)
        conforms(
            json.loads(_shelve(spec_home, "zeta", "other", "--json").stdout),
            meta.output,
        )
        out = json.loads(spec_home.run("unshelve", "zeta", "--json").stdout)
        conforms(out, errors_module.COMMAND_META["unshelve"].output)
        assert {"removed"} <= {f["status"] for f in out["shelves"]}

    def test_an_error_is_one_json_object_on_stderr(self, spec_home: HomeEnv):
        result = _shelve(spec_home, "gamma", "Bad Topic", "--json")
        assert result.returncode == 2
        assert last_stderr_object(result.stderr)["error"]["kind"] == "invalid_input"


# --- R48: the migration regenerates the shelves ---


class TestMigration:
    def test_a_moved_library_regenerates_the_shelves_with_the_new_paths(self, spec_home: HomeEnv):
        old_lib = spec_home.home / ".agents" / "_library"
        shutil.move(str(spec_home.library), str(old_lib))
        state = {
            "version": 1,
            "topics": {"lib": {"lead": "Third party."}},
            "entries": {
                "epsilon": {"folder": str(old_lib / "lib" / "epsilon"), "topic": "lib"},
                "gamma": {
                    "folder": str(spec_home.sources / "gamma"),
                    "topic": "lib",
                    "hint": "mine",
                },
            },
        }
        _state_file(spec_home).parent.mkdir(parents=True, exist_ok=True)
        _state_file(spec_home).write_text(json.dumps(state))
        result = spec_home.run("install", "alpha")
        assert result.returncode == 0, result.stderr
        assert "Regenerated the shelves" in result.stderr
        entries = _state(spec_home)["entries"]
        assert entries["epsilon"]["folder"] == str(spec_home.library / "lib" / "epsilon")
        assert entries["gamma"]["hint"] == "mine"
        for shelf in (_shared(spec_home, "lib"), _claude(spec_home, "lib")):
            assert "epsilon, gamma (mine)" in _description(shelf)
        assert _description(_shared(spec_home, "lib")).startswith("Third party. ")

    def test_no_state_means_nothing_to_regenerate(self, spec_home: HomeEnv):
        old_lib = spec_home.home / ".agents" / "_library"
        shutil.move(str(spec_home.library), str(old_lib))
        assert spec_home.run("install", "alpha").returncode == 0
        assert not _state_file(spec_home).exists()
        assert not _shared(spec_home, "lib").exists()

    def test_a_shelf_that_differs_from_the_state_is_repaired_by_the_next_write(
        self, spec_home: HomeEnv
    ):
        _shelve(spec_home, "gamma", "misc")
        good = _shared(spec_home, "misc").read_bytes()
        _shared(spec_home, "misc").write_text("---\nname: shelf-misc\n---\nstale\n")
        _claude(spec_home, "misc").unlink()
        result = spec_home.run("uninstall", "alpha")
        assert result.returncode == 0, result.stderr
        assert "Regenerated the shelves" in result.stderr
        assert _shared(spec_home, "misc").read_bytes() == good
        assert _claude(spec_home, "misc").is_file()

    def test_shelves_as_the_state_gives_them_are_left_alone(self, spec_home: HomeEnv):
        _shelve(spec_home, "gamma", "misc")
        state = shelf_state_module.load_shelf_state()
        assert isinstance(state, shelf_state_module.ShelfState)
        assert not shelves_module.shelves_out_of_date(state)
        result = spec_home.run("uninstall", "alpha")
        assert "Regenerated" not in result.stderr

    def test_a_corrupt_state_blocks_no_unrelated_write(self, spec_home: HomeEnv):
        _state_file(spec_home).parent.mkdir(parents=True, exist_ok=True)
        _state_file(spec_home).write_text("{broken")
        assert spec_home.run("uninstall", "alpha").returncode == 0
        assert _state_file(spec_home).read_text() == "{broken"

    def test_a_corrupt_state_stops_the_migration_with_exit_1(self, spec_home: HomeEnv):
        old_lib = spec_home.home / ".agents" / "_library"
        shutil.move(str(spec_home.library), str(old_lib))
        _state_file(spec_home).parent.mkdir(parents=True, exist_ok=True)
        _state_file(spec_home).write_text("{broken")
        result = spec_home.run("install", "alpha")
        assert result.returncode == 1
        assert _state_file(spec_home).read_text() == "{broken"
