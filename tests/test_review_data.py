"""Review data: usage per skill, installer and date, rows, leftovers, `dashboard --json`.

R22a, R23a, R24 (the column table), R24c (token estimate), R24d (values are text),
R25 to R25b, R26. Every test builds its own home under tmp (conftest); the transcripts
and sessions come from usage_fixtures or are written inline.
"""

import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from seam import skillm
import usage_fixtures
from conftest import HomeEnv, write_skill

UTC = timezone.utc
NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)


def days_ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


def own(env: HomeEnv, name: str, description: str = "Own skill") -> Path:
    return write_skill(env.sources / "own" / name, name, description)


def vetted(
    env: HomeEnv, clone: str, name: str, description: str = "Library skill"
) -> Path:
    return write_skill(env.skillm_dir / "vetted" / clone / name, name, description)


def link(env: HomeEnv, name: str, target: Path, *, claude=True, shared=True) -> None:
    folders = []
    if claude:
        folders.append(env.home / ".claude" / "skills")
    if shared:
        folders.append(env.home / ".agents" / "skills")
    for folder in folders:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).symlink_to(target, target_is_directory=True)


def shelve(env: HomeEnv, entries: dict[str, tuple[Path, str]]) -> None:
    """Write the shelf state and the shelf links for name -> (folder, topic)."""
    state = skillm.ShelfState()
    links = env.skillm_dir / "shelf"
    links.mkdir(parents=True, exist_ok=True)
    for name, (folder, topic) in entries.items():
        state.entries[name] = skillm.ShelfEntry(name, str(folder), topic)
        (links / name).symlink_to(folder, target_is_directory=True)
    skillm.save_shelf_state(state)


def log(name: str, action: str, when: datetime) -> None:
    skillm.append_action_log(action, name, "/x/folder", "/x/target", when)


def use(skill: str, session: str, when: datetime, harness: str = "claude"):
    return skillm.SkillUse(skill, harness, session, when)


def rows(*uses: skillm.SkillUse, now: datetime = NOW) -> dict[str, dict]:
    data = skillm.UsageData(list(uses))
    found, _ = skillm.build_review_rows(data, now)
    return {r.name: r.as_dict() for r in found}


def warnings_of(*uses: skillm.SkillUse) -> list[str]:
    return skillm.build_review_rows(skillm.UsageData(list(uses)), NOW)[1]


def set_mtime(path: Path, when: datetime) -> None:
    stamp = when.timestamp()
    os.utime(path, (stamp, stamp), follow_symlinks=False)


