"""R32, R32b, R32c, R32e, R10h, R9a: the lock file, skilljudge hash, reuse predicates."""

import json
import os
import re
import stat
import subprocess
import sys
import threading
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from seam import skillm

H1 = "1" * 64
H2 = "2" * 64
H3 = "3" * 64
FP = "f" * 64
ARMS = {
    "main": {"findings": ["f1"], "notes": ["n1"], "incomplete_reason": None},
    "second": {"findings": [], "notes": [], "incomplete_reason": "oversize"},
}


def model_args(**over: Any) -> dict[str, Any]:
    args: dict[str, Any] = dict(
        skill_sha256=H1,
        verdict="warn",
        prompt_hash=H2,
        skilljudge_version="0.3.0",
        arms=ARMS,
        fingerprint=FP,
        commit="c0ffee",
    )
    args.update(over)
    return args


def full_entry() -> skillm.LockEntry:
    entry = skillm.LockEntry(repo_url="https://example.invalid/r.git")
    entry.rule_scan = skillm.RuleScanRecord(
        H1,
        False,
        "1.2.3",
        "refused: reason",
        "2026-12-05T10:00:00+00:00",
        "c0ffee",
        FP,
    )
    skillm.record_model_scan(entry, **model_args())
    skillm.confirm_model_scan(entry, "2026-12-05T11:00:00+00:00")
    entry.vetted = skillm.VettedRecord("vh", "2026-12-05T12:00:00+00:00", "c0ffee", H3)
    return entry


def saved_json(entry: skillm.LockEntry | None = None) -> dict[str, Any]:
    skillm.save_lock(skillm.Lock({"lib/a": entry or full_entry()}))
    return json.loads(skillm.get_paths().lock_file.read_text(encoding="utf-8"))


def write_lock(data: Any) -> Path:
    path = skillm.get_paths().lock_file
    path.parent.mkdir(parents=True, exist_ok=True)
    text = data if isinstance(data, str) else json.dumps(data)
    path.write_text(text, encoding="utf-8")
    return path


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
        assert data["skills"]["lib/a"]["model_scan"]["skill_sha256"] == H1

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
        entry.rule_scan = skillm.RuleScanRecord("s", True, "1.0", "", "t", None, FP)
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


