"""R32, R32b, R32c, R32e, R10h, R9a: the lock file, skilljudge hash, reuse predicates."""

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import skillm

ARMS = {
    "main": {"findings": ["f1"], "notes": ["n1"], "incomplete_reason": None},
    "second": {"findings": [], "notes": [], "incomplete_reason": "oversize"},
}


def model_args(**over: Any) -> dict[str, Any]:
    args: dict[str, Any] = dict(
        skill_sha256="sha-1",
        verdict="warn",
        prompt_hash="ph-1",
        skilljudge_version="0.3.0",
        arms=ARMS,
        commit="c0ffee",
    )
    args.update(over)
    return args


def full_entry() -> skillm.LockEntry:
    entry = skillm.LockEntry(repo_url="https://example.invalid/r.git")
    entry.rule_scan = skillm.RuleScanRecord(
        "sha-1",
        False,
        "1.2.3",
        "refused: reason",
        "2026-12-05T10:00:00+00:00",
        "c0ffee",
    )
    skillm.record_model_scan(entry, **model_args())
    skillm.confirm_model_scan(entry, "2026-12-05T11:00:00+00:00")
    entry.vetted = skillm.VettedRecord(
        "/h/vetted/lib/a", "vh", "2026-12-05T12:00:00+00:00", "c0ffee", "sha-0"
    )
    return entry


