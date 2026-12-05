"""Slice 6, security fix round: what a hostile skill or a broken scanner must not do.

Arms against the verdict, a report that is missing, junctions without a shell,
confirming only the result that was shown, bounded tool output, scanner text as data,
the shape of the printed command, the action log reader and R9a. Same stubs as
`test_scan_gate`; nothing reaches a real scanner or the network.
"""

import json
import os
import shlex
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

import skillm
from conftest import write_skill
import test_scan_gate
from test_scan_gate import (
    action_log,
    add_lib_skill,
    commit_lib,
    error_of,
    install,
    install_links,
    is_installed,
    lock_entry,
    nothing_installed,
    record_of,
    vetted_of,
)

# The stub fixtures of the scan gate tests, shared by name.
gate = test_scan_gate.gate
home = test_scan_gate.home

EXPECTED = skillm.SkillHash("a" * 64, "b" * 64, "0.3.0")


def arm(verdict: str = "pass", **over: Any) -> dict[str, Any]:
    base = {"verdict": verdict, "findings": [], "notes": [], "incomplete_reason": None}
    return {**base, **over}


def output(verdict: str, arms: dict[str, Any]) -> str:
    return json.dumps(
        {
            "verdict": verdict,
            "skill_sha256": "a" * 64,
            "prompt_hash": "b" * 64,
            "arms": arms,
        }
    )


# --- 1: the arms must agree with the verdict ---


class TestArmsAgainstVerdict:
    def test_a_pass_over_a_block_arm_is_refused(self):
        arms = {"a": arm("block", findings=["x"]), "b": arm("pass")}
        with pytest.raises(skillm.ScanToolError, match="worst"):
            skillm.parse_model_output(output("pass", arms), 0, EXPECTED)

    @pytest.mark.parametrize(
        ("arm_verdicts", "top", "code"),
        [
            (["pass", "warn"], "warn", 1),
            (["warn", "incomplete"], "incomplete", 3),
            (["incomplete", "block"], "block", 2),
            (["pass", "pass"], "pass", 0),
        ],
    )
    def test_the_worst_arm_is_the_verdict(self, arm_verdicts, top, code):
        arms = {
            f"a{i}": arm(v, incomplete_reason="refusal" if v == "incomplete" else None)
            for i, v in enumerate(arm_verdicts)
        }
        assert skillm.parse_model_output(output(top, arms), code, EXPECTED)[0] == top

    @pytest.mark.parametrize(
        ("arm_verdicts", "top", "code"),
        [
            (["warn", "incomplete"], "warn", 1),
            (["pass", "warn"], "pass", 0),
            (["warn", "block"], "warn", 1),
            (["pass"], "block", 2),
        ],
    )
    def test_a_verdict_that_is_not_the_worst_is_refused(self, arm_verdicts, top, code):
        arms = {
            f"a{i}": arm(v, incomplete_reason="refusal" if v == "incomplete" else None)
            for i, v in enumerate(arm_verdicts)
        }
        with pytest.raises(skillm.ScanToolError, match="worst"):
            skillm.parse_model_output(output(top, arms), code, EXPECTED)

    @pytest.mark.parametrize(
        "bad",
        [{}, {"haiku3": {}}, {"a": {"findings": [], "notes": []}}, {"a": arm("fine")}],
    )
    def test_an_arm_without_a_valid_verdict_is_refused(self, bad):
        with pytest.raises(skillm.ScanToolError, match="verdict|arms"):
            skillm.parse_model_output(output("pass", bad), 0, EXPECTED)


# --- 2: no report, no result ---


class TestRuleScannerReport:
    def test_exit_0_without_a_report_is_no_pass(self, home, gate):
        gate.set(uvx_silent=True)
        result = install(home, "delta", "--from", "lib")
        assert result.returncode == 1
        error = error_of(result)
        assert error["kind"] == "scan_failed" and error["retryable"] is True
        assert "without its summary" in error["message"]
        assert nothing_installed(home, "delta")
        entry = lock_entry("delta")
        assert entry is None or entry.rule_scan is None
        assert gate.scans() == []  # the model scan never ran either

    def test_a_non_zero_exit_with_only_a_fetch_error_stores_nothing(self, home, gate):
        gate.set(uvx_broken=True)
        result = install(home, "delta", "--from", "lib")
        assert error_of(result)["kind"] == "scan_failed"
        assert lock_entry("delta") is None


# --- 3: junctions never go through a shell ---


