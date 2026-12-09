"""Slice 3: frontmatter blocks, roots and origin, add, remove, layout migration."""

import json
import logging
import os
import subprocess
from pathlib import Path

import pytest
import send2trash

from conftest import HomeEnv, write_skill
from seam import skillm
from skillm.backend import discovery as discovery_api
from skillm.backend import frontmatter as frontmatter_api
from skillm.backend import library as library_backend
from skillm.backend import links as links_api
from skillm.backend import migration as migration_api
from skillm.backend import trash as trash_api
from skillm.commands import actions as action_commands
from skillm.core import errors as core_errors_api


@pytest.fixture(autouse=True)
def _cwd_in_home(bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    """The cwd is the fake home, which is never a project root."""
    monkeypatch.chdir(bare_home.home)


def _fm(*lines: str) -> str:
    return "---\n" + "\n".join(lines) + "\n---\n\n# body\n"


# --- R33: frontmatter ---


class TestFrontmatterBlocks:
    def test_folded_strip_joins_lines_with_a_space(self):
        fm = frontmatter_api.parse_frontmatter(
            _fm("name: x", "description: >-", "  first line", "  second line", "tags: t")
        )
        assert fm["description"] == "first line second line"
        assert fm["tags"] == "t"

    def test_folded_keeps_a_blank_line_as_a_newline(self):
        fm = frontmatter_api.parse_frontmatter(
            _fm("description: >", "  one", "  two", "", "  three")
        )
        assert fm["description"] == "one two\nthree"

    def test_literal_keeps_line_breaks_and_inner_indent(self):
        fm = frontmatter_api.parse_frontmatter(
            _fm("description: |", "  one", "    two: with colon", "  three", "next: k")
        )
        assert fm["description"] == "one\n  two: with colon\nthree"
        assert fm["next"] == "k"

    def test_literal_strip_indicator(self):
        fm = frontmatter_api.parse_frontmatter(_fm("description: |-", "  a", "  b"))
        assert fm["description"] == "a\nb"

    def test_block_with_colons_does_not_make_keys(self):
        fm = frontmatter_api.parse_frontmatter(
            _fm("description: >-", "  Triggers: 'a', 'b'", "  more: text", "name: n")
        )
        assert set(fm) == {"description", "name"}

    def test_empty_block_is_empty(self):
        fm = frontmatter_api.parse_frontmatter(_fm("description: >-", "name: n"))
        assert fm == {"description": "", "name": "n"}

    def test_double_quoted_over_several_lines(self):
        fm = frontmatter_api.parse_frontmatter(
            _fm('description: "first', '  second: still text"', "name: n")
        )
        assert frontmatter_api.unquote(fm["description"]) == "first second: still text"
        assert fm["name"] == "n"

    def test_single_quoted_over_several_lines_with_doubled_quote(self):
        fm = frontmatter_api.parse_frontmatter(_fm("description: 'it''s", "  fine'"))
        assert frontmatter_api.unquote(fm["description"]) == "it's fine"

    def test_unclosed_quote_does_not_swallow_later_keys(self):
        fm = frontmatter_api.parse_frontmatter(_fm('description: "oops', "name: n"))
        assert fm["name"] == "n"
        assert fm["description"] == '"oops'

    def test_nested_keys_do_not_override_top_level_ones(self):
        fm = frontmatter_api.parse_frontmatter(
            _fm("name: real", "metadata:", "  name: inner", "  description: inner")
        )
        assert fm["name"] == "real"
        assert "description" not in fm

    def test_find_skill_reads_block_description(self, tmp_path: Path):
        folder = tmp_path / "s"
        folder.mkdir()
        (folder / "SKILL.md").write_text(
            _fm("name: s", "description: >-", "  alpha", "  beta"), encoding="utf-8"
        )
        skill = discovery_api.find_skill(folder)
        assert skill is not None
        assert skill.description == "alpha beta"

    def test_idle_cost_uses_the_unquoted_description(self, tmp_path: Path):
        folder = tmp_path / "s"
        folder.mkdir()
        (folder / "SKILL.md").write_text(
            _fm("name: s", 'description: "' + "x" * 38 + '"'), encoding="utf-8"
        )
        skill = discovery_api.find_skill(folder)
        assert skill is not None
        idle, _ = discovery_api.estimate_tokens(skill)
        assert idle == (len("- s") + 38) // 4

    def test_list_shows_both_lines_joined(self, bare_home: HomeEnv):
        folder = bare_home.sources / "blk"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(
            _fm("name: blk", "description: >-", "  one", "  two"), encoding="utf-8"
        )
        result = bare_home.run("list")
        assert result.returncode == 0
        assert "one two" in result.stdout


# --- R1, R3, R3a, R3b: roots, origin, shared names ---


class TestRootsAndOrigin:
    def test_three_roots_and_origin(self, spec_home: HomeEnv):
        write_skill(spec_home.skillm_dir / "rescued" / "zeta", "zeta", "rescued one")
        by_path = {s.path: s for s in discovery_api.scan_all_marked()}
        assert by_path[spec_home.sources / "own" / "alpha"].origin == "own"
        assert by_path[spec_home.sources / "gamma"].origin == "own"
        assert by_path[spec_home.skillm_dir / "rescued" / "zeta"].origin == "own"
        assert by_path[spec_home.library / "lib" / "delta"].origin == "third-party"

    def test_rescued_skill_top_folder_is_its_name(self, bare_home: HomeEnv):
        write_skill(bare_home.skillm_dir / "rescued" / "zeta", "zeta", "d")
        (skill,) = discovery_api.scan_all_marked()
        assert discovery_api.skill_repo_name(skill) == "zeta"

    def test_shadowed_marks_the_losers_only(self, spec_home: HomeEnv):
        marked = discovery_api.scan_all_marked()
        betas = [s for s in marked if s.name == "beta"]
        assert len(betas) == 2
        winner = next(s for s in betas if not s.shadowed)
        assert winner.origin == "own"
        assert next(s for s in betas if s.shadowed).origin == "third-party"
        assert not any(s.shadowed for s in marked if s.name != "beta")

    def test_larger_skill_md_wins_inside_one_origin(self, bare_home: HomeEnv):
        write_skill(bare_home.library / "a" / "x", "x", "short")
        big = write_skill(bare_home.library / "b" / "x", "x", "short")
        (big / "SKILL.md").write_text(
            (big / "SKILL.md").read_text() + "\nmore text\n" * 20, encoding="utf-8"
        )
        picked = [s for s in discovery_api.scan_all_marked() if not s.shadowed]
        assert [s.path for s in picked] == [big]

    def test_depth_limit_is_four_levels(self, bare_home: HomeEnv):
        write_skill(bare_home.sources / "a" / "b" / "c" / "deep4", "deep4", "ok")
        write_skill(bare_home.sources / "a" / "b" / "c" / "d" / "deep5", "deep5", "no")
        assert [s.name for s in discovery_api.scan_all_marked()] == ["deep4"]

    def test_shared_name_lists_candidates_with_top_folders(self, spec_home: HomeEnv):
        err = links_api.resolve_skill("beta", None)
        assert isinstance(err, core_errors_api.CliError)
        assert "--from own" in (err.hint or "")
        assert "--from lib" in (err.hint or "")

    def test_from_picks_the_library_skill(self, spec_home: HomeEnv):
        skill = links_api.resolve_skill("beta", "lib")
        assert not isinstance(skill, core_errors_api.CliError)
        assert skill.origin == "third-party"

    def test_unknown_name_message_is_exact(self, spec_home: HomeEnv):
        err = links_api.resolve_skill("no-such-skill-xyz", None)
        assert isinstance(err, core_errors_api.CliError)
        assert err.kind == "not_found"
        assert err.message == "'no-such-skill-xyz' not found. Run 'skillm list' to see available."


# --- R4: add ---


def _local_repo(tmp: Path) -> Path:
    repo = tmp / "origin-repo"
    write_skill(repo / "skills" / "one", "one", "first")
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@e.invalid",
            "-C",
            str(repo),
            "commit",
            "-q",
            "-m",
            "i",
        ],
        check=True,
    )
    return repo