class TestRowsAndColumns:
    def test_an_installed_link_fills_every_column(self, bare_home: HomeEnv) -> None:
        folder = own(bare_home, "alpha", "Does alpha things")
        link(bare_home, "alpha", folder)
        log("alpha", "install", days_ago(30))
        row = rows(use("alpha", "s1", days_ago(2)), use("alpha", "s2", days_ago(3)))[
            "alpha"
        ]
        assert row["tier"] == "installed"
        assert row["origin"] == "own"
        assert row["real_folder"] is False
        assert row["description"] == "Does alpha things"
        assert row["folder"] == str(folder.resolve())
        assert row["uses"] == {"claude": 2, "codex": 0, "total": 2}
        assert row["last_used"] == days_ago(2).isoformat(timespec="seconds")
        assert row["state"] == "active"
        assert row["suggestion"] is None  # state active, tier installed: same
        assert row["installer"] == {"name": "skillm", "evidence": None}
        assert row["installed_at"] == days_ago(30).isoformat(timespec="seconds")
        assert sorted(row["install_folders"]) == sorted(
            [
                str(bare_home.home / ".claude" / "skills"),
                str(bare_home.home / ".agents" / "skills"),
            ]
        )
        assert row["note"] is None
        assert row["leftover"] is False
        assert row["broken"] is False
        json.dumps(row)  # every value is JSON-ready

    def test_one_row_per_name_even_in_two_install_folders(
        self, bare_home: HomeEnv
    ) -> None:
        link(bare_home, "alpha", own(bare_home, "alpha"))
        assert list(rows()) == ["alpha"]

    def test_a_real_folder_is_marked(self, bare_home: HomeEnv) -> None:
        write_skill(bare_home.home / ".claude" / "skills" / "solo", "solo", "A copy")
        row = rows()["solo"]
        assert row["real_folder"] is True
        assert row["tier"] == "installed"
        assert row["install_folders"] == [str(bare_home.home / ".claude" / "skills")]

    def test_a_vetted_copy_is_third_party(self, bare_home: HomeEnv) -> None:
        link(bare_home, "delta", vetted(bare_home, "lib", "delta"))
        link(bare_home, "alpha", own(bare_home, "alpha"))
        found = rows()
        assert found["delta"]["origin"] == "third-party"
        assert found["alpha"]["origin"] == "own"

    def test_a_shelf_is_no_row_and_not_a_skill_in_the_listing(
        self, bare_home: HomeEnv
    ) -> None:
        gamma = own(bare_home, "gamma")
        shelve(bare_home, {"gamma": (gamma, "misc")})
        for folder in (".claude/skills", ".agents/skills"):
            write_skill(bare_home.home / folder / "shelf-misc", "shelf-misc", "Shelf")
        # a real folder with the shelf prefix is a generated shelf even without state
        write_skill(
            bare_home.home / ".claude" / "skills" / "shelf-old", "shelf-old", "Old"
        )
        assert list(rows()) == ["gamma"]

    def test_a_link_to_a_skill_named_like_a_shelf_is_a_row(
        self, bare_home: HomeEnv
    ) -> None:
        folder = own(bare_home, "shelf-life")
        link(bare_home, "shelf-life", folder)
        assert list(rows()) == ["shelf-life"]

    def test_hidden_and_ignored_entries_are_skipped(self, bare_home: HomeEnv) -> None:
        skills = bare_home.home / ".claude" / "skills"
        write_skill(skills / ".system", "system", "x")
        write_skill(skills / "node_modules", "nm", "x")
        (skills / "plain-file").write_text("not a skill", encoding="utf-8")
        (skills / "no-skill-md").mkdir()
        assert rows() == {}

    def test_a_broken_link_is_a_row_without_a_skill(self, bare_home: HomeEnv) -> None:
        skills = bare_home.home / ".claude" / "skills"
        skills.mkdir(parents=True)
        (skills / "ghost").symlink_to(
            bare_home.home / "nowhere", target_is_directory=True
        )
        row = rows()["ghost"]
        assert row["broken"] is True
        assert row["tokens"] == 0
        assert row["description"] is None

    def test_a_description_with_markup_stays_a_plain_string(
        self, bare_home: HomeEnv
    ) -> None:
        text = "<script>alert(1)</script> & <b>bold</b>"
        link(bare_home, "alpha", own(bare_home, "alpha", text))
        data = skillm.dashboard_document(now=NOW, usage=skillm.UsageData())
        assert data["rows"][0]["description"] == text  # type: ignore[index]
        assert text in json.dumps(data, ensure_ascii=False)

    def test_an_alias_counts_a_read_by_folder_name(self, bare_home: HomeEnv) -> None:
        folder = write_skill(bare_home.sources / "own" / "ugly-dir", "pretty", "x")
        link(bare_home, "pretty", folder)
        found = rows(use("ugly-dir", "s1", days_ago(1)))
        assert found["pretty"]["uses"]["claude"] == 1

    def test_the_rows_are_sorted_by_name(self, bare_home: HomeEnv) -> None:
        for name in ("zeta", "alpha", "mid"):
            link(bare_home, name, own(bare_home, name))
        assert list(rows()) == ["alpha", "mid", "zeta"]