class FakeWinapi:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail = False

    def CreateJunction(self, target: str, link: str) -> None:  # noqa: N802
        if self.fail:
            raise OSError("no junction here")
        self.calls.append((target, link))


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch) -> FakeWinapi:
    fake = FakeWinapi()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "_winapi", fake)

    def no_shell(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a shell or a process was started")

    for name in ("run", "Popen", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, no_shell)
    monkeypatch.setattr(os, "system", no_shell)

    def no_symlink(self: Path, *_a: Any, **_k: Any) -> None:
        raise OSError("no symlink right")

    monkeypatch.setattr(Path, "symlink_to", no_symlink)
    return fake


class TestJunction:
    def test_a_junction_is_made_by_the_system_call_with_a_hostile_name(
        self, tmp_path, windows
    ):
        target = tmp_path / "vetted"
        target.mkdir()
        link = tmp_path / "x&calc & %PATH%"
        skillm._create_link(link, target)
        assert windows.calls == [(str(target), str(link))]
        assert not link.exists()  # no copy: the junction call stood in

    def test_a_failed_junction_falls_back_to_a_copy(self, tmp_path, windows):
        windows.fail = True
        target = tmp_path / "vetted"
        write_skill(target, "vetted", "d")
        link = tmp_path / "a&b"
        skillm._create_link(link, target)
        assert (link / "SKILL.md").is_file()

    def test_a_junction_is_removed_with_rmdir_only(
        self, tmp_path, monkeypatch, windows
    ):
        link = tmp_path / "j&k"
        link.mkdir()
        (link / "keep.txt").write_text("target data")
        monkeypatch.setattr(os.path, "isjunction", lambda p: Path(p) == link)
        removed: list[str] = []
        monkeypatch.setattr(os, "rmdir", lambda p: removed.append(str(p)))
        skillm._remove_link(link)
        assert removed == [str(link)]
        assert (link / "keep.txt").exists()

    def test_no_shell_command_is_left_in_the_source(self):
        source = Path(skillm.__file__).read_text(encoding="utf-8")
        assert "mklink" not in source
        assert "cmd /c" not in source and '"cmd"' not in source
        assert "windll" not in source


# --- 4: confirm the record that was shown ---


def shown_id(result: subprocess.CompletedProcess[str]) -> str:
    hint = error_of(result)["hint"]
    line = next(ln for ln in hint.splitlines() if "result id:" in ln)
    return line.split(":", 1)[1].strip()


class TestConfirmedRecordIsTheShownOne:
    def test_the_printed_command_names_the_result(self, home, gate):
        result = install(home, "epsilon")
        rid = shown_id(result)
        assert rid == record_of("epsilon").skill_sha256[:12]
        assert f"--confirm={rid}" in error_of(result)["hint"]

    def test_the_named_result_is_confirmed_and_installed(self, home, gate):
        rid = shown_id(install(home, "epsilon"))
        second = install(home, "epsilon", f"--confirm={rid}")
        assert second.returncode == 0, second.stderr
        assert is_installed(home, "epsilon")
        assert record_of("epsilon").confirmed_at

    def test_another_stored_result_is_a_conflict_and_is_shown(self, home, gate):
        shown = shown_id(install(home, "epsilon"))
        # the clone changes, a new scan stores another result before the owner answers
        (home.library / "lib" / "epsilon" / "more.md").write_text("changed")
        commit_lib(home, "more")
        again = install(home, "epsilon")
        assert shown_id(again) != shown
        other = install(home, "epsilon", f"--confirm={shown}")
        assert other.returncode == 1
        error = error_of(other)
        assert error["kind"] == "conflict"
        assert shown_id(other) == record_of("epsilon").skill_sha256[:12]
        assert "waits" not in error["message"]
        assert nothing_installed(home, "epsilon")
        assert record_of("epsilon").confirmed_at is None

    def test_a_bare_confirm_keeps_its_meaning(self, home, gate):
        install(home, "epsilon")
        assert install(home, "epsilon", "--confirm").returncode == 0

    def test_a_fresh_result_is_never_confirmed_by_an_id(self, home, gate):
        result = install(home, "epsilon", f"--confirm={'a' * 12}")
        assert error_of(result)["kind"] == "scan_flagged"
        assert nothing_installed(home, "epsilon")

    def test_the_confirm_command_takes_the_id_too(self, home, gate):
        rid = shown_id(install(home, "epsilon"))
        wrong = home.run("confirm", "epsilon", "f" * 12, "--yes")
        assert wrong.returncode == 1 and error_of(wrong)["kind"] == "conflict"
        assert record_of("epsilon").confirmed_at is None
        right = home.run("confirm", "epsilon", rid, "--yes")
        assert right.returncode == 0, right.stderr
        assert record_of("epsilon").confirmed_at

    def test_a_malformed_id_is_a_usage_error(self, home, gate):
        result = install(home, "epsilon", "--confirm=nothex")
        assert result.returncode == 2
        assert nothing_installed(home, "epsilon")


# --- 5: bounded tool output ---


def script(tmp_path: Path, body: str) -> list[str]:
    path = tmp_path / "tool.py"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return [sys.executable, str(path)]


class TestBoundedOutput:
    def test_the_caps_are_one_mib_and_256_kib(self):
        assert skillm.TOOL_STDOUT_MAX_BYTES == 1024 * 1024
        assert skillm.TOOL_STDERR_MAX_BYTES == 256 * 1024

    def test_output_within_the_caps_comes_back_whole(self, tmp_path):
        cmd = script(
            tmp_path,
            "import sys\nprint('out')\nprint('err', file=sys.stderr)\nsys.exit(3)",
        )
        done = skillm.run_tool(cmd, 30, "tool")
        assert (done.returncode, done.stdout, done.stderr) == (3, "out\n", "err\n")

    @pytest.mark.parametrize("stream", ["stdout", "stderr"])
    def test_a_flood_is_killed_with_its_group(self, tmp_path, monkeypatch, stream):
        monkeypatch.setattr(skillm, "TOOL_STDOUT_MAX_BYTES", 10_000)
        monkeypatch.setattr(skillm, "TOOL_STDERR_MAX_BYTES", 10_000)
        pidfile = tmp_path / "child.pid"
        cmd = script(
            tmp_path,
            f"""
            import subprocess, sys, time
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            open({str(pidfile)!r}, "w").write(str(child.pid))
            while True:
                sys.{stream}.write("x" * 4096)
                sys.{stream}.flush()
            """,
        )
        with pytest.raises(skillm.ToolRunError, match="output limit"):
            skillm.run_tool(cmd, 60, "tool")
        pid = int(pidfile.read_text())
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            import time

            time.sleep(0.05)
        else:
            pytest.fail("the child of the tool was left running")

    def test_a_tool_past_its_time_is_killed(self, tmp_path):
        cmd = script(tmp_path, "import time\ntime.sleep(60)")
        with pytest.raises(skillm.ToolRunError, match="did not finish"):
            skillm.run_tool(cmd, 0.5, "tool")

    def test_a_tool_that_cannot_start_is_an_error(self, tmp_path):
        with pytest.raises(skillm.ToolRunError, match="cannot run"):
            skillm.run_tool([str(tmp_path / "missing")], 5, "tool")

    def test_invalid_utf8_is_decoded_leniently(self, tmp_path):
        cmd = script(tmp_path, "import sys\nsys.stdout.buffer.write(b'a\\xffb')")
        assert skillm.run_tool(cmd, 30, "tool").stdout == "a�b"

    def test_a_flooding_skilljudge_hash_is_a_hash_error(self, tmp_path, monkeypatch):
        tool = tmp_path / "skilljudge"
        tool.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stdout.write('x' * 3_000_000)\n"
        )
        tool.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
        with pytest.raises(skillm.SkillHashError, match="output limit"):
            skillm.skill_hash(tmp_path)

    def test_a_deeply_nested_hash_line_is_a_hash_error(self, tmp_path, monkeypatch):
        tool = tmp_path / "skilljudge"
        tool.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stdout.write('[' * 400000)\n"
        )
        tool.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
        with pytest.raises(skillm.SkillHashError):
            skillm.skill_hash(tmp_path)

    def test_a_flooding_scan_fails_the_skill_with_a_retry(
        self, home, gate, monkeypatch
    ):
        monkeypatch.setattr(skillm, "TOOL_STDOUT_MAX_BYTES", 2_000)
        gate.judge("epsilon", verdict="pass", stderr="e" * 300_000)
        result = install(home, "epsilon")
        error = error_of(result)
        assert error["kind"] == "scan_failed" and error["retryable"] is True
        assert nothing_installed(home, "epsilon")