class TestAddLocal:
    def test_links_a_folder_into_sources(self, bare_home: HomeEnv, tmp_path: Path):
        repo = write_skill(tmp_path / "mine" / "sk", "sk", "d").parent
        rc = action_commands.cmd_add(source=str(repo), force=False)
        assert rc == 0
        link = bare_home.sources / "mine"
        assert link.is_symlink()
        assert link.resolve() == repo.resolve()

    def test_existing_name_fails_without_force(self, bare_home: HomeEnv, tmp_path: Path):
        repo = write_skill(tmp_path / "mine" / "sk", "sk", "d").parent
        assert action_commands.cmd_add(source=str(repo), force=False) == 0
        assert action_commands.cmd_add(source=str(repo), force=False) == 1
        assert bare_home.trashed_sources() == []

    def test_force_replaces_through_the_trash(self, bare_home: HomeEnv, tmp_path: Path):
        old = write_skill(tmp_path / "a" / "mine" / "sk", "sk", "d").parent
        new = write_skill(tmp_path / "b" / "mine" / "sk", "sk", "d").parent
        assert action_commands.cmd_add(source=str(old), force=False) == 0
        assert action_commands.cmd_add(source=str(new), force=True) == 0
        link = bare_home.sources / "mine"
        assert link.resolve() == new.resolve()
        assert bare_home.trashed_sources() == []
        assert (old / "sk" / "SKILL.md").is_file()

    def test_force_over_a_real_folder_trashes_it_whole(self, bare_home: HomeEnv, tmp_path: Path):
        write_skill(bare_home.sources / "mine" / "sk", "sk", "real")
        repo = write_skill(tmp_path / "mine" / "sk", "sk", "d").parent
        assert action_commands.cmd_add(source=str(repo), force=True) == 0
        assert (bare_home.trash / "mine" / "sk" / "SKILL.md").is_file()

    def test_force_removes_a_dangling_link_after_logging_its_target_r26a(
        self, bare_home: HomeEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        source = write_skill(tmp_path / "new" / "SKILL.md", "new", "New").parent
        link = bare_home.sources / "new"
        target = tmp_path / "missing"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target, target_is_directory=True)
        append_log = library_backend.append_action_log

        def log_before_remove(action, skill, folder, logged_target, when=None):
            assert link.is_symlink()
            assert (action, skill, folder, logged_target) == (
                "remove",
                "new",
                bare_home.sources,
                str(target),
            )
            append_log(action, skill, folder, logged_target, when)

        monkeypatch.setattr(library_backend, "append_action_log", log_before_remove)

        assert action_commands.cmd_add(source=str(source), force=True) == 0

        assert link.resolve() == source.resolve()
        assert json.loads((bare_home.skillm_dir / "actions.jsonl").read_text())["target"] == str(
            target
        )

    def test_not_a_directory(self, bare_home: HomeEnv, tmp_path: Path):
        assert action_commands.cmd_add(source=str(tmp_path / "nope"), force=False) == 1