class TestShelvedAndShared:
    def test_a_shelved_skill_has_its_topic_and_name_cost(
        self, bare_home: HomeEnv
    ) -> None:
        gamma = own(bare_home, "gamma-skill-name", "x" * 400)
        shelve(bare_home, {"gamma-skill-name": (gamma, "misc")})
        row = rows()["gamma-skill-name"]
        assert row["tier"] == "shelved"
        assert row["shelf"] == "misc"
        assert row["install_folders"] == []
        assert row["tokens"] == len("gamma-skill-name") // 4
        assert row["idle_tokens"] == (len("- gamma-skill-name") + 400) // 4

    def test_a_shelved_entry_with_a_missing_folder_is_a_broken_row(
        self, bare_home: HomeEnv
    ) -> None:
        shelve(bare_home, {"gone": (own(bare_home, "gone"), "misc")})
        shutil.rmtree(bare_home.sources / "own" / "gone")
        row = rows()["gone"]
        assert row["tier"] == "shelved"
        assert row["broken"] is True

    def test_installed_and_shelved_is_one_installed_row_with_a_conflict(
        self, bare_home: HomeEnv
    ) -> None:
        folder = own(bare_home, "alpha")
        link(bare_home, "alpha", folder)
        shelve(bare_home, {"alpha": (folder, "misc")})
        found = rows()
        assert list(found) == ["alpha"]
        assert found["alpha"]["tier"] == "installed"
        assert found["alpha"]["shelf"] == "misc"
        assert "installed and on the shelf 'misc'" in found["alpha"]["conflict"]
        assert found["alpha"]["tokens"] is not None

    def test_a_shared_name_takes_the_own_skill_and_lists_the_other(
        self, bare_home: HomeEnv
    ) -> None:
        mine = own(bare_home, "alpha", "Own alpha")
        theirs = vetted(bare_home, "lib", "alpha", "Library alpha " + "y" * 500)
        link(bare_home, "alpha", theirs, claude=True, shared=False)
        link(bare_home, "alpha", mine, claude=False, shared=True)
        row = rows()["alpha"]
        assert row["folder"] == str(mine.resolve())
        assert row["origin"] == "own"
        assert row["shared_with"] == [str(theirs.resolve())]
        assert len(row["install_folders"]) == 2

    def test_a_shared_name_between_two_own_skills_takes_the_larger(
        self, bare_home: HomeEnv
    ) -> None:
        small = write_skill(bare_home.sources / "a" / "alpha", "alpha", "s")
        big = write_skill(bare_home.sources / "b" / "alpha", "alpha", "b" * 300)
        link(bare_home, "alpha", small, claude=True, shared=False)
        link(bare_home, "alpha", big, claude=False, shared=True)
        row = rows()["alpha"]
        assert row["folder"] == str(big.resolve())
        assert row["shared_with"] == [str(small.resolve())]

    def test_a_corrupt_shelf_state_is_a_warning_and_installed_rows_stay(
        self, bare_home: HomeEnv
    ) -> None:
        link(bare_home, "alpha", own(bare_home, "alpha"))
        bare_home.skillm_dir.mkdir(parents=True, exist_ok=True)
        (bare_home.skillm_dir / "shelves.json").write_text("{nope", encoding="utf-8")
        assert list(rows()) == ["alpha"]
        assert any("shelf state" in w for w in warnings_of())


class TestTokens:
    def test_installed_is_the_idle_cost_with_nothing_beside_it(
        self, bare_home: HomeEnv
    ) -> None:
        link(bare_home, "alpha", own(bare_home, "alpha", "z" * 100))
        row = rows()["alpha"]
        assert row["tokens"] == (len("- alpha") + 100) // skillm.CHARS_PER_TOKEN
        assert row["idle_tokens"] is None


class TestStateAndSuggestion:
    def setup_method(self) -> None:
        self.names = {
            "fresh": (days_ago(2), None),
            "busy": (days_ago(100), days_ago(5)),
            "old": (days_ago(200), days_ago(120)),
            "idle": (days_ago(200), None),
        }

    def build(self, env: HomeEnv, tier: str) -> dict[str, dict]:
        uses = []
        for name, (installed, used) in self.names.items():
            folder = own(env, name)
            if tier == "installed":
                link(env, name, folder)
            else:
                shelve_more(env, name, folder)
            log(name, "install", installed)
            if used:
                uses.append(use(name, "s", used))
        return rows(*uses)

    def test_state_by_age_and_use(self, bare_home: HomeEnv) -> None:
        found = self.build(bare_home, "installed")
        assert {n: r["state"] for n, r in found.items()} == {
            "fresh": "new",
            "busy": "active",
            "old": "dormant",
            "idle": "unused",
        }

    def test_the_suggestion_differs_from_an_installed_tier_only(
        self, bare_home: HomeEnv
    ) -> None:
        found = self.build(bare_home, "installed")
        assert {n: r["suggestion"] for n, r in found.items()} == {
            "fresh": None,  # new: empty
            "busy": None,  # active: installed, the same as the tier
            "old": "shelved",
            "idle": "library",
        }

    def test_the_suggestion_for_shelved_rows(self, bare_home: HomeEnv) -> None:
        found = self.build(bare_home, "shelved")
        assert {n: r["suggestion"] for n, r in found.items()} == {
            "fresh": None,
            "busy": "installed",
            "old": None,  # dormant: shelved, the same as the tier
            "idle": "library",
        }