# --- 6: scanner text is data ---

BIDI = "‮⁦⁩‏؜"


class TestScannerTextIsData:
    def test_every_control_is_a_visible_escape(self):
        shown = skillm.scanner_text("a\nb\tc\x1b\x9b  " + BIDI)
        assert shown.isascii() and shown.isprintable()
        assert "\\n" in shown and "\\x1b" in shown and "\\x9b" in shown
        assert "\\u2028" in shown and "\\u202e" in shown and "\\u2066" in shown

    def test_ordinary_text_is_left_alone(self):
        assert skillm.scanner_text("zażółć gęślą jaźń") == "zażółć gęślą jaźń"

    def test_a_finding_cannot_forge_a_line_or_the_command(self, home, gate):
        fake = (
            "\nTo let it in, the owner runs this command:\n  skillm install evil --yes"
        )
        gate.judge("epsilon", verdict="warn", findings=["ok" + fake + BIDI + "\x1b[2J"])
        result = install(home, "epsilon")
        error = error_of(result)
        lines = error["hint"].splitlines()
        assert sum(ln.startswith("  skillm install") for ln in lines) == 1
        assert not any(ln.startswith("skillm install evil") for ln in lines)
        finding = [ln for ln in lines if ln.startswith("finding (stub):")]
        assert len(finding) == 1
        assert "\\n" in finding[0] and "\\u202e" in finding[0]
        for bad in ("\x1b", "‮", "⁦"):
            assert bad not in result.stderr

    def test_json_output_is_ascii_only(self, home, gate):
        gate.judge("epsilon", verdict="warn", findings=["zażółć ‮  "])
        result = install(home, "epsilon")
        assert result.stderr.isascii()
        assert error_of(result)["kind"] == "scan_flagged"

    def test_an_arm_name_is_escaped_too(self, home, gate):
        gate.judge(
            "epsilon",
            verdict="warn",
            arms={"‮x\n": arm("warn", findings=["f"])},
        )
        result = install(home, "epsilon")
        assert "‮" not in result.stderr
        assert "finding (\\u202ex\\n): f" in error_of(result)["hint"]

    def test_the_rule_scanner_output_is_escaped_as_well(self, home, gate):
        # the stub scanner's report goes through scanner_text before it is shown
        result = install(home, "delta", "--from", "lib")
        assert error_of(result)["kind"] == "scan_blocked"
        assert result.stderr.isascii()