class TestAddGit:
    def test_clone_lands_in_the_library_as_third_party(
        self, bare_home: HomeEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        calls: list[tuple[str, Path]] = []

        def fake_clone(url: str, target: Path) -> tuple[bool, str]:
            calls.append((url, target))
            write_skill(target / "one", "one", "from the fixture")
            return True, ""

        monkeypatch.setattr(skillm, "fetch_git_clone", fake_clone)
        rc = action_commands.cmd_add(source="owner/repo", force=False)
        assert rc == 0
        assert calls == [("https://github.com/owner/repo.git", bare_home.library / "repo")]
        (skill,) = discovery_api.scan_all_marked()
        assert skill.origin == "third-party"

    def test_failed_clone_is_exit_1(self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(skillm, "fetch_git_clone", lambda u, t: (False, "boom"))
        assert action_commands.cmd_add(source="owner/repo", force=False) == 1

    def test_existing_clone_needs_force_and_goes_to_the_trash(
        self, spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        def fake_clone(url: str, target: Path) -> tuple[bool, str]:
            write_skill(target / "fresh", "fresh", "new")
            return True, ""

        monkeypatch.setattr(skillm, "fetch_git_clone", fake_clone)
        assert action_commands.cmd_add(source="https://example.invalid/x/lib.git", force=False) == 1
        assert (spec_home.library / "lib" / "delta").is_dir()

        assert action_commands.cmd_add(source="https://example.invalid/x/lib.git", force=True) == 0
        assert (spec_home.trash / "lib" / "delta" / "SKILL.md").is_file()
        assert (spec_home.library / "lib" / "fresh").is_dir()
        assert not (spec_home.library / "lib" / "delta").exists()

    def test_url_naming_no_folder_is_refused(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(skillm, "fetch_git_clone", lambda u, t: pytest.fail("ran"))
        assert action_commands.cmd_add(source="https://example.invalid/..", force=True) == 1


class TestAddUrl:
    @staticmethod
    def _serve(monkeypatch: pytest.MonkeyPatch, content: str) -> list[str]:
        asked: list[str] = []

        def fake(url: str) -> tuple[str | None, str]:
            asked.append(url)
            return content, ""

        monkeypatch.setattr(skillm, "fetch_url_text", fake)
        return asked

    def test_slug_is_stable_and_tells_urls_apart(self):
        a = library_backend.url_slug("https://example.com/skills/a.md")
        assert a == library_backend.url_slug("https://example.com/skills/a.md")
        assert a.startswith("example-com-skills-a-")
        assert a != library_backend.url_slug("https://example.com/skills/b.md")
        assert library_backend.url_slug("https://example.com/a/b.md") != library_backend.url_slug(
            "https://example.com/a-b.md"
        )

    def test_r53c_credentials_do_not_change_the_library_entry(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        url = "https://example.com:8443/skills/a.md"
        first = url.replace("://", "://alice:first%40token@")
        rotated = url.replace("://", "://other:rotated%40token@")
        self._serve(monkeypatch, "---\nname: served\ndescription: fixture\n---\n")

        assert action_commands.cmd_add(source=first, force=False) == 0
        entry = bare_home.library / library_backend.url_slug(url)
        assert (entry / "served" / "SKILL.md").is_file()
        assert library_backend.plan_add(rotated, force=True).entry == entry
        assert list(bare_home.library.iterdir()) == [entry]

    def test_download_is_saved_in_the_library_as_third_party(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        content = "---\nname: dl\ndescription: Downloaded\n---\n# x\n"
        self._serve(monkeypatch, content)
        url = "https://example-host.com/skills/dl.md"
        assert action_commands.cmd_add(source=url, force=False) == 0
        folder = bare_home.library / library_backend.url_slug(url)
        assert (folder / "dl" / "SKILL.md").read_text() == content
        (skill,) = discovery_api.scan_all_marked()
        assert (skill.name, skill.origin) == ("dl", "third-party")
        assert not (bare_home.sources / "example-host-com").exists()

    def test_name_comes_from_the_url_without_frontmatter_name(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        self._serve(monkeypatch, "---\ndescription: No name\n---\n")
        url = "https://example.com/my-cool-skill.md"
        assert action_commands.cmd_add(source=url, force=False) == 0
        assert (bare_home.library / library_backend.url_slug(url) / "my-cool-skill").is_dir()

    def test_two_urls_of_one_host_do_not_collide(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        self._serve(monkeypatch, "---\nname: s\ndescription: d\n---\n")
        assert action_commands.cmd_add(source="https://example.com/a.md", force=False) == 0
        assert action_commands.cmd_add(source="https://example.com/b.md", force=False) == 0
        assert len(list(bare_home.library.iterdir())) == 2

    def test_existing_fails_without_force_and_skips_the_download(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        asked = self._serve(monkeypatch, "---\nname: s\ndescription: d\n---\n")
        url = "https://example.com/a.md"
        assert action_commands.cmd_add(source=url, force=False) == 0
        assert action_commands.cmd_add(source=url, force=False) == 1
        assert len(asked) == 1

    def test_force_replaces_through_the_trash(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        url = "https://example.com/a.md"
        self._serve(monkeypatch, "---\nname: s\ndescription: old\n---\n")
        assert action_commands.cmd_add(source=url, force=False) == 0
        self._serve(monkeypatch, "---\nname: s\ndescription: new\n---\n")
        assert action_commands.cmd_add(source=url, force=True) == 0
        saved = bare_home.library / library_backend.url_slug(url) / "s" / "SKILL.md"
        assert "new" in saved.read_text()
        assert (
            "old"
            in (bare_home.trash / library_backend.url_slug(url) / "s" / "SKILL.md").read_text()
        )

    def test_path_traversal_in_the_name_is_flattened(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        self._serve(monkeypatch, "---\nname: ../../etc/evil\ndescription: x\n---\n")
        url = "https://example.com/evil.md"
        assert action_commands.cmd_add(source=url, force=False) == 0
        assert (
            bare_home.library / library_backend.url_slug(url) / "etc-evil" / "SKILL.md"
        ).exists()
        assert not (bare_home.skillm_dir.parent / "etc").exists()

    def test_an_unsafe_name_falls_back_to_the_url_file_name(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        self._serve(monkeypatch, "---\nname: a\x00b\ndescription: x\n---\n")
        url = "https://example.com/plain.md"
        assert action_commands.cmd_add(source=url, force=False) == 0
        assert (bare_home.library / library_backend.url_slug(url) / "plain" / "SKILL.md").is_file()

    def test_only_http_and_https(self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(skillm, "fetch_url_text", lambda u: pytest.fail("ran"))
        assert action_commands.cmd_add(source="file:///etc/passwd.md", force=False) == 1

    def test_failed_download(self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(skillm, "fetch_url_text", lambda u: (None, "404"))
        assert action_commands.cmd_add(source="https://example.com/a.md", force=False) == 1
        assert not bare_home.library.exists()


# --- R50, R27b: remove ---


def _remove(name: str) -> int:
    return action_commands.cmd_remove(name=name)


def _link(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target, target_is_directory=True)


def _vetted_copy(env: HomeEnv, clone: str, skill: str) -> Path:
    folder = write_skill(env.skillm_dir / "vetted" / clone / skill, skill, "vetted")
    for path in (folder / "SKILL.md", folder):  # the clone folder stays writable
        path.chmod(path.stat().st_mode & ~0o222)
    return folder


class TestRemove:
    def test_refuses_while_a_skill_is_installed_from_the_clone(self, spec_home: HomeEnv):
        vetted = _vetted_copy(spec_home, "lib", "delta")
        _link(spec_home.home / ".agents" / "skills" / "delta", vetted)
        assert _remove("lib") == 1
        assert (spec_home.library / "lib" / "delta").is_dir()
        assert spec_home.trashed_sources() == []

    def test_names_the_skill_in_the_refusal(self, spec_home: HomeEnv):
        vetted = _vetted_copy(spec_home, "lib", "delta")
        _link(spec_home.home / ".agents" / "skills" / "delta", vetted)
        result = spec_home.run("remove", "lib", "--json")
        assert result.returncode == 1
        assert "'delta' is installed" in result.stderr
        assert json.loads(result.stderr)["error"]["context"]["skills_in_use"] == ["delta"]

    def test_refuses_for_a_link_to_the_clone_itself(self, spec_home: HomeEnv):
        _link(
            spec_home.home / ".claude" / "skills" / "epsilon",
            spec_home.library / "lib" / "epsilon",
        )
        assert _remove("lib") == 1

    def test_refuses_for_an_own_skill_installed_from_the_source(self, spec_home: HomeEnv):
        _link(
            spec_home.home / ".agents" / "skills" / "alpha",
            spec_home.sources / "own" / "alpha",
        )
        assert _remove("own") == 1
        assert (spec_home.sources / "own").is_dir()

    def test_refuses_for_a_skill_in_the_shelf_link_folder(self, spec_home: HomeEnv):
        _link(spec_home.skillm_dir / "shelf" / "gamma", spec_home.sources / "gamma")
        assert _remove("gamma") == 1

    def test_refuses_for_a_skill_named_in_the_shelf_state(self, spec_home: HomeEnv):
        state = {
            "entries": {
                "alpha": {
                    "topic": "t",
                    "folder": str(spec_home.sources / "own" / "alpha"),
                }
            }
        }
        (spec_home.skillm_dir / "shelves.json").write_text(json.dumps(state))
        assert _remove("own") == 1

    def test_unreadable_shelf_state_refuses(self, spec_home: HomeEnv):
        (spec_home.skillm_dir / "shelves.json").write_text("{not json")
        assert _remove("lib") == 1
        assert (spec_home.library / "lib").is_dir()

    def test_unrelated_link_with_the_same_name_does_not_block(self, spec_home: HomeEnv):
        _link(
            spec_home.home / ".agents" / "skills" / "delta",
            spec_home.sources / "own" / "alpha",
        )
        assert _remove("lib") == 0

    def test_a_source_link_goes_to_the_trash(self, spec_home: HomeEnv):
        target_dir = spec_home.sources / "own"
        assert _remove("own") == 0
        assert not target_dir.exists()
        assert spec_home.trashed_sources() == [target_dir]

    def test_a_clone_goes_to_the_trash_and_its_vetted_copy_and_lock_entries_go(
        self, spec_home: HomeEnv
    ):
        _vetted_copy(spec_home, "lib", "delta")
        _vetted_copy(spec_home, "other", "kappa")
        entry = {"repo_url": "https://example.invalid/x.git"}
        lock = {
            "version": 1,
            "skills": {
                "lib/delta": entry,
                "lib/epsilon": entry,
                "other/kappa": entry,
            },
        }
        lock_file = spec_home.skillm_dir / "lock.json"
        lock_file.write_text(json.dumps(lock))
        assert _remove("lib") == 0
        assert not (spec_home.library / "lib").exists()
        assert not (spec_home.skillm_dir / "vetted" / "lib").exists()
        assert (spec_home.skillm_dir / "vetted" / "other" / "kappa").is_dir()
        assert (spec_home.trash / "lib" / "delta" / "SKILL.md").is_file()
        left = json.loads(lock_file.read_text())
        assert list(left["skills"]) == ["other/kappa"]

    def test_a_clone_without_a_lock_file_removes_its_vetted_copy(self, spec_home: HomeEnv):
        _vetted_copy(spec_home, "lib", "delta")
        assert _remove("lib") == 0
        assert not (spec_home.skillm_dir / "vetted" / "lib").exists()
        assert not (spec_home.skillm_dir / "lock.json").exists()

    def test_a_linked_vetted_folder_refuses_and_changes_nothing(
        self, spec_home: HomeEnv, tmp_path: Path
    ):
        outside = tmp_path / "outside"
        write_skill(outside / "delta", "delta", "d")
        vetted = spec_home.skillm_dir / "vetted"
        vetted.mkdir(parents=True)
        _link(vetted / "lib", outside)
        assert _remove("lib") == 1
        assert (spec_home.library / "lib" / "delta").is_dir()
        assert (outside / "delta" / "SKILL.md").is_file()

    def test_the_change_is_logged_once_per_skill(self, spec_home: HomeEnv):
        assert _remove("lib") == 0
        lines = [
            json.loads(x) for x in (spec_home.skillm_dir / "actions.jsonl").read_text().splitlines()
        ]
        assert [(x["action"], x["skill"]) for x in lines] == [
            ("remove", "beta"),
            ("remove", "delta"),
            ("remove", "epsilon"),
        ]

    def test_never_deletes_for_good_when_the_trash_fails(
        self, spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        """R27b: a failed Send2Trash call leaves the clone in place."""

        def fail(_path: str) -> None:
            raise OSError("trash is unavailable")

        monkeypatch.setattr(send2trash, "send2trash", fail)
        assert _remove("lib") == 1
        assert (spec_home.library / "lib" / "delta").is_dir()
        assert spec_home.trashed_sources() == []

    def test_trash_failure_logs_one_control_escaped_line(
        self,
        spec_home: HomeEnv,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ):
        """R27b: failures name the shortened path and escaped error on one line."""

        def fail(_path: str) -> None:
            raise OSError("trash unavailable\n\x1b")

        monkeypatch.setattr(send2trash, "send2trash", fail)
        target = spec_home.home / "bad\npath"
        with caplog.at_level(logging.ERROR, logger="skillm.core.output"):
            assert not trash_api.trash_path(target)
        errors = [
            record.getMessage() for record in caplog.records if record.name == "skillm.core.output"
        ]
        assert len(errors) == 1
        assert "~/bad\\npath" in errors[0]
        assert "trash unavailable\\n\\x1b" in errors[0]
        assert "\n" not in errors[0]

    def test_unknown_and_unsafe_names(self, spec_home: HomeEnv):
        assert _remove("no-such") == 1
        assert _remove("..") == 1
        assert _remove("own/alpha") == 1
        assert (spec_home.sources / "own" / "alpha").is_dir()

    def test_single_skill_source_is_removable_by_its_name(self, spec_home: HomeEnv):
        assert _remove("gamma") == 0
        assert not (spec_home.sources / "gamma").exists()

    @pytest.mark.parametrize("dangling", [False, True], ids=["target", "dangling"])
    def test_removing_a_source_link_logs_its_target_before_unlinking_r26a(
        self,
        spec_home: HomeEnv,
        monkeypatch: pytest.MonkeyPatch,
        dangling: bool,
    ):
        target = spec_home.home / "external" / "linked"
        if not dangling:
            target = write_skill(target, "linked", "Linked")
        link = spec_home.sources / "linked"
        link.symlink_to(target, target_is_directory=True)
        append_log = action_commands.append_action_log

        def log_before_remove(action, skill, folder, logged_target, when=None):
            assert link.is_symlink()
            assert (action, skill, folder, logged_target) == (
                "remove",
                "linked",
                spec_home.sources,
                str(target),
            )
            append_log(action, skill, folder, logged_target, when)

        monkeypatch.setattr(action_commands, "append_action_log", log_before_remove)

        assert _remove("linked") == 0

        assert not os.path.lexists(link)
        if dangling:
            assert not target.exists()
        else:
            assert (target / "SKILL.md").read_text().endswith("# linked\n")
        record = json.loads((spec_home.skillm_dir / "actions.jsonl").read_text())
        assert record["target"] == str(target)

    def test_cli_exit_code_and_output(self, spec_home: HomeEnv):
        vetted = _vetted_copy(spec_home, "lib", "delta")
        _link(spec_home.home / ".agents" / "skills" / "delta", vetted)
        result = spec_home.run("remove", "lib")
        assert result.returncode == 1
        assert "delta" in result.stderr
        assert (spec_home.library / "lib").is_dir()


# --- R48: migration ---


def _old_layout(env: HomeEnv) -> tuple[Path, Path]:
    agents = env.home / ".agents"
    old_lib = agents / "_library"
    write_skill(old_lib / "lib" / "delta", "delta", "old library skill")
    old_shelf = agents / "shelf"
    _link(old_shelf / "delta", old_lib / "lib" / "delta")
    _link(old_shelf / "alpha", env.sources / "own" / "alpha")
    return old_lib, old_shelf


class TestMigration:
    def test_moves_library_and_shelf_once(
        self, spec_home: HomeEnv, caplog: pytest.LogCaptureFixture
    ):
        import shutil

        shutil.rmtree(spec_home.library)
        old_lib, old_shelf = _old_layout(spec_home)
        with caplog.at_level(logging.INFO):
            assert migration_api.migrate_old_layout() == 0
        assert not old_lib.exists() and not old_shelf.exists()
        assert (spec_home.library / "lib" / "delta" / "SKILL.md").is_file()
        assert (spec_home.skillm_dir / "shelf" / "delta").is_symlink()
        assert "Moved" in caplog.text and "_library" in caplog.text

    def test_shelf_links_into_the_old_library_are_retargeted(self, bare_home: HomeEnv):
        _, _ = _old_layout(bare_home)
        assert migration_api.migrate_old_layout() == 0
        moved = bare_home.skillm_dir / "shelf" / "delta"
        assert os.readlink(moved) == str(bare_home.library / "lib" / "delta")
        assert (moved / "SKILL.md").is_file()
        untouched = bare_home.skillm_dir / "shelf" / "alpha"
        assert os.readlink(untouched) == str(bare_home.sources / "own" / "alpha")

    def test_second_run_changes_nothing(self, bare_home: HomeEnv):
        _old_layout(bare_home)
        assert migration_api.migrate_old_layout() == 0
        before = sorted(p.name for p in bare_home.skillm_dir.rglob("*"))
        assert migration_api.migrate_old_layout() == 0
        assert sorted(p.name for p in bare_home.skillm_dir.rglob("*")) == before

    def test_nothing_to_migrate_creates_nothing(self, bare_home: HomeEnv):
        assert migration_api.migrate_old_layout() == 0
        assert not bare_home.skillm_dir.exists()

    def test_conflict_changes_nothing_and_exits_1(
        self, bare_home: HomeEnv, caplog: pytest.LogCaptureFixture
    ):
        old_lib, old_shelf = _old_layout(bare_home)
        write_skill(bare_home.library / "other" / "x", "x", "already new")
        with caplog.at_level(logging.ERROR):
            assert migration_api.migrate_old_layout() == 1
        assert (old_lib / "lib" / "delta").is_dir()
        assert old_shelf.is_dir()
        assert not (bare_home.skillm_dir / "shelf").exists()
        assert "_library" in caplog.text and "_skillm/library" in caplog.text

    def test_only_one_of_the_two_conflicts_still_moves_neither(self, bare_home: HomeEnv):
        old_lib, old_shelf = _old_layout(bare_home)
        (bare_home.skillm_dir / "shelf").mkdir(parents=True)
        assert migration_api.migrate_old_layout() == 1
        assert old_lib.is_dir()
        assert old_shelf.is_dir()

    def test_an_old_path_that_is_a_file_is_refused(self, bare_home: HomeEnv):
        (bare_home.home / ".agents").mkdir(parents=True)
        (bare_home.home / ".agents" / "_library").write_text("x")
        assert migration_api.migrate_old_layout() == 1
        assert (bare_home.home / ".agents" / "_library").is_file()

    def test_a_successful_add_migrates_the_layout(self, bare_home: HomeEnv):
        _old_layout(bare_home)
        source = write_skill(bare_home.home / "new", "new", "own")
        result = bare_home.run("add", str(source))
        assert result.returncode == 0, result.stderr
        assert (bare_home.library / "lib" / "delta" / "SKILL.md").is_file()
        assert "Moved" in result.stderr

    @pytest.mark.parametrize("argv", [["list"], ["info", "delta"], ["doctor"]])
    def test_a_read_only_command_moves_nothing(self, bare_home: HomeEnv, argv: list[str]):
        old_lib, old_shelf = _old_layout(bare_home)
        result = bare_home.run(*argv)
        assert "Moved" not in result.stderr
        assert (old_lib / "lib" / "delta").is_dir() and old_shelf.is_dir()
        assert not bare_home.skillm_dir.exists()

    def test_a_command_stops_on_a_conflict(self, bare_home: HomeEnv):
        _old_layout(bare_home)
        write_skill(bare_home.library / "other" / "x", "x", "already new")
        result = bare_home.run("remove", "lib")
        assert result.returncode == 1
        assert (bare_home.home / ".agents" / "_library").is_dir()

    def test_install_folder_links_into_old_folders_are_repointed(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ):
        old_lib, _ = _old_layout(bare_home)
        claude = bare_home.scratch / "claude-config"
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
        shared = bare_home.home / ".agents" / "skills"
        _link(shared / "delta", old_lib / "lib" / "delta")  # absolute
        (claude / "skills").mkdir(parents=True)
        rel = os.path.relpath(old_lib / "lib" / "delta", claude / "skills")
        (claude / "skills" / "delta").symlink_to(rel)  # relative
        (shared / "via-shelf").symlink_to("../shelf/delta")
        _link(shared / "alpha", bare_home.sources / "own" / "alpha")
        (shared / "outside").symlink_to("/nonexistent/_library/lib/delta")
        assert migration_api.migrate_old_layout() == 0
        new_delta = str(bare_home.library / "lib" / "delta")
        assert os.readlink(shared / "delta") == new_delta
        assert os.readlink(claude / "skills" / "delta") == new_delta
        assert os.readlink(shared / "via-shelf") == str(bare_home.skillm_dir / "shelf" / "delta")
        assert (shared / "via-shelf" / "SKILL.md").is_file()
        assert os.readlink(shared / "alpha") == str(bare_home.sources / "own" / "alpha")
        assert os.readlink(shared / "outside") == "/nonexistent/_library/lib/delta"
        assert not list(shared.glob(".*skillm-tmp"))

    def test_relative_shelf_link_resolves_from_the_old_shelf(self, bare_home: HomeEnv):
        _, old_shelf = _old_layout(bare_home)
        (old_shelf / "rel").symlink_to("../_library/lib/delta")
        assert migration_api.migrate_old_layout() == 0
        moved = bare_home.skillm_dir / "shelf" / "rel"
        assert os.readlink(moved) == str(bare_home.library / "lib" / "delta")

    def test_an_interrupted_run_is_finished_by_the_next(self, bare_home: HomeEnv):
        old_lib, old_shelf = _old_layout(bare_home)
        shared = bare_home.home / ".agents" / "skills"
        _link(shared / "delta", old_lib / "lib" / "delta")
        bare_home.skillm_dir.mkdir(parents=True)
        old_lib.rename(bare_home.library)  # stopped after the first move
        assert migration_api.migrate_old_layout() == 0
        assert not old_shelf.exists()
        assert (shared / "delta" / "SKILL.md").is_file()