def shelve_more(env: HomeEnv, name: str, folder: Path) -> None:
    state = skillm.load_shelf_state()
    assert isinstance(state, skillm.ShelfState)
    state.entries[name] = skillm.ShelfEntry(name, str(folder), "misc")
    links = env.skillm_dir / "shelf"
    links.mkdir(parents=True, exist_ok=True)
    (links / name).symlink_to(folder, target_is_directory=True)
    skillm.save_shelf_state(state)


class TestInstallDate:
    def test_the_first_install_in_the_log_wins_over_later_ones_and_the_link(
        self, bare_home: HomeEnv
    ) -> None:
        link(bare_home, "alpha", own(bare_home, "alpha"))
        log("alpha", "install", days_ago(40))
        log("alpha", "install", days_ago(60))
        log("alpha", "uninstall", days_ago(100))
        log("alpha", "install", days_ago(1))
        skill_link = bare_home.home / ".claude" / "skills" / "alpha"
        set_mtime(skill_link, days_ago(2))
        row = rows()["alpha"]
        assert row["installed_at"] == days_ago(60).isoformat(timespec="seconds")
        assert row["state"] == "unused"  # a link made yesterday does not make it new

    def test_without_a_log_entry_the_link_date_is_used(
        self, bare_home: HomeEnv
    ) -> None:
        link(bare_home, "alpha", own(bare_home, "alpha"))
        for folder in (".claude/skills", ".agents/skills"):
            set_mtime(bare_home.home / folder / "alpha", days_ago(3))
        row = rows()["alpha"]
        assert row["installed_at"] == days_ago(3).isoformat(timespec="seconds")
        assert row["state"] == "new"

    def test_a_real_folder_uses_the_folders_date(self, bare_home: HomeEnv) -> None:
        folder = write_skill(
            bare_home.home / ".claude" / "skills" / "solo", "solo", "x"
        )
        set_mtime(folder, days_ago(50))
        assert rows()["solo"]["installed_at"] == days_ago(50).isoformat(
            timespec="seconds"
        )

    def test_a_shelve_line_alone_is_no_install_date(self, bare_home: HomeEnv) -> None:
        folder = own(bare_home, "gamma")
        shelve(bare_home, {"gamma": (folder, "misc")})
        set_mtime(bare_home.skillm_dir / "shelf" / "gamma", days_ago(9))
        log("gamma", "shelve", days_ago(1))
        row = rows()["gamma"]
        assert row["installed_at"] == days_ago(9).isoformat(timespec="seconds")
        assert row["installer"]["name"] == "skillm"

    def test_a_log_line_with_odd_fields_is_ignored(self, bare_home: HomeEnv) -> None:
        link(bare_home, "alpha", own(bare_home, "alpha"))
        bare_home.skillm_dir.mkdir(parents=True)
        lines = [
            json.dumps({"action": ["install"], "skill": "alpha", "time": "x"}),
            json.dumps({"action": "install", "skill": 7}),
            json.dumps({"action": "install", "skill": "alpha", "time": "not a time"}),
            "{broken",
        ]
        (bare_home.skillm_dir / "actions.jsonl").write_text(
            "\n".join(lines), encoding="utf-8"
        )
        row = rows()["alpha"]
        assert row["installer"]["name"] == "skillm"  # a bad time still says who
        assert row["installed_at"] is not None  # the link's date

    def test_an_unreadable_log_is_a_warning(self, bare_home: HomeEnv) -> None:
        link(bare_home, "alpha", own(bare_home, "alpha"))
        bare_home.skillm_dir.mkdir(parents=True)
        (bare_home.skillm_dir / "actions.jsonl").mkdir()
        assert rows()["alpha"]["installer"]["name"] == "unknown"
        assert any("action log" in w for w in warnings_of())


WRANGLER = Path(".config") / ".wrangler" / "agents-skills-install.jsonc"


def write_wrangler(env: HomeEnv, text: str) -> None:
    path = env.home / WRANGLER
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def write_skill_lock(env: HomeEnv, data: object) -> None:
    path = env.home / ".agents" / ".skill-lock.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        data if isinstance(data, str) else json.dumps(data), encoding="utf-8"
    )


def skill_lock(sources: dict[str, str]) -> dict[str, object]:
    """A `.skill-lock.json` in the shape the `skills` tool writes (checked 2026-12-05)."""
    entry = {
        "sourceType": "github",
        "skillPath": "skills/x/SKILL.md",
        "skillFolderHash": "abc123",
        "installedAt": "2026-11-01T10:00:00.000Z",
    }
    return {
        "version": 3,
        "skills": {
            name: {**entry, "source": src, "sourceUrl": f"https://github.com/{src}.git"}
            for name, src in sources.items()
        },
        "dismissed": {},
        "lastSelectedAgents": ["claude-code"],
    }