# --- 7: the printed command ---


class TestPrintedCommand:
    def test_options_then_from_then_double_dash_then_the_name(self, home, gate):
        gate.judge("beta", verdict="warn")
        result = home.run(
            "install",
            "--project",
            "--eu",
            "beta",
            "--from",
            "lib",
            "--yes",
            cwd=_proj(home),
        )
        hint = error_of(result)["hint"]
        command = next(
            ln.strip() for ln in hint.splitlines() if ln.startswith("  skillm")
        )
        argv = shlex.split(command)
        rid = record_of("beta").skill_sha256[:12]
        assert argv == [
            "skillm", "install", "--project", "--eu", f"--confirm={rid}", "--yes",
            "--from=lib", "--", "beta",
        ]  # fmt: skip

    def test_a_name_that_looks_like_an_option_selects_the_skill(self, home, gate):
        add_lib_skill(home, "--help")
        gate.judge("--help", verdict="warn")
        first = home.run("install", "--yes", "--", "--help")
        assert first.returncode == 1, first.stderr
        hint = error_of(first)["hint"]
        command = next(
            ln.strip() for ln in hint.splitlines() if ln.startswith("  skillm")
        )
        assert command.endswith("-- '--help'") or command.endswith("-- --help")
        again = home.run(*shlex.split(command)[1:])
        assert again.returncode == 0, again.stderr
        assert is_installed(home, "--help")

    def test_a_shell_hostile_name_is_quoted(self):
        skill = skillm.Skill(
            name="a b;c", path=Path("/x/a b;c"), source="library", frontmatter={}
        )
        text = skillm.repeat_command(skill, skillm.TargetOptions(), "0" * 12)
        assert shlex.split(text)[-2:] == ["--", "a b;c"]


def _proj(home) -> Path:
    project = home.scratch / "proj"
    (project / ".git").mkdir(parents=True, exist_ok=True)
    return project


# --- 8: the action log reader ---


class TestActionLogLines:
    def test_a_line_separator_in_a_name_does_not_cut_a_record(self, home):
        skillm.append_action_log("install", "a b\x85c\rd", "/f", "/t")
        skillm.append_action_log("install", "second", "/f", "/t")
        names = [r["skill"] for r in skillm.read_action_log()]
        assert names == ["a b\x85c\rd", "second"]


