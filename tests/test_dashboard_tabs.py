"""Slice 12b: the Skills and Health tabs (R43 to R45, R24a, R24d to R24f, R32a, R26a).

Same harness as tests/test_dashboard.py: the server runs in a thread of the test
process and the tests talk to it with `urllib`; the page's JavaScript is never run, so
every rule a click depends on lives server-side and is tested here. Scans use the stubs
of tests/test_scan_gate.py. No test opens a browser, reaches the network or touches
the real home.
"""

import json
import os
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import skillm
from conftest import HomeEnv
from test_dashboard import (
    Client,
    action_log,
    cli,
    is_installed,
    log_of,
    nowhere,
    running,
)
from test_scan_gate import (
    Gate,
    add_lib_skill,
    commit_lib,
    lock_entry,
    record_of,
    vetted_of,
)

CHANGED_UPSTREAM = "\nChanged upstream after the install.\n"


@pytest.fixture
def served(spec_home: HomeEnv) -> Iterator[Client]:
    with running() as client:
        yield client


@pytest.fixture
def gate(spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch) -> Gate:
    return Gate(spec_home, monkeypatch)


# --- Helpers ---


def skills_of(served: Client) -> list[dict[str, Any]]:
    return served.get("/api/skills")["skills"]


def row_of(served: Client, name: str, source: str | None = None) -> dict[str, Any]:
    """The row of the Skills tab for `name`, from `source` when it is shared."""
    found = [
        r
        for r in skills_of(served)
        if r["name"] == name and (source is None or r["source"] == source)
    ]
    assert len(found) == 1, found
    return found[0]


def skill_body(row: dict[str, Any], tier: str, **extra: Any) -> dict[str, Any]:
    """A tier click on a Skills row, as the page posts it."""
    body = {
        "name": row["name"],
        "shown_tier": row["tier"],
        "shown_folder": row["folder"],
        "source": row["source"],
        "tier": tier,
    }
    body.update(extra)
    return body


def click(served: Client, name: str, tier: str, source: str | None = None, **x: Any):
    row = row_of(served, name, source)
    status, result = served.post("/api/change", skill_body(row, tier, **x))
    assert status in (200, 409), result
    return result


def reinstall(served: Client, name: str, clone: str = "lib", **extra: Any) -> Any:
    status, result = served.post(
        "/api/reinstall", {"name": name, "source": clone, **extra}
    )
    assert status in (200, 409), result
    return result


def tamper(env: HomeEnv, name: str, clone: str = "lib") -> None:
    """Change a vetted copy by hand, as the hash check (R32a) is there to catch."""
    folder = vetted_of(env, name, clone)
    folder.chmod(0o755)
    skill_md = folder / "SKILL.md"
    skill_md.chmod(0o644)
    skill_md.write_text(skill_md.read_text() + "\nTampered with.\n", encoding="utf-8")


def vetted_state(env: HomeEnv, name: str, clone: str = "lib") -> str:
    entry = lock_entry(name, clone)
    assert entry is not None and entry.vetted is not None
    return skillm.check_vetted_copy(vetted_of(env, name, clone), entry.vetted.sha256)


def vetted_row(env: HomeEnv, name: str, *extra: str) -> Path:
    folder = add_lib_skill(env, name)
    cli(env, "install", name, "--yes", *extra)
    return folder


def forget_scans(name: str) -> None:
    """Drop the stored scan results of a skill, so the next gate run scans again."""
    with skillm.locked_lock() as lock:
        entry = lock.skills[f"lib/{name}"]
        entry.model_scan = None
        entry.rule_scan = None


def health(served: Client) -> dict[str, Any]:
    return served.get("/api/health")


def checks(doc: dict[str, Any], code: str) -> list[dict[str, Any]]:
    return [c for c in doc["checks"] if c["code"] == code]


def control_of(doc: dict[str, Any], code: str) -> dict[str, str]:
    index = next(i for i, c in enumerate(doc["checks"]) if c["code"] == code)
    control = doc["controls"][index]
    assert control is not None
    return control


def break_link(env: HomeEnv, name: str = "ghost") -> Path:
    link = env.home / ".claude" / "skills" / name
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(env.home / "nowhere" / name)
    return link


# --- R43, R43a, R45: the Skills tab's data ---