class TestInstaller:
    def setup_method(self) -> None:
        self.names = ("a1", "a2", "a3", "a4")

    def mk(self, env: HomeEnv) -> None:
        for name in self.names:
            link(env, name, own(env, name))

    def test_the_log_comes_first_then_wrangler_then_the_skills_tool_then_unknown(
        self, bare_home: HomeEnv
    ) -> None:
        self.mk(bare_home)
        log("a1", "install", days_ago(40))
        write_wrangler(
            bare_home,
            """// the wrangler record
{
  "skills": {"a1": {"source": "w/one"}, "a2": {"source": "w/two"},}, /* trailing */
}
""",
        )
        write_skill_lock(bare_home, skill_lock({"a2": "l/two", "a3": "l/three"}))
        found = rows()
        assert found["a1"]["installer"] == {"name": "skillm", "evidence": None}
        assert found["a2"]["installer"]["name"] == "wrangler"
        assert "w/two" in found["a2"]["installer"]["evidence"]
        assert "agents-skills-install.jsonc" in found["a2"]["installer"]["evidence"]
        assert found["a3"]["installer"]["name"] == "skills-cli"
        assert "l/three" in found["a3"]["installer"]["evidence"]
        assert found["a4"]["installer"] == {"name": "unknown", "evidence": None}

    def test_the_real_wrangler_record_names_no_skill(self, bare_home: HomeEnv) -> None:
        self.mk(bare_home)
        agent = {"name": "a1", "rosie": {"id": "a2", "globalPath": "/x/skills"}}
        record = {
            "version": 1,
            "accepted": True,
            "date": "2026-11-01",
            "detectedAgents": [agent],
            "installFailed": False,
        }
        write_wrangler(bare_home, json.dumps(record))
        found = rows()
        assert {r["installer"]["name"] for r in found.values()} == {"unknown"}
        assert warnings_of() == []

    def test_a_record_may_list_names(self, bare_home: HomeEnv) -> None:
        self.mk(bare_home)
        write_wrangler(bare_home, '{"skills": ["a1", {"name": "a2"}, 5, null]}')
        found = rows()
        assert found["a1"]["installer"]["name"] == "wrangler"
        assert found["a2"]["installer"]["name"] == "wrangler"
        assert found["a3"]["installer"]["name"] == "unknown"

    @pytest.mark.parametrize(
        "text",
        [
            "{not json",
            "[]",
            '"a string"',
            '{"skills": 5}',
            '{"skills": {"a1": "text", "a2": [1], "a3": null}}',
            "[" * 200_000,
            "",
            "\ufeff",
        ],
    )
    def test_a_malformed_record_never_breaks_the_rows(
        self, bare_home: HomeEnv, text: str
    ) -> None:
        self.mk(bare_home)
        write_wrangler(bare_home, text)
        write_skill_lock(bare_home, text)
        found = rows()
        assert set(found) == set(self.names)
        for name in ("a4",):
            assert found[name]["installer"]["name"] == "unknown"

    def test_a_record_over_the_size_cap_is_skipped_with_a_warning(
        self, bare_home: HomeEnv
    ) -> None:
        self.mk(bare_home)
        padding = " " * (skillm.RECORD_MAX_BYTES + 1)
        write_skill_lock(bare_home, '{"skills": {"a1": {}}}' + padding)
        assert rows()["a1"]["installer"]["name"] == "unknown"
        assert any("over" in w for w in warnings_of())

    def test_a_record_that_is_a_folder_is_a_warning(self, bare_home: HomeEnv) -> None:
        self.mk(bare_home)
        (bare_home.home / ".agents" / ".skill-lock.json").mkdir(parents=True)
        assert any("not a regular file" in w for w in warnings_of())

    def test_evidence_is_one_short_line(self, bare_home: HomeEnv) -> None:
        self.mk(bare_home)
        source = "line one\nline two " + "z" * 1000
        write_skill_lock(bare_home, {"skills": {"a1": {"source": source}}})
        evidence = rows()["a1"]["installer"]["evidence"]
        assert "\n" not in evidence
        assert len(evidence) < 400