class TestLockFileTrust:
    """Item 13: how lock.json is opened; item 14: one validation for load and save."""

    def test_a_link_in_place_of_the_lock_file_is_refused_item13(
        self, bare_home, tmp_path
    ):
        real = tmp_path / "real-lock.json"
        real.write_text('{"version": 1, "skills": {}}', encoding="utf-8")
        path = skillm.get_paths().lock_file
        path.parent.mkdir(parents=True)
        os.symlink(real, path)
        with pytest.raises(skillm.LockFileError, match="link is refused"):
            skillm.load_lock()
        with pytest.raises(skillm.LockFileError):
            with skillm.locked_lock():
                pass

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no fifo")
    def test_a_special_file_is_refused_without_blocking_item13(self, bare_home):
        path = skillm.get_paths().lock_file
        path.parent.mkdir(parents=True)
        os.mkfifo(path)
        with pytest.raises(skillm.LockFileError, match="not a regular file"):
            skillm.load_lock()

    @pytest.mark.skipif(not hasattr(os, "getuid"), reason="no owners")
    def test_a_file_of_another_user_is_refused_item13(self, bare_home, monkeypatch):
        write_lock({"version": 1, "skills": {}})
        with monkeypatch.context() as patched:
            patched.setattr(skillm.os, "getuid", lambda: os.stat(".").st_uid + 1)
            with pytest.raises(skillm.LockFileError, match="another user"):
                skillm.load_lock()

    def test_an_oversize_file_is_refused_item13(self, bare_home, monkeypatch):
        write_lock('{"version": 1, "skills": {}}' + " " * 100)
        monkeypatch.setattr(skillm, "LOCK_MAX_BYTES", 50)
        with pytest.raises(skillm.LockFileError, match="larger than"):
            skillm.load_lock()

    def test_the_vetted_folder_is_never_read_from_the_file_item13(self, bare_home):
        data = saved_json()
        data["skills"]["lib/a"]["vetted"]["folder"] = "/etc"
        write_lock(data)
        with pytest.raises(skillm.LockFileError, match="unknown field"):
            skillm.load_lock()

    def test_the_vetted_folder_follows_the_key_item13(self):
        key = skillm.lock_key("lib", "a")
        clone, _, skill = key.partition("/")
        assert (
            skillm.vetted_path(clone, skill) == skillm.get_paths().vetted / "lib" / "a"
        )
        assert skillm.vetted_path_for_key(key) == skillm.vetted_path("lib", "a")

    def test_duplicate_keys_are_refused_item14(self, bare_home):
        path = write_lock(
            '{"version": 1, "skills": {"lib/a": {}, "lib/a": {"repo_url": "x"}}}'
        )
        with pytest.raises(skillm.LockFileError, match="duplicate key"):
            skillm.load_lock()
        write_lock('{"version": 1, "version": 1, "skills": {}}')
        with pytest.raises(skillm.LockFileError, match="duplicate key"):
            skillm.load_lock()
        assert path.exists()

    def corrupt(self, mutate):
        data = saved_json()
        mutate(data["skills"]["lib/a"]["model_scan"])
        write_lock(data)

    def test_an_incomplete_without_an_allowed_reason_is_refused_on_load_item14(
        self, bare_home
    ):
        def mutate(record):
            record["verdict"] = "incomplete"
            record["arms"] = {
                "m": {"findings": [], "notes": [], "incomplete_reason": None}
            }
            record["confirmed_at"] = None

        self.corrupt(mutate)
        with pytest.raises(skillm.LockFileError, match="gap or refusal"):
            skillm.load_lock()

    def test_a_transport_failure_cannot_be_stored_item14(self, bare_home):
        def mutate(record):
            record["verdict"] = "incomplete"
            record["arms"] = {
                "m": {"findings": [], "notes": [], "incomplete_reason": "transport"}
            }

        self.corrupt(mutate)
        with pytest.raises(skillm.LockFileError, match="gap or refusal"):
            skillm.load_lock()

    @pytest.mark.parametrize("stamp", ["yesterday", "", "2026-13-45", "12:00", 5])
    def test_a_confirmation_time_that_is_not_iso_is_refused_item14(
        self, bare_home, stamp
    ):
        self.corrupt(lambda record: record.update(confirmed_at=stamp))
        with pytest.raises(skillm.LockFileError):
            skillm.load_lock()

    @pytest.mark.parametrize("verdict", ["pass", "block"])
    def test_a_confirmed_pass_or_block_is_refused_item14(self, bare_home, verdict):
        self.corrupt(lambda record: record.update(verdict=verdict))
        with pytest.raises(skillm.LockFileError, match="cannot be confirmed"):
            skillm.load_lock()

    def test_save_refuses_what_load_would_refuse_item14(self, bare_home):
        skillm.save_lock(skillm.Lock({"lib/a": full_entry()}))
        path = skillm.get_paths().lock_file
        before = path.read_bytes()
        bad = full_entry()
        assert bad.model_scan is not None
        bad.model_scan.confirmed_at = "yesterday"
        with pytest.raises(skillm.LockFileError, match="refusing to save"):
            skillm.save_lock(skillm.Lock({"lib/a": bad}))
        bad = full_entry()
        assert bad.model_scan is not None
        bad.model_scan.verdict = "block"
        with pytest.raises(skillm.LockFileError, match="refusing to save"):
            skillm.save_lock(skillm.Lock({"lib/a": bad}))
        assert path.read_bytes() == before
        assert sorted(p.name for p in path.parent.iterdir()) == ["lock.json"]

    def test_a_save_syncs_the_folder_after_the_rename_item15(
        self, bare_home, monkeypatch
    ):
        order: list[str] = []
        real_replace, real_sync = os.replace, skillm._fsync_dir
        monkeypatch.setattr(
            skillm.os,
            "replace",
            lambda a, b: (order.append("replace"), real_replace(a, b)),
        )
        monkeypatch.setattr(
            skillm,
            "_fsync_dir",
            lambda p: (order.append(f"sync {p.name}"), real_sync(p)),
        )
        skillm.save_lock(skillm.Lock())
        assert order == ["replace", f"sync {skillm.get_paths().skillm.name}"]

    def test_two_threads_changing_the_lock_lose_no_update_item15(self, bare_home):
        errors: list[BaseException] = []

        def add(i: int) -> None:
            try:
                for n in range(8):
                    with skillm.locked_lock() as lock:
                        lock.skills[f"lib/s{i}-{n}"] = skillm.LockEntry(repo_url="u")
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=add, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []
        assert len(skillm.load_lock().skills) == 32

    def test_the_lock_is_reentrant_in_one_thread_item15(self, bare_home):
        with skillm.locked_lock() as outer:
            outer.skills["lib/a"] = skillm.LockEntry()
            with skillm.locked_lock() as inner:  # must not deadlock
                assert inner is not outer