class TestSkillsData:
    def test_the_rows_are_the_rows_of_list_json_and_read_fresh_each_load(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        listed = json.loads(spec_home.run("list", "--json").stdout)["skills"]
        page = skills_of(served)
        assert [(r["name"], r["source"], r["tier"]) for r in page] == [
            (r["name"], r["source"], r["tier"]) for r in listed
        ]
        assert set(page[0]) == set(listed[0])
        assert row_of(served, "alpha")["tier"] == "library"
        cli(spec_home, "install", "alpha")  # a change from outside shows on reload
        assert row_of(served, "alpha")["tier"] == "installed"

    def test_a_row_has_the_fields_of_r43_for_a_library_skill(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        vetted_row(spec_home, "zeta")
        row = row_of(served, "zeta")
        entry = lock_entry("zeta")
        assert entry is not None and entry.vetted is not None
        assert (row["origin"], row["source"], row["clone"]) == (
            "third-party",
            "lib",
            "lib",
        )
        assert row["tier"] == "installed" and row["install_folders"]
        assert row["idle_tokens"] > 0 and row["active_tokens"] > 0
        assert row["description"] == "Library skill zeta"
        assert row["vetted"]["state"] == "ok"
        assert row["vetted"]["commit"] == entry.vetted.commit
        assert row["scan"]["verdict"] == "pass" and row["scan"]["time"]
        assert row["scan"]["confirmed_at"] is None
        assert row["rule_scan"]["passed"] is True
        assert row_of(served, "alpha")["vetted"] is None

    def test_the_filters_offer_every_origin_tier_and_scan_result_with_counts(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        vetted_row(spec_home, "zeta")
        cli(spec_home, "install", "alpha")
        filters = served.get("/api/skills")["filters"]
        assert filters["origins"] == {"own": 3, "third-party": 4, "project": 0}
        assert filters["tiers"] == {"installed": 2, "shelved": 0, "library": 5}
        assert filters["scans"] == {
            "pass": 1,
            "warn": 0,
            "block": 0,
            "incomplete": 0,
            "none": 6,
        }

    def test_a_shadowed_skill_is_listed_and_marked(self, served: Client) -> None:
        beta = [r for r in skills_of(served) if r["name"] == "beta"]
        assert sorted((r["source"], r["shadowed"]) for r in beta) == [
            ("lib", True),
            ("own", False),
        ]

    def test_the_rows_carry_what_the_page_needs_to_filter_and_sort_by_any_column(
        self, served: Client
    ) -> None:
        for row in skills_of(served):
            for key in (
                "name",
                "origin",
                "source",
                "tier",
                "idle_tokens",
                "active_tokens",
                "vetted",
                "scan",
            ):
                assert key in row, key

    def test_a_hostile_description_comes_back_as_json_text(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        evil = "<script>alert(1)</script> <img src=x onerror=1>"
        folder = spec_home.sources / "own" / "alpha"
        (folder / "SKILL.md").write_text(
            f"---\nname: alpha\ndescription: {evil}\n---\n\nBody.\n", encoding="utf-8"
        )
        status, headers, body = served.call("GET", "/api/skills")
        assert status == 200
        assert headers["Content-Type"].startswith("application/json")
        assert headers["Content-Security-Policy"] == skillm.DASHBOARD_JSON_CSP
        assert json.loads(body)["skills"][0]["description"] == evil

    def test_a_long_description_and_long_findings_are_cut(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        vetted_row(spec_home, "zeta")
        with skillm.locked_lock() as lock:
            record = lock.skills["lib/zeta"].model_scan
            assert record is not None
            record.arms["stub"]["findings"] = ["f" * 5000] * 60
        folder = spec_home.sources / "own" / "alpha"
        long = "d" * (skillm.DASHBOARD_DESCRIPTION_MAX * 2)
        (folder / "SKILL.md").write_text(
            f"---\nname: alpha\ndescription: {long}\n---\n", encoding="utf-8"
        )
        alpha = row_of(served, "alpha")
        assert len(alpha["description"]) < len(long)
        assert alpha["description"].endswith("[cut]")
        findings = row_of(served, "zeta")["scan"]["findings"]
        assert len(findings) == skillm._FINDINGS_SHOWN + 1
        assert findings[-1] == f"... and {60 - skillm._FINDINGS_SHOWN} more"
        assert all(len(f) < 5000 for f in findings)


# --- R43, R24a, R24e, R24f: the tier control of a Skills row ---


class TestSkillsTierControl:
    def test_a_click_installs_the_skill_the_row_shows_and_undo_goes_back(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        result = click(served, "alpha", "installed")
        assert result["status"] == "done", result
        assert is_installed(spec_home, "alpha")
        assert result["row"]["tier"] == "installed" and result["row"]["name"] == "alpha"
        assert len(log_of(spec_home, "alpha", "install")) == 2
        assert result["undo"]["source"] == "own"
        status, undone = served.post("/api/change", result["undo"])
        assert status == 200 and undone["status"] == "done", undone
        assert nowhere(spec_home, "alpha")
        assert row_of(served, "alpha")["tier"] == "library"

    def test_a_click_on_the_current_tier_changes_nothing(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        result = click(served, "alpha", "library")
        assert result["status"] == "unchanged"
        assert not skillm.get_paths().action_log.exists()

    def test_a_row_that_no_longer_matches_the_disk_is_refused(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        row = row_of(served, "alpha")
        cli(spec_home, "install", "alpha")  # the tier moved since the page was read
        _, result = served.post("/api/change", skill_body(row, "library"))
        assert result["status"] == "refused" and "reload the page" in result["message"]
        assert is_installed(spec_home, "alpha")
        gone = skill_body(row, "installed", shown_folder=str(spec_home.home / "no"))
        _, result = served.post("/api/change", gone)
        assert result["status"] == "refused" and "no longer found" in result["message"]
        other = skill_body(row, "installed", source="lib")
        _, result = served.post("/api/change", other)
        assert result["status"] == "refused" and "another source" in result["message"]

    def test_a_shelve_click_needs_a_topic_and_undo_goes_back_to_the_shelf(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        row = row_of(served, "gamma")
        assert served.post("/api/change", skill_body(row, "shelved"))[0] == 400
        shelved = click(served, "gamma", "shelved", topic="web", hint="first")
        assert shelved["status"] == "done" and shelved["row"]["shelf"] == "web"
        assert row_of(served, "gamma")["tier"] == "shelved"
        moved = click(served, "gamma", "shelved", topic="writing")
        assert moved["status"] == "done" and moved["undo"]["topic"] == "web"
        assert moved["undo"]["hint"] == "first"
        again = click(served, "gamma", "shelved", topic="writing")
        assert again["status"] == "unchanged"

    def test_the_request_fields_of_a_skills_click_are_checked(
        self, served: Client
    ) -> None:
        row = row_of(served, "alpha")
        for bad in ("", 7, ["own"], "x" * 5000):
            body = skill_body(row, "installed", source=bad)
            assert served.post("/api/change", body)[0] == 400, bad

    def test_a_library_skill_is_scanned_by_the_click_and_a_flag_waits_for_its_id(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        add_lib_skill(spec_home, "sigma")
        gate.judge("sigma", verdict="warn", findings=["looks odd"])
        up = click(served, "sigma", "installed")
        assert up["status"] == "flagged", up
        assert up["scan"]["verdict"] == "warn" and nowhere(spec_home, "sigma")
        assert record_of("sigma").confirmed_at is None
        row = row_of(served, "sigma")
        wrong = skill_body(row, "installed", result_id="0" * 12)
        _, other = served.post("/api/confirm", wrong)
        assert other["status"] == "flagged" and nowhere(spec_home, "sigma")
        assert record_of("sigma").confirmed_at is None
        right = skill_body(row, "installed", result_id=up["scan"]["result_id"])
        status, done = served.post("/api/confirm", right)
        assert status == 200 and done["status"] == "done", done
        assert is_installed(spec_home, "sigma")
        assert record_of("sigma").confirmed_at is not None
        assert done["row"]["tier"] == "installed"
        assert done["undo"] is None and "confirmation" in done["no_undo"]
        assert len(gate.scans("sigma")) == 1  # confirming made no new scan

    def test_a_block_comes_back_with_its_findings(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        add_lib_skill(spec_home, "omega")
        gate.judge("omega", verdict="block")
        up = click(served, "omega", "installed")
        assert up["status"] == "blocked" and "stub finding" in up["scan"]["findings"][0]
        assert nowhere(spec_home, "omega")
        row = row_of(served, "omega")
        again = skill_body(row, "installed", result_id=up["scan"]["result_id"])
        assert served.post("/api/confirm", again)[1]["status"] == "blocked"
        assert nowhere(spec_home, "omega")


# --- R43c, D91: a shadowed skill asks first ---


class TestShadowedAsksFirst:
    def link_target(self, env: HomeEnv, name: str) -> Path:
        return (env.home / ".claude" / "skills" / name).resolve()

    def test_installing_a_shadowed_skill_asks_first_naming_the_link_it_would_replace(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        gate.judge("beta", verdict="pass")
        cli(
            spec_home, "install", "beta", "--from", "own"
        )  # the own one: it wins the name (R3)
        own = self.link_target(spec_home, "beta")
        asked = click(served, "beta", "installed", source="lib")
        assert asked["status"] == "confirm_replace", asked
        assert (
            "'beta' from lib" in asked["message"] and "is shadowed" in asked["message"]
        )
        assert "replaces the link to 'beta' from own" in asked["message"]
        assert str(own).replace(str(spec_home.home), "~") in asked["message"]
        assert self.link_target(spec_home, "beta") == own  # nothing changed
        assert not gate.scans("beta")  # and no paid scan ran before the yes

    def test_after_the_owner_says_yes_the_shadowed_skill_takes_the_link(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        gate.judge("beta", verdict="pass")
        cli(spec_home, "install", "beta", "--from", "own")
        done = click(served, "beta", "installed", source="lib", replace_ok=True)
        assert done["status"] == "done", done
        assert self.link_target(spec_home, "beta") == vetted_of(spec_home, "beta")
        assert done["row"]["tier"] == "installed" and done["row"]["shadowed"] is True
        assert row_of(served, "beta", "own")["tier"] == "library"
        assert done["undo"]["replace_ok"] is True and done["undo"]["source"] == "lib"
        undone = served.post("/api/change", done["undo"])[1]
        assert undone["status"] == "done" and nowhere(spec_home, "beta")

    def test_with_nothing_linked_it_still_asks_and_says_so(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        asked = click(served, "beta", "installed", source="lib")
        assert asked["status"] == "confirm_replace"
        assert "Nothing is linked under 'beta'" in asked["message"]
        assert nowhere(spec_home, "beta")

    def test_shelving_a_shadowed_skill_asks_too_and_a_library_click_does_not(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        asked = click(served, "beta", "shelved", source="lib", topic="web")
        assert asked["status"] == "confirm_replace"
        assert "beta" not in skillm.load_shelf_state().entries  # type: ignore[union-attr]
        gate.judge("beta", verdict="pass")
        done = click(served, "beta", "shelved", "lib", topic="web", replace_ok=True)
        assert done["status"] == "done", done
        again = click(served, "beta", "library", source="lib")
        assert again["status"] == "done" and again["row"]["tier"] == "library"

    def test_a_skill_the_rule_picks_never_asks(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        done = click(served, "beta", "installed", source="own")
        assert done["status"] == "done", done
        assert is_installed(spec_home, "beta")

    def test_the_review_tab_still_refuses_a_shadowed_click(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        cli(spec_home, "install", "beta", "--from", "lib", "--yes", "--force")
        served.change("beta", "library")
        up = served.change("beta", "installed")
        assert up["status"] == "refused" and "now resolves to" in up["message"]


# --- R44a, R24f, R26a: reinstall ---


class TestReinstall:
    def test_a_changed_vetted_copy_is_replaced_from_the_recorded_commit(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        folder = vetted_row(spec_home, "zeta")
        entry = lock_entry("zeta")
        assert entry is not None and entry.vetted is not None
        good = (folder / "SKILL.md").read_text()
        tamper(spec_home, "zeta")
        assert vetted_state(spec_home, "zeta") == "changed"
        assert row_of(served, "zeta")["vetted"]["state"] == "changed"
        result = reinstall(served, "zeta")
        assert result["status"] == "done", result
        assert (vetted_of(spec_home, "zeta") / "SKILL.md").read_text() == good
        assert vetted_state(spec_home, "zeta") == "ok"
        assert result["row"]["vetted"]["state"] == "ok"
        assert entry.vetted.commit and entry.vetted.commit[:12] in result["message"]
        assert len(gate.scans("zeta")) == 1  # the stored result covers these files
        assert is_installed(spec_home, "zeta")
        links = [p.resolve() for p in (spec_home.home / ".claude" / "skills").iterdir()]
        assert vetted_of(spec_home, "zeta").resolve() in links
        assert not os.access(vetted_of(spec_home, "zeta") / "SKILL.md", os.W_OK)

    def test_it_is_logged_and_has_no_undo(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        vetted_row(spec_home, "zeta")
        tamper(spec_home, "zeta")
        result = reinstall(served, "zeta")
        lines = log_of(spec_home, "zeta", "reinstall")
        assert len(lines) == 1
        assert lines[0]["target"] == str(vetted_of(spec_home, "zeta"))
        assert (
            len(log_of(spec_home, "zeta", "vetted_publish")) == 2
        )  # install, reinstall
        assert result["undo"] is None and "not undone" in result["no_undo"]

    def test_the_lock_files_commit_decides_not_the_clones_checkout(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        folder = vetted_row(spec_home, "zeta")
        first = (folder / "SKILL.md").read_text()
        (folder / "SKILL.md").write_text(first + CHANGED_UPSTREAM)
        commit_lib(spec_home, "zeta changed upstream")
        tamper(spec_home, "zeta")
        result = reinstall(served, "zeta")
        assert result["status"] == "done", result
        text = (vetted_of(spec_home, "zeta") / "SKILL.md").read_text()
        assert text == first and "Changed upstream" not in text
        assert len(gate.scans("zeta")) == 1

    def test_a_commit_the_clone_does_not_have_fails_and_changes_nothing(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        vetted_row(spec_home, "zeta")
        with skillm.locked_lock() as lock:
            vetted = lock.skills["lib/zeta"].vetted
            assert vetted is not None
            vetted.commit = "1" * 40
        tamper(spec_home, "zeta")
        result = reinstall(served, "zeta")
        assert result["status"] == "failed", result
        assert vetted_state(spec_home, "zeta") == "changed"
        assert not log_of(spec_home, "zeta", "reinstall")
        assert len(gate.scans("zeta")) == 1

    def test_a_missing_vetted_copy_is_made_again_and_the_links_work(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        vetted_row(spec_home, "zeta")
        skillm.drop_vetted_copy("lib", "zeta")
        assert not (spec_home.home / ".claude" / "skills" / "zeta").exists()  # broken
        assert row_of(served, "zeta")["vetted"]["state"] == "missing"
        result = reinstall(served, "zeta")
        assert result["status"] == "done", result
        assert (spec_home.home / ".claude" / "skills" / "zeta" / "SKILL.md").is_file()
        assert vetted_state(spec_home, "zeta") == "ok"

    def test_the_shelf_points_at_the_new_copy_too(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        add_lib_skill(spec_home, "zeta")
        cli(spec_home, "shelve", "zeta", "--shelf", "web", "--yes")
        tamper(spec_home, "zeta")
        assert reinstall(served, "zeta")["status"] == "done"
        entry = skillm.load_shelf_state().entries["zeta"]  # type: ignore[union-attr]
        assert Path(entry.folder).resolve() == vetted_of(spec_home, "zeta").resolve()
        assert vetted_state(spec_home, "zeta") == "ok"

    def test_a_flagged_result_waits_and_the_confirm_goes_by_its_id(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        vetted_row(spec_home, "zeta")
        forget_scans("zeta")
        gate.judge("zeta", verdict="warn", findings=["looks odd"])
        tamper(spec_home, "zeta")
        waits = reinstall(served, "zeta")
        assert waits["status"] == "flagged", waits
        assert waits["scan"]["verdict"] == "warn"
        assert vetted_state(spec_home, "zeta") == "changed"  # nothing was published
        assert record_of("zeta").confirmed_at is None
        wrong = reinstall(served, "zeta", result_id="0" * 12)
        assert (
            wrong["status"] == "flagged"
            and vetted_state(spec_home, "zeta") == "changed"
        )
        assert record_of("zeta").confirmed_at is None
        shown = served.get(f"/api/skill-text?result={waits['scan']['text_id']}")
        assert "Library skill zeta" in shown["text"]
        done = reinstall(served, "zeta", result_id=waits["scan"]["result_id"])
        assert done["status"] == "done", done
        assert vetted_state(spec_home, "zeta") == "ok"
        assert record_of("zeta").confirmed_at is not None
        assert len(gate.scans("zeta")) == 2  # confirming made no third scan
        assert len(log_of(spec_home, "zeta", "reinstall")) == 1

    def test_a_block_changes_nothing_and_no_confirm_helps(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        vetted_row(spec_home, "zeta")
        forget_scans("zeta")
        gate.judge("zeta", verdict="block")
        tamper(spec_home, "zeta")
        blocked = reinstall(served, "zeta")
        assert blocked["status"] == "blocked", blocked
        assert "stub finding" in blocked["scan"]["findings"][0]
        again = reinstall(served, "zeta", result_id=blocked["scan"]["result_id"])
        assert again["status"] == "blocked"
        assert vetted_state(spec_home, "zeta") == "changed"
        assert not log_of(spec_home, "zeta", "reinstall")

    def test_a_rule_scanner_refusal_changes_nothing(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        vetted_row(spec_home, "zeta")
        forget_scans("zeta")
        gate.set(uvx_refuse=["zeta"])
        tamper(spec_home, "zeta")
        result = reinstall(served, "zeta")
        assert result["status"] == "blocked" and result["scan"]["scanner"] == "rule"
        assert vetted_state(spec_home, "zeta") == "changed"

    def test_what_does_not_need_a_reinstall_is_refused(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        vetted_row(spec_home, "zeta")
        ok = reinstall(served, "zeta")
        assert (
            ok["status"] == "refused" and "matches its recorded hash" in ok["message"]
        )
        add_lib_skill(spec_home, "eta")
        none = reinstall(served, "eta")
        assert none["status"] == "refused" and "no vetted copy" in none["message"]
        own = reinstall(served, "alpha", "own")
        assert own["status"] == "refused" and "not in the library" in own["message"]
        assert reinstall(served, "nothing")["status"] == "refused"
        assert not log_of(spec_home, "zeta", "reinstall")

    def test_the_request_is_validated(self, served: Client) -> None:
        for body in (
            {},
            {"name": "../x", "source": "lib"},
            {"name": "zeta"},
            {"name": "zeta", "source": ""},
            {"name": "zeta", "source": "a/b"},
            {"name": "zeta", "source": "lib", "result_id": "xyz"},
            {"name": "zeta", "source": "lib", "result_id": 5},
        ):
            assert served.post("/api/reinstall", body)[0] == 400, body

    def test_the_function_runs_without_argparse_and_only_with_the_clicks_yes(
        self, spec_home: HomeEnv, gate: Gate
    ) -> None:
        vetted_row(spec_home, "zeta")
        tamper(spec_home, "zeta")
        request = skillm.ReinstallRequest("zeta", "lib")
        skillm.set_run_context(skillm.RunContext())
        refused = skillm.reinstall_vetted_copy(request)
        assert refused.status == skillm.ST_FAILED and "yes" in refused.message
        assert vetted_state(spec_home, "zeta") == "changed"
        with skillm._click_is_yes():
            done = skillm.reinstall_vetted_copy(request)
        assert done.status == skillm.ST_DONE
        assert vetted_state(spec_home, "zeta") == "ok"

    def test_a_new_scan_goes_to_the_endpoint_the_page_was_started_with(
        self, spec_home: HomeEnv, gate: Gate
    ) -> None:
        vetted_row(spec_home, "zeta")
        forget_scans("zeta")
        tamper(spec_home, "zeta")
        with running(skillm.DashboardApp(eu=True)) as page:
            assert reinstall(page, "zeta")["status"] == "done"
        args = gate.scans("zeta")[-1]["args"]
        assert args[args.index("--base-url") + 1] == skillm.EU_BASE_URL

    def test_both_tabs_offer_it_only_for_a_changed_copy(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        vetted_row(spec_home, "zeta")
        assert not checks(health(served), "vetted_changed")
        assert all(c is None for c in health(served)["controls"])
        tamper(spec_home, "zeta")
        doc = health(served)
        assert control_of(doc, "vetted_changed") == {
            "kind": "reinstall",
            "name": "zeta",
            "source": "lib",
        }
        assert row_of(served, "zeta")["vetted"]["state"] == "changed"


# --- R44, R45: the Health tab ---


class TestHealthTab:
    def test_checks_and_counts_are_the_json_of_doctor(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        vetted_row(spec_home, "zeta")
        tamper(spec_home, "zeta")
        break_link(spec_home)
        doctor = json.loads(spec_home.run("doctor", "--json").stdout)
        page = health(served)
        assert page["checks"] == doctor["checks"]
        assert (page["problems"], page["notes"]) == (
            doctor["problems"],
            doctor["notes"],
        )
        assert page["problems"] >= 2 and page["notes"] >= 1  # shared name beta

    def test_the_items_are_grouped_as_the_doctor_groups_them(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        vetted_row(spec_home, "zeta")
        tamper(spec_home, "zeta")
        break_link(spec_home)
        doc = health(served)
        groups = {g["group"]: g for g in doc["groups"]}
        assert {"links", "vetted", "duplicates"} <= set(groups)
        order = [g["group"] for g in doc["groups"]]
        assert order == sorted(order, key=skillm.DOCTOR_GROUPS.index)
        for name, group in groups.items():
            items = [c for c in doc["checks"] if c["group"] == name]
            assert group["problems"] == sum(c["severity"] == "problem" for c in items)
            assert group["notes"] == sum(c["severity"] == "note" for c in items)
        assert sum(g["problems"] for g in doc["groups"]) == doc["problems"]
        assert sum(g["notes"] for g in doc["groups"]) == doc["notes"]

    def test_only_a_changed_copy_and_a_broken_link_have_a_control(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        vetted_row(spec_home, "zeta")
        tamper(spec_home, "zeta")
        link = break_link(spec_home)
        doc = health(served)
        assert len(doc["controls"]) == len(doc["checks"])
        kinds = {
            c["code"]: ctl["kind"]
            for c, ctl in zip(doc["checks"], doc["controls"], strict=True)
            if ctl
        }
        assert kinds == {"vetted_changed": "reinstall", "broken_link": "uninstall"}
        assert control_of(doc, "broken_link") == {
            "kind": "uninstall",
            "name": "ghost",
            "folder": str(link),
        }

    def test_a_broken_link_is_removed_and_the_problem_count_follows(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        link = break_link(spec_home)
        before = health(served)
        assert len(checks(before, "broken_link")) == 1
        control = control_of(before, "broken_link")
        status, result = served.post("/api/uninstall", control_body(control))
        assert status == 200 and result["status"] == "done", result
        assert not os.path.lexists(link)
        after = health(served)
        assert after["problems"] == before["problems"] - 1
        assert not checks(after, "broken_link")
        lines = log_of(spec_home, "ghost", "uninstall")
        assert len(lines) == 1 and lines[0]["folder"] == str(link.parent)
        assert result["undo"] is None and "nothing is brought back" in result["no_undo"]

    def test_a_reinstall_from_the_tab_brings_the_problem_count_down(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        vetted_row(spec_home, "zeta")
        tamper(spec_home, "zeta")
        before = health(served)
        control = control_of(before, "vetted_changed")
        result = reinstall(served, control["name"], control["source"])
        assert result["status"] == "done", result
        after = health(served)
        assert after["problems"] == before["problems"] - 1
        assert not checks(after, "vetted_changed")

    def test_the_fix_of_a_changed_shelved_copy_keeps_it_on_its_shelf(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        add_lib_skill(spec_home, "zeta")
        cli(spec_home, "shelve", "zeta", "--shelf", "web", "--yes")
        tamper(spec_home, "zeta")
        fix = checks(health(served), "vetted_changed")[0]["fix"]
        assert fix == ["skillm", "shelve", "zeta", "--shelf", "web", "--from=lib"]
        cli(spec_home, *fix[1:], "--yes")
        assert vetted_state(spec_home, "zeta") == "ok"
        assert skillm.load_shelf_state().entries["zeta"].topic == "web"  # type: ignore[union-attr]
        assert nowhere(spec_home, "zeta")

    def test_a_broken_link_on_the_shelf_takes_the_skill_off_its_shelf(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        add_lib_skill(spec_home, "zeta")
        cli(spec_home, "shelve", "zeta", "--shelf", "web", "--yes")
        skillm.drop_vetted_copy("lib", "zeta")
        doc = health(served)
        shelf_links = [c for c in checks(doc, "broken_link") if "shelf" in c["message"]]
        assert len(shelf_links) == 1
        index = doc["checks"].index(shelf_links[0])
        status, result = served.post(
            "/api/uninstall", control_body(doc["controls"][index])
        )
        assert status == 200 and result["status"] == "done", result
        assert "zeta" not in skillm.load_shelf_state().entries  # type: ignore[union-attr]
        assert not [c for c in checks(health(served), "broken_link")]

    def test_only_a_broken_link_in_an_install_folder_can_be_removed(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        cli(spec_home, "install", "alpha")
        good = spec_home.home / ".claude" / "skills" / "alpha"
        outside = spec_home.home / "elsewhere" / "ghost"
        outside.parent.mkdir()
        outside.symlink_to(spec_home.home / "nowhere")
        broken = break_link(spec_home)
        for name, folder in (
            ("alpha", str(good)),  # a link that works
            ("ghost", str(outside)),  # a broken link outside every install folder
            ("other", str(broken)),  # a name that is not the link's
            ("ghost", str(spec_home.home / ".claude" / "skills" / "missing")),
            ("..", str(spec_home.home)),
        ):
            _, result = served.post("/api/uninstall", {"name": name, "folder": folder})
            assert result["status"] == "refused", (name, result)
        assert (
            os.path.lexists(good)
            and os.path.lexists(outside)
            and os.path.lexists(broken)
        )
        assert served.post("/api/uninstall", {"name": "ghost"})[0] == 400
        assert not action_log(spec_home) or not log_of(spec_home, "ghost", "uninstall")

    def test_the_tab_reads_the_disk_on_every_load(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        assert not checks(health(served), "broken_link")
        break_link(spec_home)
        assert len(checks(health(served), "broken_link")) == 1

    def test_the_health_data_carries_text_only_and_the_scan_endpoint(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        link = break_link(spec_home, "ghost")
        status, headers, body = served.call("GET", "/api/health")
        assert status == 200
        assert headers["Content-Type"].startswith("application/json")
        assert headers["Content-Security-Policy"] == skillm.DASHBOARD_JSON_CSP
        data = json.loads(body)
        assert data["scan_endpoint"] == skillm.GLOBAL_BASE_URL
        assert str(link) in {c["folder"] for c in data["checks"]}
        assert body.isascii()


def control_body(control: dict[str, str]) -> dict[str, str]:
    """What the page posts for a Health control."""
    if control["kind"] == "reinstall":
        return {"name": control["name"], "source": control["source"]}
    return {"name": control["name"], "folder": control["folder"]}


# --- R23: the token, the Host and the one-change lock reach the new routes ---

NEW_GETS = ("/api/skills", "/api/health")
NEW_POSTS = ("/api/reinstall", "/api/uninstall")


class TestNewRoutes:
    def test_without_the_token_every_new_route_is_403(self, served: Client) -> None:
        for path in NEW_GETS:
            assert served.call("GET", path, token=None)[0] == 403, path
            assert served.call("GET", path, token="x" * 43)[0] == 403, path
        for path in NEW_POSTS:
            body = {"name": "zeta", "source": "lib", "folder": "/x"}
            assert served.call("POST", path, body, token=None)[0] == 403, path
            assert served.call("POST", path, body, token="x" * 43)[0] == 403, path

    def test_a_wrong_host_or_origin_is_403(self, served: Client) -> None:
        port = served.server.server_address[1]
        for path in NEW_GETS:
            for host in ("evil.example", f"localhost:{port}", f"127.0.0.1:{port + 1}"):
                assert served.call("GET", path, host=host)[0] == 403, (path, host)
        for path in NEW_POSTS:
            headers = {"Origin": "http://evil.example"}
            status, _, _ = served.call("POST", path, {"name": "x"}, headers=headers)
            assert status == 403, path

    def test_the_token_in_the_address_reads_but_never_changes(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        for path in NEW_GETS:
            status, _, _ = served.call(
                "GET", f"{path}?token={served.token}", token=None
            )
            assert status == 200, path
        link = break_link(spec_home)
        for path in NEW_POSTS:
            status, _, _ = served.call(
                "POST",
                f"{path}?token={served.token}",
                {"name": "ghost", "folder": str(link), "source": "lib"},
                token=None,
            )
            assert status == 403, path
        assert os.path.lexists(link)

    def test_methods_and_bodies_follow_the_rules_of_the_other_routes(
        self, served: Client
    ) -> None:
        post = served.call
        assert post("POST", "/api/skills", {})[0] == 405
        assert post("GET", "/api/reinstall")[0] == 405
        assert post("GET", "/api/uninstall")[0] == 405
        assert post("DELETE", "/api/health")[0] == 405
        for path in NEW_POSTS:
            headers = {"Content-Type": "text/plain"}
            assert post("POST", path, raw=b"{}", headers=headers)[0] == 415
            assert post("POST", path, raw=b"not json")[0] == 400
            assert post("POST", path, raw=b"[1]")[0] == 400
            big = json.dumps({"name": "x" * skillm.DASHBOARD_BODY_MAX})
            assert post("POST", path, raw=big.encode())[0] == 413

    def test_a_second_change_while_one_runs_is_refused_on_both_controls(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        link = break_link(spec_home)
        app = served.server.app
        assert app.change_lock.acquire(blocking=False)
        try:
            body = {"name": "ghost", "folder": str(link)}
            status, result = served.post("/api/uninstall", body)
            assert status == 409 and result["status"] == "busy"
            status, result = served.post(
                "/api/reinstall", {"name": "zeta", "source": "lib"}
            )
            assert status == 409 and result["status"] == "busy"
            assert served.get("/api/health")["problems"] >= 1  # reads are not blocked
        finally:
            app.change_lock.release()
        assert os.path.lexists(link)

    def test_after_done_a_new_change_is_refused(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        link = break_link(spec_home)
        served.server.app.begin_stop()
        status, result = served.post(
            "/api/uninstall", {"name": "ghost", "folder": str(link)}
        )
        assert status == 409 and result["status"] == "busy"
        assert os.path.lexists(link)


class TestPage:
    def page(self, served: Client) -> str:
        return served.call("GET", "/")[2].decode()

    def test_the_page_has_three_tabs_and_every_new_control(
        self, served: Client
    ) -> None:
        page = self.page(served)
        for needle in (
            'data-tab="review"',
            'data-tab="skills"',
            'data-tab="health"',
            "/api/skills",
            "/api/health",
            "/api/reinstall",
            "/api/uninstall",
            "'reinstall'",
            "Replace the link",
            "confirm_replace",
            "Confirm and go on",
            "scan result",
            "origin",
            "findings and notes",
        ):
            assert needle in page, needle

    def test_the_page_script_still_puts_values_in_as_text(self, served: Client) -> None:
        page = self.page(served)
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            assert sink not in page, sink

    def test_a_concurrent_read_while_a_reinstall_runs_does_not_block(
        self, spec_home: HomeEnv, gate: Gate, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vetted_row(spec_home, "zeta")
        tamper(spec_home, "zeta")
        started, release = threading.Event(), threading.Event()
        real = skillm.scan_gate

        def slow(*args: Any, **kwargs: Any) -> Any:
            started.set()
            assert release.wait(30)
            return real(*args, **kwargs)

        monkeypatch.setattr(skillm, "scan_gate", slow)
        with running() as page:
            out: list[Any] = []
            runner = threading.Thread(
                target=lambda: out.append(reinstall(page, "zeta"))
            )
            runner.start()
            assert started.wait(30)
            assert page.get("/api/skills")["skills"]  # reads are not blocked
            assert reinstall(page, "zeta")["status"] == "busy"
            release.set()
            runner.join(timeout=30)
        assert out[0]["status"] == "done"