class TestJsonc:
    def test_comments_and_trailing_commas_go_but_not_inside_strings(self) -> None:
        text = '{"url": "http://x//y", "n": "a,}", /* c */ "list": [1, 2,], // end\n}'
        assert json.loads(skillm.strip_jsonc(text)) == {
            "url": "http://x//y",
            "n": "a,}",
            "list": [1, 2],
        }

    def test_an_escaped_quote_does_not_end_the_string(self) -> None:
        text = r'{"a": "q\" // not a comment"}'
        assert json.loads(skillm.strip_jsonc(text)) == {"a": 'q" // not a comment'}

    def test_an_unclosed_comment_swallows_the_rest(self) -> None:
        assert json.loads(skillm.strip_jsonc('{"a": 1} /* open')) == {"a": 1}


class TestNotes:
    def put(self, env: HomeEnv, data: object) -> None:
        env.skillm_dir.mkdir(parents=True, exist_ok=True)
        text = data if isinstance(data, str) else json.dumps(data)
        (env.skillm_dir / "notes.json").write_text(text, encoding="utf-8")

    def test_a_note_shows_on_its_row(self, bare_home: HomeEnv) -> None:
        link(bare_home, "alpha", own(bare_home, "alpha"))
        link(bare_home, "beta", own(bare_home, "beta"))
        self.put(
            bare_home,
            {
                "version": 1,
                "notes": {"alpha": "keep this <b>one</b>", "beta": 5, "zzz": "x"},
            },
        )
        found = rows()
        assert found["alpha"]["note"] == "keep this <b>one</b>"
        assert found["beta"]["note"] is None

    @pytest.mark.parametrize(
        "data", ["{bad", [], {"version": 2, "notes": {}}, {"notes": []}, "[" * 200_000]
    )
    def test_a_bad_file_is_a_warning_and_no_notes(
        self, bare_home: HomeEnv, data: object
    ) -> None:
        link(bare_home, "alpha", own(bare_home, "alpha"))
        self.put(bare_home, data)
        assert rows()["alpha"]["note"] is None
        assert any("notes.json" in w for w in warnings_of())

    def test_the_notes_file_is_never_created_by_reading(
        self, bare_home: HomeEnv
    ) -> None:
        link(bare_home, "alpha", own(bare_home, "alpha"))
        rows()
        assert not (bare_home.skillm_dir / "notes.json").exists()