class TestLockFile:
    def test_missing_file_is_an_empty_lock(self, bare_home):
        assert skillm.load_lock().skills == {}
        assert not skillm.get_paths().lock_file.exists()

    def test_round_trip_keeps_every_field(self, bare_home):
        lock = skillm.Lock({"lib/a": full_entry(), "lib/b": skillm.LockEntry()})
        skillm.save_lock(lock)
        loaded = skillm.load_lock()
        assert loaded == lock
        record = loaded.skills["lib/a"].model_scan
        assert record is not None
        assert record.findings == ["f1"]
        assert record.notes == ["n1"]
        assert record.incomplete_reasons == ["oversize"]
        assert record.confirmed_at == "2026-12-05T11:00:00+00:00"

    def test_file_is_private_json_with_a_version(self, bare_home):
        skillm.save_lock(skillm.Lock({"lib/a": full_entry()}))
        path = skillm.get_paths().lock_file
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["version"] == skillm.LOCK_VERSION
        assert data["skills"]["lib/a"]["model_scan"]["skill_sha256"] == "sha-1"

    def test_save_leaves_no_temp_file(self, bare_home):
        skillm.save_lock(skillm.Lock())
        skillm.save_lock(skillm.Lock({"lib/a": full_entry()}))
        names = sorted(p.name for p in skillm.get_paths().skillm.iterdir())
        assert names == ["lock.json"]

    def test_a_failed_save_keeps_the_old_file_and_leaves_no_temp(
        self, bare_home, monkeypatch
    ):
        skillm.save_lock(skillm.Lock({"lib/a": full_entry()}))
        path = skillm.get_paths().lock_file
        before = path.read_bytes()

        def boom(_fd):
            raise OSError("disk full")

        with monkeypatch.context() as patch:
            patch.setattr(skillm.os, "fsync", boom)
            with pytest.raises(OSError, match="disk full"):
                skillm.save_lock(skillm.Lock())
        assert path.read_bytes() == before
        assert sorted(p.name for p in path.parent.iterdir()) == ["lock.json"]

    def test_an_empty_rule_scan_output_round_trips(self, bare_home):
        entry = skillm.LockEntry()
        entry.rule_scan = skillm.RuleScanRecord("s", True, "1.0", "", "t")
        skillm.save_lock(skillm.Lock({"lib/a": entry}))
        assert skillm.load_lock().skills["lib/a"] == entry

    def test_locked_lock_saves_on_a_clean_exit_only(self, bare_home):
        with skillm.locked_lock() as lock:
            lock.skills["lib/a"] = skillm.LockEntry(repo_url="u")
        assert skillm.load_lock().skills["lib/a"].repo_url == "u"
        with pytest.raises(RuntimeError), skillm.locked_lock() as lock:
            lock.skills["lib/b"] = skillm.LockEntry()
            raise RuntimeError("caller failed")
        assert list(skillm.load_lock().skills) == ["lib/a"]

    @pytest.mark.skipif(sys.platform == "win32", reason="no flock")
    def test_locked_lock_holds_an_exclusive_flock(self, bare_home):
        import fcntl

        sidecar = skillm.get_paths().skillm / "lock.json.flock"
        with skillm.locked_lock():
            fd = os.open(sidecar, os.O_RDWR)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
        fd = os.open(sidecar, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

    def test_explicit_path(self, tmp_path):
        target = tmp_path / "x" / "lock.json"
        skillm.save_lock(skillm.Lock({"lib/a": skillm.LockEntry()}), target)
        assert skillm.load_lock(target).skills == {"lib/a": skillm.LockEntry()}

    @pytest.mark.parametrize(
        "text, needle",
        [
            ("", "not valid JSON|Expecting value"),
            ("{not json", "Expecting|not valid"),
            ("[]", "expected an object"),
            ('{"version": 1}', "skills"),
            ('{"version": 99, "skills": {}}', "version"),
            ('{"version": 1, "skills": {}, "extra": 1}', "unknown field"),
            ('{"version": 1, "skills": {"nokey": {}}}', "<clone>/<skill>"),
            ('{"version": 1, "skills": {"../x/y": {}}}', "<clone>/<skill>"),
            ('{"version": 1, "skills": {"a/b": []}}', "expected an object"),
            ('{"version": 1, "skills": {"a/b": {"bogus": 1}}}', "unknown field"),
            ('{"version": 1, "skills": {"a/b": {"repo_url": 3}}}', "repo_url"),
            (
                '{"version": 1, "skills": {"a/b": {"model_scan": {"skill_sha256": "s"}}}}',
                "model_scan",
            ),
        ],
    )
    def test_a_corrupt_file_fails_clearly_and_is_never_reset(
        self, bare_home, text, needle
    ):
        path = skillm.get_paths().lock_file
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf-8")
        with pytest.raises(skillm.LockFileError) as err:
            skillm.load_lock()
        assert str(path) in str(err.value)
        assert "does not reset" in str(err.value)
        assert re.search(needle, str(err.value))
        assert path.read_text(encoding="utf-8") == text

    def test_bad_verdict_and_arms_are_rejected(self, bare_home):
        entry = full_entry()
        skillm.save_lock(skillm.Lock({"lib/a": entry}))
        path = skillm.get_paths().lock_file
        data = json.loads(path.read_text(encoding="utf-8"))
        data["skills"]["lib/a"]["model_scan"]["verdict"] = "maybe"
        path.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(skillm.LockFileError, match="unknown verdict"):
            skillm.load_lock()
        data["skills"]["lib/a"]["model_scan"]["verdict"] = "warn"
        data["skills"]["lib/a"]["model_scan"]["arms"]["main"]["findings"] = "x"
        path.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(skillm.LockFileError, match="findings"):
            skillm.load_lock()

    def test_lock_key_validates_names(self):
        assert skillm.lock_key("lib", "a") == "lib/a"
        with pytest.raises(skillm.CopyError):
            skillm.lock_key("lib", "../a")


class TestRecords:
    def test_record_model_scan_keeps_the_fields_and_drops_extras(self):
        entry = skillm.LockEntry()
        arms = {
            "m": {
                "findings": ["x"],
                "notes": None,
                "incomplete_reason": "refusal",
                "z": 1,
            }
        }
        record = skillm.record_model_scan(
            entry, **model_args(verdict="incomplete", arms=arms)
        )
        assert entry.model_scan is record
        assert record.arms == {
            "m": {"findings": ["x"], "notes": [], "incomplete_reason": "refusal"}
        }
        assert record.commit == "c0ffee"
        assert record.confirmed_at is None

    def test_a_new_result_drops_the_confirmation(self):
        entry = full_entry()
        assert entry.model_scan and entry.model_scan.confirmed_at
        skillm.record_model_scan(entry, **model_args(skill_sha256="sha-2"))
        assert entry.model_scan.confirmed_at is None
        assert not skillm.model_scan_cleared(entry.model_scan)

    def test_unknown_verdict_is_refused(self):
        with pytest.raises(ValueError):
            skillm.record_model_scan(skillm.LockEntry(), **model_args(verdict="maybe"))

    @pytest.mark.parametrize("verdict", ["pass", "block"])
    def test_only_warn_and_incomplete_can_be_confirmed(self, verdict):
        entry = skillm.LockEntry()
        skillm.record_model_scan(entry, **model_args(verdict=verdict))
        with pytest.raises(ValueError):
            skillm.confirm_model_scan(entry)
        with pytest.raises(ValueError):
            skillm.confirm_model_scan(skillm.LockEntry())

    def test_clear_vetted_keeps_the_scan_results_r9a(self):
        entry = full_entry()
        skillm.clear_vetted(entry)
        assert entry.vetted is None
        assert entry.model_scan is not None and entry.model_scan.confirmed_at
        assert entry.rule_scan is not None
        assert entry.repo_url

    def test_record_vetted_takes_path_hash_and_commit(self, tmp_path):
        entry = skillm.LockEntry()
        copy = skillm.VettedCopy(tmp_path / "v", "hh", [])
        skillm.record_vetted(entry, copy, "abc", "sj")
        assert entry.vetted is not None
        vetted = entry.vetted
        assert (vetted.folder, vetted.sha256, vetted.commit, vetted.skill_sha256) == (
            str(tmp_path / "v"),
            "hh",
            "abc",
            "sj",
        )

    @pytest.mark.parametrize(
        "reasons, storable",
        [
            ([None], True),
            (["oversize", "symlink_outside"], True),
            (["nested_git", "unreadable", "missing_skill_md", "refusal"], True),
            (["transport"], False),
            (["rate_limited"], False),
            (["invalid_output"], False),
            (["oversize", "transport"], False),
        ],
    )
    def test_which_incomplete_results_are_stored_r10i(self, reasons, storable):
        arms = {f"arm{i}": {"incomplete_reason": r} for i, r in enumerate(reasons)}
        assert skillm.incomplete_is_storable(arms) is storable


def model(verdict, sha="s", prompt="p", version="v", confirmed=None):
    return skillm.ModelScanRecord(
        sha, verdict, prompt, version, {}, "t", None, confirmed
    )


class TestReuse:
    def test_rule_scan_needs_the_same_files_and_scanner_version_r32e(self):
        for passed in (True, False):
            record = skillm.RuleScanRecord("s", passed, "1.0", "out", "t")
            assert skillm.rule_scan_reusable(record, "s", "1.0")
            assert not skillm.rule_scan_reusable(record, "other", "1.0")
            assert not skillm.rule_scan_reusable(record, "s", "1.1")
        assert not skillm.rule_scan_reusable(None, "s", "1.0")

    def test_a_pass_survives_a_prompt_or_version_change_r32c(self):
        record = model("pass")
        assert skillm.model_scan_reusable(record, "s", "p", "v")
        assert skillm.model_scan_reusable(record, "s", "new-prompt", "v")
        assert skillm.model_scan_reusable(record, "s", "p", "new-version")
        assert not skillm.model_scan_reusable(record, "changed-files", "p", "v")

    @pytest.mark.parametrize("verdict", ["warn", "incomplete", "block"])
    def test_other_verdicts_need_prompt_and_version_to_match_too(self, verdict):
        record = model(verdict, confirmed="t")
        assert skillm.model_scan_reusable(record, "s", "p", "v")
        assert not skillm.model_scan_reusable(record, "s", "new-prompt", "v")
        assert not skillm.model_scan_reusable(record, "s", "p", "new-version")
        assert not skillm.model_scan_reusable(record, "changed", "p", "v")

    def test_never_scanned_is_not_reusable(self):
        assert not skillm.model_scan_reusable(None, "s", "p", "v")

    def test_what_clears_a_skill_r10j(self):
        assert skillm.model_scan_cleared(model("pass"))
        assert not skillm.model_scan_cleared(model("warn"))
        assert skillm.model_scan_cleared(model("warn", confirmed="t"))
        assert not skillm.model_scan_cleared(model("incomplete"))
        assert skillm.model_scan_cleared(model("incomplete", confirmed="t"))
        assert not skillm.model_scan_cleared(model("block", confirmed="t"))
        assert not skillm.model_scan_cleared(None)


# --- skilljudge hash ---


def write_stub(bin_dir: Path, body: str) -> None:
    bin_dir.mkdir(exist_ok=True)
    path = bin_dir / "skilljudge"
    path.write_text(f"#!{sys.executable}\nimport sys, json\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def only_stub(bare_home, monkeypatch, tmp_path):
    """PATH holds only a bin folder the test fills."""
    bin_dir = tmp_path / "only-bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    return bin_dir


class TestSkillHash:
    def test_parses_the_conftest_stub(self, bare_home, tmp_path):
        folder = tmp_path / "s"
        folder.mkdir()
        (folder / "SKILL.md").write_text("x", encoding="utf-8")
        got = skillm.skill_hash(folder)
        assert got.version == "0.3.0"
        assert got.prompt_hash == "stub-prompt-hash"
        assert len(got.skill_sha256) == 64
        assert skillm.skill_hash(folder) == got

    def test_passes_exactly_hash_and_the_folder(self, only_stub, tmp_path):
        record = tmp_path / "args.json"
        write_stub(
            only_stub,
            f"open({str(record)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
            "print(json.dumps({'skill_sha256': 'a', 'prompt_hash': 'b', 'version': 'c', 'x': 1}))",
        )
        got = skillm.skill_hash(tmp_path)
        assert (got.skill_sha256, got.prompt_hash, got.version) == ("a", "b", "c")
        assert json.loads(record.read_text()) == ["hash", str(tmp_path)]

    def test_exit_4_is_a_clear_error(self, bare_home, tmp_path):
        with pytest.raises(skillm.SkillHashError, match=r"exit 4.*bad input"):
            skillm.skill_hash(tmp_path / "does-not-exist")

    def test_other_exit_codes_fail(self, only_stub, tmp_path):
        write_stub(only_stub, "sys.exit(7)")
        with pytest.raises(skillm.SkillHashError, match="exited 7"):
            skillm.skill_hash(tmp_path)

    def test_missing_skilljudge_is_named(self, only_stub, tmp_path):
        with pytest.raises(skillm.SkillHashError, match="not on PATH"):
            skillm.skill_hash(tmp_path)

    @pytest.mark.parametrize(
        "body",
        [
            "print('not json')",
            "print('[]')",
            "print(json.dumps({'skill_sha256': 'a'}))",
            "print(json.dumps({'skill_sha256': 'a', 'prompt_hash': '', 'version': 'c'}))",
            "print(json.dumps({'skill_sha256': 1, 'prompt_hash': 'b', 'version': 'c'}))",
            "",
        ],
    )
    def test_unusable_output_fails(self, only_stub, tmp_path, body):
        write_stub(only_stub, body)
        with pytest.raises(skillm.SkillHashError, match="usable|empty"):
            skillm.skill_hash(tmp_path)

    def test_timeout_fails_clearly(self, only_stub, tmp_path):
        write_stub(only_stub, "import time; time.sleep(30)")
        with pytest.raises(skillm.SkillHashError, match="failed to run"):
            skillm.skill_hash(tmp_path, timeout=0.5)

    def test_hash_of_a_scanned_copy_matches_what_a_scan_reports(
        self, bare_home, tmp_path
    ):
        folder = tmp_path / "gamma"
        folder.mkdir()
        (folder / "SKILL.md").write_text("---\nname: gamma\n---\n", encoding="utf-8")
        scan = bare_home.env  # the stub scan prints the same hash as the stub hash
        out = subprocess.run(
            ["skilljudge", "scan", str(folder), "--json"],
            capture_output=True,
            text=True,
            env=scan,
            check=False,
        )
        assert (
            json.loads(out.stdout)["skill_sha256"]
            == skillm.skill_hash(folder).skill_sha256
        )

    def test_the_stub_incomplete_for_epsilon_is_storable_r10i(
        self, bare_home, tmp_path
    ):
        folder = tmp_path / "epsilon"
        folder.mkdir()
        (folder / "SKILL.md").write_text("---\nname: epsilon\n---\n", encoding="utf-8")
        out = subprocess.run(
            ["skilljudge", "scan", str(folder), "--json"],
            capture_output=True,
            text=True,
            env=bare_home.env,
            check=False,
        )
        result = json.loads(out.stdout)
        assert (out.returncode, result["verdict"]) == (3, "incomplete")
        assert skillm.incomplete_is_storable(result["arms"])