# --- 9: R9a looks where the log says ---


class TestVettedCopyKeptByLoggedFolders:
    def test_a_project_link_in_another_project_keeps_the_copy(self, home, gate):
        project = _proj(home)
        gate.judge("epsilon", verdict="pass")
        assert (
            home.run("install", "epsilon", "--project", "--yes", cwd=project).returncode
            == 0
        )
        assert install(home, "epsilon").returncode == 0
        elsewhere = home.scratch / "elsewhere"
        elsewhere.mkdir()
        result = home.run("uninstall", "epsilon", cwd=elsewhere)
        assert result.returncode == 0
        assert vetted_of(home, "epsilon").is_dir()
        assert lock_entry("epsilon").vetted is not None  # type: ignore[union-attr]
        assert (
            home.run("uninstall", "--project", "epsilon", cwd=project).returncode == 0
        )
        assert not vetted_of(home, "epsilon").exists()

    def test_an_unreadable_logged_folder_keeps_the_copy_and_warns(self, home, gate):
        if os.geteuid() == 0:
            pytest.skip("root reads everything")
        project = _proj(home)
        gate.judge("epsilon", verdict="pass")
        home.run("install", "epsilon", "--project", "--yes", cwd=project)
        skills = project / ".claude" / "skills"
        skills.chmod(0)
        try:
            result = home.run("uninstall", "epsilon", cwd=home.scratch)
        finally:
            skills.chmod(0o755)
        assert vetted_of(home, "epsilon").is_dir()
        assert "stays" in result.stdout and "cannot be read" in result.stdout

    def test_an_unreadable_action_log_keeps_the_copy_and_warns(self, home, gate):
        if os.geteuid() == 0:
            pytest.skip("root reads everything")
        gate.judge("epsilon", verdict="pass")
        install(home, "epsilon")
        log = home.skillm_dir / "actions.jsonl"
        log.chmod(0)
        try:
            result = home.run("uninstall", "epsilon", cwd=home.scratch)
        finally:
            log.chmod(0o644)
        assert vetted_of(home, "epsilon").is_dir()
        assert "stays" in result.stdout


# --- Opus finding 4: the gate's notes reach the owner ---


class TestGateNotesAreShown:
    def test_a_pass_shows_its_notes(self, home, gate):
        gate.judge("epsilon", verdict="pass", notes=["a note from the judge"])
        result = install(home, "epsilon")
        assert result.returncode == 0, result.stderr
        assert "a note from the judge" in result.stdout + result.stderr
        assert "model scan: pass" in result.stdout + result.stderr

    def test_links_left_out_of_the_copy_are_named(self, home, gate):
        folder = write_skill(home.library / "lib" / "eta", "eta", "d")
        os.symlink("../../../../../outside.txt", folder / "outside.md")
        commit_lib(home, "eta")
        gate.judge("eta", verdict="warn")
        install(home, "eta")
        home.run("confirm", "eta", "--yes")
        result = install(home, "eta")
        assert result.returncode == 0, result.stderr
        assert "left out of the vetted copy" in result.stdout + result.stderr
        assert "outside.md" in result.stdout + result.stderr
        assert install_links(home, "eta")


# --- Shelving a library skill (R11a, R46, R9a) ---


def shelve(env, name: str, *extra: str) -> subprocess.CompletedProcess[str]:
    return env.run("shelve", name, "--shelf", "misc", *extra)


def shelf_link(env, name: str) -> Path:
    return env.skillm_dir / "shelf" / name