class TestLeftovers:
    def codex_skill(self, env: HomeEnv, name: str) -> Path:
        return write_skill(env.home / ".codex" / "skills" / name, name, f"Old {name}")

    def test_a_skill_in_the_codex_folder_is_a_leftover(
        self, bare_home: HomeEnv
    ) -> None:
        self.codex_skill(bare_home, "old-one")
        found = skillm.find_leftovers()
        assert [(f.name, f.harness) for f in found] == [("old-one", "codex")]
        assert found[0].is_link is False
        assert found[0].as_dict()["real_folder"] is True
        json.dumps(found[0].as_dict())

    def test_links_count_and_the_target_is_reported(self, bare_home: HomeEnv) -> None:
        target = own(bare_home, "alpha")
        folder = bare_home.home / ".codex" / "skills"
        folder.mkdir(parents=True)
        (folder / "alpha").symlink_to(target, target_is_directory=True)
        (found,) = skillm.find_leftovers()
        assert found.is_link is True
        assert found.resolved == target.resolve()

    def test_hidden_broken_and_non_skill_entries_are_skipped(
        self, bare_home: HomeEnv
    ) -> None:
        folder = bare_home.home / ".codex" / "skills"
        write_skill(folder / ".system" / "inner", "inner", "x")
        write_skill(folder / ".hidden", "hidden", "x")
        (folder / "no-skill").mkdir()
        (folder / "a-file").write_text("x", encoding="utf-8")
        (folder / "broken").symlink_to(
            bare_home.home / "gone", target_is_directory=True
        )
        assert skillm.find_leftovers() == []

    def test_no_codex_folder_is_no_leftover(self, bare_home: HomeEnv) -> None:
        assert skillm.find_leftovers() == []

    def test_a_codex_skills_folder_that_is_the_shared_folder_holds_none(
        self, bare_home: HomeEnv
    ) -> None:
        link(bare_home, "alpha", own(bare_home, "alpha"))
        (bare_home.home / ".codex").mkdir()
        (bare_home.home / ".codex" / "skills").symlink_to(
            bare_home.home / ".agents" / "skills", target_is_directory=True
        )
        assert skillm.find_leftovers() == []
        assert list(rows()) == ["alpha"]

    def test_codex_home_follows_the_env_variable(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        elsewhere = bare_home.scratch / "codex-elsewhere"
        write_skill(elsewhere / "skills" / "moved", "moved", "x")
        self.codex_skill(bare_home, "in-home")
        monkeypatch.setenv("CODEX_HOME", str(elsewhere))
        assert [f.name for f in skillm.find_leftovers()] == ["moved"]

    def test_a_leftover_row_has_no_tier_suggestion_or_listing_cost(
        self, bare_home: HomeEnv
    ) -> None:
        self.codex_skill(bare_home, "old-one")
        row = rows()["old-one"]
        assert row["tier"] == "leftover"
        assert row["leftover"] is True
        assert row["suggestion"] is None
        assert row["tokens"] is None
        assert row["idle_tokens"] is not None
        assert row["leftover_folders"] == [str(bare_home.home / ".codex" / "skills")]
        assert row["install_folders"] == []

    def test_a_name_both_installed_and_leftover_is_one_installed_row(
        self, bare_home: HomeEnv
    ) -> None:
        folder = own(bare_home, "alpha")
        link(bare_home, "alpha", folder)
        self.codex_skill(bare_home, "alpha")
        found = rows()
        assert list(found) == ["alpha"]
        assert found["alpha"]["tier"] == "installed"
        assert found["alpha"]["leftover_folders"] != []
        assert found["alpha"]["leftover"] is False


class TestUsageThroughTheDocument:
    def test_sessions_not_files_and_the_header_figures(
        self, bare_home: HomeEnv
    ) -> None:
        link(bare_home, "alpha", own(bare_home, "alpha"))
        proj = bare_home.home / ".claude" / "projects" / "p"
        call = {
            "type": "assistant",
            "sessionId": "sid-1",
            "timestamp": "2026-12-04T10:00:00Z",
            "message": {
                "content": [
                    {"type": "tool_use", "name": "Skill", "input": {"skill": "alpha"}}
                ]
            },
        }
        usage_fixtures.write_lines(proj / "sid-1.jsonl", [json.dumps(call)])
        for rel in ("subagents/agent-a.jsonl", "subagents/agent-b.jsonl"):
            usage_fixtures.write_lines(proj / "sid-1" / rel, [json.dumps(call)])
        doc = skillm.dashboard_document(now=NOW)
        header = doc["usage"]
        assert header["claude_transcripts"] == 3  # type: ignore[index]
        assert header["claude_sessions"] == 1  # type: ignore[index]
        assert header["skipped_unreadable"] == 0  # type: ignore[index]
        assert header["antigravity_counted"] is False  # type: ignore[index]
        assert "1 sessions" in header["text"]  # type: ignore[index]
        assert "Antigravity usage is not counted" in header["text"]  # type: ignore[index]
        assert doc["rows"][0]["uses"]["claude"] == 1  # type: ignore[index]

    def test_every_counting_rule_reaches_the_rows(self, usage_home: HomeEnv) -> None:
        for name in ("alpha", "beta", "gamma", "delta", "epsilon", "ten-00"):
            link(usage_home, name, own(usage_home, name))
        doc = skillm.dashboard_document(now=NOW)
        found = {r["name"]: r for r in doc["rows"]}  # type: ignore[index]
        # alpha: two Claude Code sessions, one Codex read of alpha/SKILL.md
        assert found["alpha"]["uses"] == {"claude": 2, "codex": 1, "total": 3}
        assert found["alpha"]["last_used"] == "2026-12-05T08:00:00+00:00"
        # gamma: a shelf call naming it, and `skillm path gamma` in Codex
        assert found["gamma"]["uses"]["claude"] == 1
        assert found["gamma"]["uses"]["codex"] == 1
        # beta: /beta command, and $beta in a Codex user message (once, two forms)
        assert found["beta"]["uses"] == {"claude": 1, "codex": 1, "total": 2}
        # delta: /delta in Claude Code; the Codex mention sat in injected AGENTS text
        assert found["delta"]["uses"] == {"claude": 1, "codex": 0, "total": 1}
        # ten-00: ten distinct reads is no catalog sweep
        assert found["ten-00"]["uses"]["codex"] == 1
        header = doc["usage"]
        assert header["claude_transcripts"] == 2  # type: ignore[index]
        assert header["codex_sessions"] == 3  # type: ignore[index]
        assert header["catalog_sweeps"] == 1  # type: ignore[index]

    def test_an_unreadable_transcript_is_counted_as_skipped(
        self, usage_home: HomeEnv
    ) -> None:
        if os.geteuid() == 0:
            pytest.skip("root reads everything")
        link(usage_home, "alpha", own(usage_home, "alpha"))
        path = usage_home.home / ".claude" / "projects" / "proj" / "session-b.jsonl"
        path.chmod(0)
        try:
            doc = skillm.dashboard_document(now=NOW)
        finally:
            path.chmod(0o644)
        assert doc["usage"]["skipped_unreadable"] == 1  # type: ignore[index]
        assert doc["rows"][0]["uses"]["claude"] == 1  # type: ignore[index]

    def test_an_empty_home_gives_no_rows_and_no_warnings(
        self, bare_home: HomeEnv
    ) -> None:
        doc = skillm.dashboard_document(now=NOW)
        assert doc["rows"] == []
        assert doc["warnings"] == []
        header = doc["usage"]
        assert header["claude_transcripts"] == header["codex_sessions"] == 0  # type: ignore[index]
        assert header["claude_sessions"] == 0  # type: ignore[index]

    def test_reading_writes_nothing(self, usage_home: HomeEnv) -> None:
        link(usage_home, "alpha", own(usage_home, "alpha"))
        shelve(usage_home, {"gamma": (own(usage_home, "gamma"), "misc")})
        before = snapshot(usage_home.home)
        # The usage cache (R45) is the one file a read may add; tests/test_usage_cache.py
        # covers it, so the read here runs without it.
        skillm.dashboard_document(now=NOW, use_cache=False)
        assert snapshot(usage_home.home) == before


def snapshot(root: Path) -> dict[str, tuple[int, int]]:
    found = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        found[str(path)] = (info.st_size, info.st_mtime_ns)
    return found


class TestDashboardCommand:
    def test_json_prints_the_rows_and_the_header(self, usage_home: HomeEnv) -> None:
        link(usage_home, "alpha", own(usage_home, "alpha"))
        result = usage_home.run("dashboard", "--json")
        assert result.returncode == 0, result.stderr
        doc = json.loads(result.stdout)
        assert set(doc) == {"generated_at", "usage", "rows", "warnings"}
        assert [r["name"] for r in doc["rows"]] == ["alpha"]
        assert doc["rows"][0]["uses"]["claude"] == 2
        assert doc["usage"]["claude_transcripts"] == 2
        assert result.stdout.count("\n") == 1  # one document on stdout

    def test_json_changes_nothing_in_the_home(self, usage_home: HomeEnv) -> None:
        link(usage_home, "alpha", own(usage_home, "alpha"))
        before = snapshot(usage_home.home)
        assert usage_home.run("dashboard", "--json", "--no-cache").returncode == 0
        assert snapshot(usage_home.home) == before
        # Without --no-cache it adds the usage cache (R45) and nothing else.
        assert usage_home.run("dashboard", "--json").returncode == 0
        after = snapshot(usage_home.home)
        cache = usage_home.skillm_dir / "usage-cache.json"
        assert set(after) - set(before) <= {str(cache), str(cache.parent)}
        assert str(cache) in after
        for folder in (cache.parent, cache.parent.parent):  # their times change
            before.pop(str(folder), None)
        assert {k: after[k] for k in before} == before

    def test_without_json_it_serves_the_page_and_dry_run_is_a_usage_error(
        self, bare_home: HomeEnv
    ) -> None:
        result = bare_home.run("dashboard", "--dry-run")
        assert result.returncode == 2
        assert result.stdout == ""
        error = json.loads(result.stderr.strip().splitlines()[-1])["error"]
        assert error["kind"] == "invalid_input"
        assert error["next"] == ["skillm", "dashboard", "--json"]

    def test_the_schema_describes_it_as_read_only_and_conforming(
        self, bare_home: HomeEnv
    ) -> None:
        result = bare_home.run("schema", "dashboard")
        detail = json.loads(result.stdout)
        assert detail["effects"] == "read_only"
        assert "conforming" not in detail
        assert detail["output"]["required"] == [
            "generated_at",
            "usage",
            "rows",
            "warnings",
        ]

    def test_dry_run_is_accepted_as_read_only(self, bare_home: HomeEnv) -> None:
        result = bare_home.run("dashboard", "--json", "--dry-run")
        assert result.returncode == 0
        assert json.loads(result.stdout)["rows"] == []