class TestLockSizeLimit:
    """Fix 5: what is written can always be read back."""

    def test_save_refuses_a_lock_the_reader_would_refuse(self, bare_home, monkeypatch):
        skillm.save_lock(skillm.Lock({"lib/a": full_entry()}))
        path = skillm.get_paths().lock_file
        before = path.read_bytes()
        monkeypatch.setattr(skillm, "LOCK_MAX_BYTES", len(before) - 1)
        with pytest.raises(skillm.LockFileError, match="more than the"):
            skillm.save_lock(
                skillm.Lock({"lib/a": full_entry(), "lib/b": full_entry()})
            )
        assert path.read_bytes() == before
        assert sorted(p.name for p in path.parent.iterdir()) == ["lock.json"]

    def test_a_lock_exactly_at_the_limit_round_trips(self, bare_home, monkeypatch):
        skillm.save_lock(skillm.Lock({"lib/a": full_entry()}))
        size = skillm.get_paths().lock_file.stat().st_size
        monkeypatch.setattr(skillm, "LOCK_MAX_BYTES", size)
        lock = skillm.Lock({"lib/a": full_entry()})
        skillm.save_lock(lock)
        assert skillm.load_lock() == lock

    def test_a_big_scanner_output_is_capped_with_a_marker(self):
        big = "x" * (skillm.SCAN_OUTPUT_MAX_BYTES * 4)
        record = skillm.RuleScanRecord(H1, False, "1", big, "t", None, FP)
        assert len(record.output.encode()) <= skillm.SCAN_OUTPUT_MAX_BYTES
        assert record.output.startswith("xxx")
        assert "truncated by skillm" in record.output
        assert str(len(big)) in record.output

    def test_a_short_output_is_untouched_and_capping_is_idempotent(self):
        assert skillm.cap_scan_output("fine") == "fine"
        big = "é" * skillm.SCAN_OUTPUT_MAX_BYTES  # two bytes each
        once = skillm.cap_scan_output(big)
        assert len(once.encode()) <= skillm.SCAN_OUTPUT_MAX_BYTES
        assert skillm.cap_scan_output(once) == once
        once.encode("utf-8")  # still valid text

    def test_many_noisy_scans_stay_far_below_the_file_limit(self, bare_home):
        big = "y" * (10 * 1024 * 1024)
        lock = skillm.Lock()
        for i in range(40):
            entry = skillm.LockEntry()
            entry.rule_scan = skillm.RuleScanRecord(H1, True, "1", big, "t", None, FP)
            lock.skills[f"lib/s{i}"] = entry
        skillm.save_lock(lock)
        assert skillm.get_paths().lock_file.stat().st_size < 12 * 1024 * 1024
        assert len(skillm.load_lock().skills) == 40

    def test_a_capped_record_survives_save_and_load(self, bare_home):
        entry = skillm.LockEntry()
        entry.rule_scan = skillm.RuleScanRecord(
            H1, False, "1", "z" * (skillm.SCAN_OUTPUT_MAX_BYTES + 5), "t", None, FP
        )
        skillm.save_lock(skillm.Lock({"lib/a": entry}))
        assert skillm.load_lock().skills["lib/a"] == entry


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
        skillm.record_model_scan(entry, **model_args(skill_sha256=H3))
        assert entry.model_scan.confirmed_at is None
        assert not skillm.model_scan_cleared(entry.model_scan)

    def test_unknown_verdict_is_refused(self):
        with pytest.raises(ValueError):
            skillm.record_model_scan(skillm.LockEntry(), **model_args(verdict="maybe"))

    def test_a_result_needs_the_copys_fingerprint_item12(self):
        with pytest.raises(ValueError, match="fingerprint"):
            skillm.record_model_scan(skillm.LockEntry(), **model_args(fingerprint=""))

    def test_an_incomplete_without_an_allowed_reason_is_refused_item14(self):
        for arms in (
            {},
            {"m": {"incomplete_reason": None}},
            {"m": {"incomplete_reason": "transport"}},
        ):
            entry = skillm.LockEntry()
            with pytest.raises(ValueError, match="gap or refusal"):
                skillm.record_model_scan(
                    entry, **model_args(verdict="incomplete", arms=arms)
                )
            assert entry.model_scan is None

    @pytest.mark.parametrize("verdict", ["pass", "block"])
    def test_only_warn_and_incomplete_can_be_confirmed(self, verdict):
        entry = skillm.LockEntry()
        skillm.record_model_scan(entry, **model_args(verdict=verdict))
        with pytest.raises(ValueError):
            skillm.confirm_model_scan(entry)
        assert entry.model_scan is not None and entry.model_scan.confirmed_at is None
        with pytest.raises(ValueError):
            skillm.confirm_model_scan(skillm.LockEntry())

    def test_clear_vetted_keeps_the_scan_results_r9a(self):
        entry = full_entry()
        skillm.clear_vetted(entry)
        assert entry.vetted is None
        assert entry.model_scan is not None and entry.model_scan.confirmed_at
        assert entry.rule_scan is not None
        assert entry.repo_url

    def test_record_vetted_takes_hash_and_commit_and_stores_no_folder_item13(
        self, tmp_path
    ):
        entry = skillm.LockEntry()
        copy = skillm.VettedCopy(tmp_path / "v", "hh", [])
        skillm.record_vetted(entry, copy, "abc", "sj")
        assert entry.vetted is not None
        vetted = entry.vetted
        assert (vetted.sha256, vetted.commit, vetted.skill_sha256) == (
            "hh",
            "abc",
            "sj",
        )
        assert "folder" not in asdict(vetted)
        assert str(tmp_path) not in json.dumps(asdict(entry))

    def test_confirm_takes_only_an_iso_timestamp_item14(self):
        entry = skillm.LockEntry()
        skillm.record_model_scan(entry, **model_args())
        with pytest.raises(ValueError, match="ISO"):
            skillm.confirm_model_scan(entry, "yesterday")
        assert entry.model_scan is not None and entry.model_scan.confirmed_at is None
        skillm.confirm_model_scan(entry, "2026-12-05T11:00:00+00:00")
        assert entry.model_scan.confirmed_at == "2026-12-05T11:00:00+00:00"

    @pytest.mark.parametrize(
        "reasons, storable",
        [
            ([None], False),
            ([], False),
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


def model(verdict, sha="s", prompt="p", version="v", confirmed=None, fp="fp"):
    return skillm.ModelScanRecord(
        sha, verdict, prompt, version, {}, "t", None, confirmed, fp
    )


class TestReuse:
    def test_rule_scan_needs_the_same_files_fingerprint_and_version_r32e(self):
        for passed in (True, False):
            record = skillm.RuleScanRecord("s", passed, "1.0", "out", "t", None, "fp")
            assert skillm.rule_scan_reusable(record, "s", "1.0", "fp")
            assert not skillm.rule_scan_reusable(record, "other", "1.0", "fp")
            assert not skillm.rule_scan_reusable(record, "s", "1.1", "fp")
            assert not skillm.rule_scan_reusable(record, "s", "1.0", "other-fp")
            assert not skillm.rule_scan_reusable(record, "s", "1.0", "")
        assert not skillm.rule_scan_reusable(None, "s", "1.0", "fp")

    def test_a_record_without_a_fingerprint_is_never_reused_item12(self):
        old = skillm.RuleScanRecord("s", True, "1.0", "out", "t")
        assert not skillm.rule_scan_reusable(old, "s", "1.0", "")
        assert not skillm.rule_scan_reusable(old, "s", "1.0", "fp")
        assert not skillm.model_scan_reusable(model("pass", fp=""), "s", "p", "v", "")

    def test_a_pass_survives_a_prompt_or_version_change_r32c(self):
        record = model("pass")
        assert skillm.model_scan_reusable(record, "s", "p", "v", "fp")
        assert skillm.model_scan_reusable(record, "s", "new-prompt", "v", "fp")
        assert skillm.model_scan_reusable(record, "s", "p", "new-version", "fp")
        assert not skillm.model_scan_reusable(record, "changed-files", "p", "v", "fp")

    def test_a_matching_judge_hash_is_not_enough_item12(self):
        # a link target changed: skilljudge's hash is the same, skillm's fingerprint is not
        for verdict in ("pass", "warn", "block"):
            record = model(verdict, confirmed="t" if verdict == "warn" else None)
            assert skillm.model_scan_reusable(record, "s", "p", "v", "fp")
            assert not skillm.model_scan_reusable(record, "s", "p", "v", "other-fp")

    @pytest.mark.parametrize("verdict", ["warn", "incomplete", "block"])
    def test_other_verdicts_need_prompt_and_version_to_match_too(self, verdict):
        record = model(verdict, confirmed="t")
        assert skillm.model_scan_reusable(record, "s", "p", "v", "fp")
        assert not skillm.model_scan_reusable(record, "s", "new-prompt", "v", "fp")
        assert not skillm.model_scan_reusable(record, "s", "p", "new-version", "fp")
        assert not skillm.model_scan_reusable(record, "changed", "p", "v", "fp")

    def test_never_scanned_is_not_reusable(self):
        assert not skillm.model_scan_reusable(None, "s", "p", "v", "fp")

    def test_what_clears_a_skill_r10j(self):
        assert skillm.model_scan_cleared(model("pass"))
        assert not skillm.model_scan_cleared(model("warn"))
        assert skillm.model_scan_cleared(
            model("warn", confirmed="2026-12-05T11:00:00+00:00")
        )
        assert not skillm.model_scan_cleared(model("incomplete"))
        assert not skillm.model_scan_cleared(
            model("block", confirmed="2026-12-05T11:00:00+00:00")
        )
        assert not skillm.model_scan_cleared(None)

    def test_what_clears_a_skill_ignores_a_bad_record_item14(self):
        assert not skillm.model_scan_cleared(model("warn", confirmed="yesterday"))
        assert not skillm.model_scan_cleared(
            model("pass", confirmed="2026-12-05T11:00:00+00:00")
        )
        assert not skillm.model_scan_cleared(
            model("incomplete", confirmed="2026-12-05T11:00:00+00:00")
        )
        stored = model("incomplete", confirmed="2026-12-05T11:00:00+00:00")
        stored.arms = {
            "m": {"findings": [], "notes": [], "incomplete_reason": "oversize"}
        }
        assert skillm.model_scan_cleared(stored)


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
        assert re.fullmatch("[0-9a-f]{64}", got.prompt_hash)
        assert len(got.skill_sha256) == 64
        assert skillm.skill_hash(folder) == got

    def test_passes_exactly_hash_and_the_folder(self, only_stub, tmp_path):
        record = tmp_path / "args.json"
        write_stub(
            only_stub,
            f"open({str(record)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
            f"print(json.dumps({{'skill_sha256': {H1!r}, 'prompt_hash': {H2!r}, "
            "'version': 'c', 'x': 1}))",
        )
        got = skillm.skill_hash(tmp_path)
        assert (got.skill_sha256, got.prompt_hash, got.version) == (H1, H2, "c")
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
        "body, needle",
        [
            ("print('not json')", "no usable JSON"),
            ("print('[]')", "no usable JSON"),
            ("print(json.dumps({'skill_sha256': 'a'}))", "no usable JSON"),
            ("", "no usable JSON"),
            ("print(json.dumps({'skill_sha256': 1, 'prompt_hash': 'b', 'version': 'c'}))", "invalid"),
            ("print(json.dumps({'skill_sha256': 'a', 'prompt_hash': 'b', 'version': 'c'}))", "invalid"),
        ],
    )  # fmt: skip
    def test_unusable_output_fails(self, only_stub, tmp_path, body, needle):
        write_stub(only_stub, body)
        with pytest.raises(skillm.SkillHashError, match=needle):
            skillm.skill_hash(tmp_path)

    @pytest.mark.parametrize(
        "sha, prompt, version",
        [
            ("A" * 64, "b" * 64, "v1"),  # upper case
            ("a" * 63, "b" * 64, "v1"),  # short
            ("a" * 65, "b" * 64, "v1"),  # long
            ("a" * 64 + "\n", "b" * 64, "v1"),  # trailing newline
            ("g" * 64, "b" * 64, "v1"),  # not hex
            ("a" * 64, "", "v1"),
            ("a" * 64, "b" * 64, ""),
            ("a" * 64, "b" * 64, "v" * 65),
            ("a" * 64, "b" * 64, "v\x1b[31m"),  # control character
            ("a" * 64, "b" * 64, 7),
        ],
    )
    def test_a_malformed_hash_or_version_is_refused_item12(
        self, only_stub, tmp_path, sha, prompt, version
    ):
        line = json.dumps(
            {"skill_sha256": sha, "prompt_hash": prompt, "version": version}
        )
        write_stub(only_stub, f"print({line!r})")
        with pytest.raises(skillm.SkillHashError, match="invalid hash line"):
            skillm.skill_hash(tmp_path)

    def test_duplicate_keys_in_the_hash_line_are_refused_item12(
        self, only_stub, tmp_path
    ):
        line = (
            '{"skill_sha256": "' + "a" * 64 + '", "skill_sha256": "' + "b" * 64 + '", '
            '"prompt_hash": "' + "c" * 64 + '", "version": "v"}'
        )
        write_stub(only_stub, f"print({line!r})")
        with pytest.raises(skillm.SkillHashError, match="no usable JSON"):
            skillm.skill_hash(tmp_path)

    def test_the_conftest_stub_frames_names_and_contents_item12(
        self, bare_home, tmp_path
    ):
        one, two = tmp_path / "one", tmp_path / "two"
        for folder, name, text in ((one, "ab", "c"), (two, "a", "bc")):
            folder.mkdir()
            (folder / "SKILL.md").write_text("x", encoding="utf-8")
            (folder / name).write_text(text, encoding="utf-8")
        assert (
            skillm.skill_hash(one).skill_sha256 != skillm.skill_hash(two).skill_sha256
        )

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