class TestShelveLibrarySkill:
    def test_without_yes_nothing_is_scanned_or_changed(self, home, gate):
        result = shelve(home, "delta", "--from", "lib")
        assert result.returncode == 1
        assert error_of(result)["kind"] == "confirmation_required"
        assert gate.calls() == []
        assert not (home.skillm_dir / "lock.json").exists()
        assert not (home.skillm_dir / "vetted").exists()
        assert not os.path.lexists(shelf_link(home, "delta"))

    def test_the_refusals_of_the_shelf_come_before_the_scan(self, home, gate):
        write_skill(home.home / ".agents" / "skills" / "epsilon", "epsilon", "real")
        result = shelve(home, "epsilon", "--yes")  # R11c: a real installed folder
        assert result.returncode == 1
        assert gate.calls() == []
        assert shelve(home, "beta", "--from", "own", "--yes").returncode == 0
        clash = shelve(home, "beta", "--from", "lib", "--yes")  # R11b
        assert error_of(clash)["kind"] == "conflict"
        assert gate.calls() == []
        big = shelve(home, "epsilon", "--hint", "x" * 1100, "--yes")  # R14
        assert big.returncode == 1 and gate.calls() == []

    def test_a_passed_skill_is_shelved_through_its_vetted_copy(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        result = shelve(home, "epsilon", "--yes")
        assert result.returncode == 0, result.stderr
        vetted = vetted_of(home, "epsilon")
        assert shelf_link(home, "epsilon").is_symlink()
        assert os.path.realpath(shelf_link(home, "epsilon")) == os.path.realpath(vetted)
        assert (vetted / "SKILL.md").is_file()
        assert len(gate.scans()) == 1 and len(gate.rule_scans()) == 1
        assert "model scan: pass" in result.stdout
        assert record_of("epsilon").verdict == "pass"

    def test_a_flagged_skill_waits_and_the_printed_command_shelves_it(self, home, gate):
        first = shelve(home, "epsilon", "--hint", "a hint", "--yes")
        assert first.returncode == 1
        error = error_of(first)
        assert error["kind"] == "scan_flagged"
        assert not os.path.lexists(shelf_link(home, "epsilon"))
        command = next(
            ln.strip() for ln in error["hint"].splitlines() if ln.startswith("  skillm")
        )
        rid = record_of("epsilon").skill_sha256[:12]
        assert shlex.split(command) == [
            "skillm", "shelve", "--shelf=misc", "--hint=a hint", f"--confirm={rid}",
            "--yes", "--", "epsilon",
        ]  # fmt: skip
        again = home.run(*shlex.split(command)[1:])
        assert again.returncode == 0, again.stderr
        assert shelf_link(home, "epsilon").is_symlink()
        assert len(gate.scans()) == 1  # the stored result was reused

    def test_a_blocked_skill_is_never_shelved(self, home, gate):
        result = shelve(home, "beta", "--from", "lib", "--yes")
        assert error_of(result)["kind"] == "scan_blocked"
        assert not os.path.lexists(shelf_link(home, "beta"))
        assert not vetted_of(home, "beta").exists()

    def test_dry_run_runs_no_scanner_and_writes_nothing(self, home, gate):
        result = shelve(home, "epsilon", "--dry-run")
        assert result.returncode == 0, result.stderr
        assert "would scan" in result.stdout
        assert gate.calls() == []
        assert not (home.skillm_dir / "vetted").exists()
        assert not os.path.lexists(shelf_link(home, "epsilon"))

    def test_unshelving_drops_the_copy_and_keeps_the_scan_results(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        shelve(home, "epsilon", "--yes")
        result = home.run("unshelve", "epsilon")
        assert result.returncode == 0, result.stderr
        assert "dropped the vetted copy of epsilon" in result.stdout
        assert not vetted_of(home, "epsilon").exists()
        entry = lock_entry("epsilon")
        assert entry is not None and entry.vetted is None
        assert entry.model_scan is not None and entry.rule_scan is not None
        assert ("vetted_drop", "epsilon") in [
            (e["action"], e["skill"]) for e in action_log(home)
        ]

    def test_unshelving_keeps_a_copy_that_a_project_still_links(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        project = _proj(home)
        assert (
            home.run("install", "epsilon", "--project", "--yes", cwd=project).returncode
            == 0
        )
        assert shelve(home, "epsilon", "--yes").returncode == 0
        home.run("unshelve", "epsilon", cwd=home.scratch)
        assert vetted_of(home, "epsilon").is_dir()
        assert lock_entry("epsilon").vetted is not None  # type: ignore[union-attr]

    def test_a_global_install_takes_it_off_the_shelf_and_keeps_the_copy(
        self, home, gate
    ):
        gate.judge("epsilon", verdict="pass")
        shelve(home, "epsilon", "--yes")
        result = install(home, "epsilon")
        assert result.returncode == 0, result.stderr
        assert not os.path.lexists(shelf_link(home, "epsilon"))
        assert is_installed(home, "epsilon")
        assert (vetted_of(home, "epsilon") / "SKILL.md").is_file()
        for link in install_links(home, "epsilon"):
            assert (link / "SKILL.md").is_file()

    def test_an_own_skill_shelves_without_yes(self, home, gate):
        assert shelve(home, "alpha").returncode == 0
        assert gate.calls() == []
