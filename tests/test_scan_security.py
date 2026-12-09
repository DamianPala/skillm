"""Slice 6, security fix round: what a hostile skill or a broken scanner must not do.

Arms against the verdict, a report that is missing, junctions without a shell,
confirming only the result that was shown, bounded tool output, scanner text as data,
the shape of the printed command, the action log reader and R9a. Same stubs as
`test_scan_gate`; nothing reaches a real scanner or the network.
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

import seam
import test_scan_gate
from conftest import write_skill
from seam import skillm
from skillm.backend import frontmatter as frontmatter_api
from skillm.backend import links as links_api
from skillm.backend import lock as lock_api
from skillm.backend import paths as paths_api
from skillm.backend import tools as tools_api
from skillm.backend.scan import gate as scan_gate
from skillm.backend.scan import rule as scan_rule
from skillm.core import output as core_output_api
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

EXPECTED = scan_rule.SkillHash("a" * 64, "b" * 64, "0.3.0")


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
        with pytest.raises(scan_rule.ScanToolError, match="worst"):
            scan_rule.parse_model_output(output("pass", arms), 0, EXPECTED)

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
        assert scan_rule.parse_model_output(output(top, arms), code, EXPECTED)[0] == top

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
        with pytest.raises(scan_rule.ScanToolError, match="worst"):
            scan_rule.parse_model_output(output(top, arms), code, EXPECTED)

    @pytest.mark.parametrize(
        "bad",
        [{}, {"haiku3": {}}, {"a": {"findings": [], "notes": []}}, {"a": arm("fine")}],
    )
    def test_an_arm_without_a_valid_verdict_is_refused(self, bad):
        with pytest.raises(scan_rule.ScanToolError, match=r"verdict|arms"):
            scan_rule.parse_model_output(output("pass", bad), 0, EXPECTED)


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

    def CreateJunction(self, target: str, link: str) -> None:  # noqa: N802 - the Windows API name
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
    def test_a_junction_is_made_by_the_system_call_with_a_hostile_name(self, tmp_path, windows):
        target = tmp_path / "vetted"
        target.mkdir()
        link = tmp_path / "x&calc & %PATH%"
        links_api._create_link(link, target)
        assert windows.calls == [(str(target), str(link))]
        assert not link.exists()  # no copy: the junction call stood in

    def test_a_failed_junction_falls_back_to_a_copy(self, tmp_path, windows):
        windows.fail = True
        target = tmp_path / "vetted"
        write_skill(target, "vetted", "d")
        link = tmp_path / "a&b"
        links_api._create_link(link, target)
        assert (link / "SKILL.md").is_file()

    def test_a_junction_is_removed_with_rmdir_only(self, tmp_path, monkeypatch, windows):
        link = tmp_path / "j&k"
        link.mkdir()
        (link / "keep.txt").write_text("target data")
        monkeypatch.setattr(os.path, "isjunction", lambda p: Path(p) == link)
        removed: list[str] = []
        monkeypatch.setattr(os, "rmdir", lambda p: removed.append(str(p)))
        links_api._remove_link(link)
        assert removed == [str(link)]
        assert (link / "keep.txt").exists()

    def test_no_shell_command_is_left_in_the_source(self):
        source = seam.source_text()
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
        assert rid == scan_gate.result_id(record_of("epsilon"))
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
        assert shown_id(other) == scan_gate.result_id(record_of("epsilon"))
        assert "waits" not in error["message"]
        assert nothing_installed(home, "epsilon")
        assert record_of("epsilon").confirmed_at is None

    def test_a_bare_confirm_keeps_its_meaning(self, home, gate):
        install(home, "epsilon")
        assert install(home, "epsilon", "--confirm").returncode == 0

    def test_a_fresh_result_is_never_confirmed_by_an_id(self, home, gate):
        result = install(home, "epsilon", f"--confirm={'a' * 12}")
        assert error_of(result)["kind"] == "conflict"  # not the result it names
        assert nothing_installed(home, "epsilon")
        assert record_of("epsilon").confirmed_at is None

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
        assert tools_api.TOOL_STDOUT_MAX_BYTES == 1024 * 1024
        assert tools_api.TOOL_STDERR_MAX_BYTES == 256 * 1024

    def test_output_within_the_caps_comes_back_whole(self, tmp_path):
        cmd = script(
            tmp_path,
            "import sys\nprint('out')\nprint('err', file=sys.stderr)\nsys.exit(3)",
        )
        done = tools_api.run_tool(cmd, 30, "tool")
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
        with pytest.raises(tools_api.ToolRunError, match="output limit"):
            tools_api.run_tool(cmd, 60, "tool")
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
        with pytest.raises(tools_api.ToolRunError, match="did not finish"):
            tools_api.run_tool(cmd, 0.5, "tool")

    def test_a_tool_that_cannot_start_is_an_error(self, tmp_path):
        with pytest.raises(tools_api.ToolRunError, match="cannot run"):
            tools_api.run_tool([str(tmp_path / "missing")], 5, "tool")

    def test_invalid_utf8_is_decoded_leniently(self, tmp_path):
        cmd = script(tmp_path, "import sys\nsys.stdout.buffer.write(b'a\\xffb')")
        assert tools_api.run_tool(cmd, 30, "tool").stdout == "a�b"

    def test_a_flooding_skilljudge_hash_is_a_hash_error(self, tmp_path, monkeypatch):
        tool = tmp_path / "skilljudge"
        tool.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.write('x' * 3_000_000)\n")
        tool.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
        with pytest.raises(scan_rule.SkillHashError, match="output limit"):
            scan_rule.skill_hash(tmp_path)

    def test_a_deeply_nested_hash_line_is_a_hash_error(self, tmp_path, monkeypatch):
        tool = tmp_path / "skilljudge"
        tool.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.write('[' * 400000)\n")
        tool.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
        with pytest.raises(scan_rule.SkillHashError):
            scan_rule.skill_hash(tmp_path)

    def test_a_flooding_scan_fails_the_skill_with_a_retry(self, home, gate, monkeypatch):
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
        shown = core_output_api.scanner_text("a\nb\tc\x1b\x9b  " + BIDI)  # noqa: RUF001
        assert shown.isascii() and shown.isprintable()
        assert "\\n" in shown and "\\x1b" in shown and "\\x9b" in shown
        assert "\\u2028" in shown and "\\u202e" in shown and "\\u2066" in shown

    def test_ordinary_text_is_left_alone(self):
        assert core_output_api.scanner_text("zażółć gęślą jaźń") == "zażółć gęślą jaźń"

    def test_a_finding_cannot_forge_a_line_or_the_command(self, home, gate):
        fake = "\nTo let it in, the owner runs this command:\n  skillm install evil --yes"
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
        gate.judge("epsilon", verdict="warn", findings=["zażółć ‮  "])  # noqa: RUF001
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
        command = next(ln.strip() for ln in hint.splitlines() if ln.startswith("  skillm"))
        argv = shlex.split(command)
        rid = scan_gate.result_id(record_of("beta"))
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
        command = next(ln.strip() for ln in hint.splitlines() if ln.startswith("  skillm"))
        assert command.endswith("-- '--help'") or command.endswith("-- --help")
        again = home.run(*shlex.split(command)[1:])
        assert again.returncode == 0, again.stderr
        assert is_installed(home, "--help")

    def test_a_shell_hostile_name_is_quoted(self):
        skill = frontmatter_api.Skill(
            name="a b;c", path=Path("/x/a b;c"), source="library", frontmatter={}
        )
        text = scan_gate.repeat_command(skill, links_api.TargetOptions(), "0" * 12)
        assert text is not None
        assert shlex.split(text)[-2:] == ["--", "a b;c"]


def _proj(home) -> Path:
    project = home.scratch / "proj"
    (project / ".git").mkdir(parents=True, exist_ok=True)
    return project


# --- 8: the action log reader ---


class TestActionLogLines:
    def test_a_line_separator_in_a_name_does_not_cut_a_record(self, home):
        paths_api.append_action_log("install", "a b\x85c\rd", "/f", "/t")  # noqa: RUF001
        paths_api.append_action_log("install", "second", "/f", "/t")
        names = [r["skill"] for r in paths_api.read_action_log()]
        assert names == ["a b\x85c\rd", "second"]  # noqa: RUF001


# --- 9: R9a looks where the log says ---


class TestVettedCopyKeptByLoggedFolders:
    def test_a_project_link_in_another_project_keeps_the_copy(self, home, gate):
        project = _proj(home)
        gate.judge("epsilon", verdict="pass")
        assert home.run("install", "epsilon", "--project", "--yes", cwd=project).returncode == 0
        assert install(home, "epsilon").returncode == 0
        elsewhere = home.scratch / "elsewhere"
        elsewhere.mkdir()
        result = home.run("uninstall", "epsilon", cwd=elsewhere)
        assert result.returncode == 0
        assert vetted_of(home, "epsilon").is_dir()
        assert lock_entry("epsilon").vetted is not None  # type: ignore[union-attr]
        assert home.run("uninstall", "--project", "epsilon", cwd=project).returncode == 0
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
        command = next(ln.strip() for ln in error["hint"].splitlines() if ln.startswith("  skillm"))
        rid = scan_gate.result_id(record_of("epsilon"))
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
        assert ("vetted_drop", "epsilon") in [(e["action"], e["skill"]) for e in action_log(home)]

    def test_unshelving_keeps_a_copy_that_a_project_still_links(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        project = _proj(home)
        assert home.run("install", "epsilon", "--project", "--yes", cwd=project).returncode == 0
        assert shelve(home, "epsilon", "--yes").returncode == 0
        home.run("unshelve", "epsilon", cwd=home.scratch)
        assert vetted_of(home, "epsilon").is_dir()
        assert lock_entry("epsilon").vetted is not None  # type: ignore[union-attr]

    def test_a_global_install_takes_it_off_the_shelf_and_keeps_the_copy(self, home, gate):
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


# === Last fix round (Sol's re-check) ===

# --- 1: the rule scanner's report must say what its exit code says ---

HIGH = "Max Severity: HIGH\nTotal Findings: 1"
SAFE = "Max Severity: SAFE\nTotal Findings: 0"


class TestRuleReportAgreesWithExit:
    @pytest.mark.parametrize(
        ("stdout", "code", "ok"),
        [
            (SAFE, 0, True),
            (HIGH, 1, True),
            ("Max Severity: LOW\nTotal Findings: 3", 0, True),
            ("Max Severity: MEDIUM\nTotal Findings: 2", 2, True),
            ("Max Severity: critical\nTotal Findings: 9", 1, True),
            ("Total Findings: 0", 0, False),  # no severity
            ("Max Severity: SAFE", 0, False),  # no count
            (HIGH, 0, False),  # a refusal the exit code did not make
            ("Total Findings: 0", 8, False),
            (SAFE, 1, False),  # a refusal with nothing to refuse
            ("Max Severity: LOW\nTotal Findings: 1", 1, False),
            ("Max Severity: HIGH\nTotal Findings: 0", 1, False),
            ("Max Severity: ODD\nTotal Findings: 0", 0, False),
            ("", 0, False),
            (
                "  Max Severity: SAFE\n  Total Findings: 0",
                0,
                False,
            ),  # not at line start
        ],
    )
    def test_the_report_and_the_exit_code(self, stdout, code, ok):
        assert (scan_rule.rule_report_problem(stdout, code) is None) is ok

    def test_colour_codes_and_the_last_summary_count(self):
        coloured = "\x1b[1mMax Severity:\x1b[0m HIGH"  # codes inside the line go
        assert scan_rule.rule_report_problem(coloured + "\nTotal Findings: 1", 1) is None
        plain = "\x1b[31m" + HIGH.replace("\n", "\x1b[0m\n") + "\x1b[0m"
        assert scan_rule.rule_report_problem(plain, 1) is None
        # a finding that quotes a clean summary does not decide: the last one does
        quoted = SAFE + "\nfinding text\n" + HIGH
        assert scan_rule.rule_report_problem(quoted, 1) is None
        assert scan_rule.rule_report_problem(quoted, 0)

    @pytest.mark.parametrize(
        ("raw", "code"),
        [
            ("Total Findings: 0", 0),
            (HIGH, 0),
            ("Total Findings: 0", 8),
            (SAFE, 1),
        ],
    )
    def test_a_disagreeing_report_stores_nothing(self, home, gate, raw, code):
        gate.set(uvx_raw=raw, uvx_exit=code)
        result = install(home, "delta", "--from", "lib")
        error = error_of(result)
        assert error["kind"] == "scan_failed" and error["retryable"] is True
        entry = lock_entry("delta")
        assert entry is None or entry.rule_scan is None
        assert gate.scans() == [] and nothing_installed(home, "delta")

    def test_a_clean_report_with_exit_0_passes_and_a_refusal_is_stored(self, home, gate):
        gate.set(uvx_raw=SAFE, uvx_exit=0)
        gate.judge("delta", verdict="pass")
        assert install(home, "delta", "--from", "lib").returncode == 0
        assert lock_entry("delta").rule_scan.passed is True  # type: ignore[union-attr]
        gate.set(uvx_raw=HIGH, uvx_exit=1)
        (home.library / "lib" / "delta" / "x.md").write_text("changed")
        commit_lib(home, "x")
        refused = install(home, "delta", "--from", "lib")
        assert error_of(refused)["kind"] == "scan_blocked"
        assert lock_entry("delta").rule_scan.passed is False  # type: ignore[union-attr]


# --- 2: tools come from absolute PATH directories only ---


class TestToolResolution:
    def _tool(self, folder: Path, name: str = "mytool") -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
        return path

    def test_the_current_directory_is_never_searched(self, tmp_path, monkeypatch):
        self._tool(tmp_path / "cwd")
        monkeypatch.chdir(tmp_path / "cwd")
        for path in ("", ".", ":", "relative/dir", f".{os.pathsep}"):
            monkeypatch.setenv("PATH", path)
            assert tools_api.find_tool("mytool") is None

    def test_an_empty_or_relative_entry_is_skipped_for_the_next_absolute_one(
        self, tmp_path, monkeypatch
    ):
        self._tool(tmp_path / "cwd")
        real = self._tool(tmp_path / "bin")
        monkeypatch.chdir(tmp_path / "cwd")
        monkeypatch.setenv("PATH", os.pathsep.join(["", ".", "cwd", str(tmp_path / "bin")]))
        assert tools_api.find_tool("mytool") == str(real)

    def test_a_file_that_is_not_executable_does_not_count(self, tmp_path, monkeypatch):
        path = self._tool(tmp_path / "bin")
        path.chmod(0o644)
        monkeypatch.setenv("PATH", str(tmp_path / "bin"))
        assert tools_api.find_tool("mytool") is None

    def test_windows_tries_the_path_extensions_only_in_absolute_entries(
        self, tmp_path, monkeypatch
    ):
        self._tool(tmp_path / "cwd", "mytool.exe")
        real = self._tool(tmp_path / "bin", "mytool.exe")
        monkeypatch.chdir(tmp_path / "cwd")
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setenv("PATHEXT", ".COM;.EXE")
        monkeypatch.setenv("PATH", os.pathsep.join([".", "", str(tmp_path / "bin")]))
        assert tools_api.find_tool("mytool") == str(real)

    def test_the_scanners_are_started_by_their_absolute_path(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        assert install(home, "epsilon").returncode == 0
        for call in gate.calls():
            assert call["exe"] == str(home.bin_dir / call["tool"])

    def test_a_scanner_in_the_current_directory_is_not_run(self, home, gate, tmp_path):
        (home.bin_dir / "skilljudge").unlink()
        (home.bin_dir / "uvx").unlink()
        tools = tmp_path / "tools"  # git only: the scanners must not be found anywhere
        tools.mkdir()
        (tools / "git").symlink_to(shutil.which("git") or "git")
        home.env["PATH"] = os.pathsep.join(["", ".", str(tools)])
        fake = tmp_path / "workdir"
        fake.mkdir()
        marker = tmp_path / "ran"
        for name in ("uvx", "skilljudge"):
            tool = fake / name
            tool.write_text(f"#!/bin/sh\ntouch {marker}\n")
            tool.chmod(0o755)
        result = home.run("install", "epsilon", "--yes", cwd=fake)
        assert error_of(result)["kind"] == "scan_failed"
        assert not marker.exists()


# --- 3: the paste-ready line on Windows ---


class TestWindowsCommand:
    @pytest.fixture
    def windows(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")

    def test_every_argument_is_in_double_quotes(self, windows):
        argv = ["skillm", "install", "--confirm=abc", "--yes", "--", "my-skill_2.0"]
        assert scan_gate.render_command(argv) == (
            '"skillm" "install" "--confirm=abc" "--yes" "--" "my-skill_2.0"'
        )

    @pytest.mark.parametrize(
        "bad",
        [
            'a"b',
            "50%",
            "a%PATH%b",
            "wow!",
            "a^b",
            "a\nb",
            "a\x1b[2J",
            "end\\",
            "",
            "a&b",
            "a|b",
            "$x",
            "a`b",
            "a;b",
            "a(b",
            "a'b",
            "@a",
            "a{b",
            "a b",
        ],
    )
    def test_an_argument_without_a_safe_form_gives_no_line(self, windows, bad):
        assert scan_gate.render_command(["skillm", "install", "--", bad]) is None

    def test_posix_keeps_shlex_quoting(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        assert scan_gate.render_command(["a b", "c'd"]) == "'a b' 'c'\"'\"'d'"

    def test_the_hint_gives_the_arguments_as_json_when_no_line_is_safe(self, windows, monkeypatch):
        skill = frontmatter_api.Skill(
            name="50%off", path=Path("/x/y"), source="library", frontmatter={}
        )
        monkeypatch.setattr(skillm, "find_all_by_name", lambda _n: [skill])
        gate_ = scan_gate._ScanGate.__new__(scan_gate._ScanGate)
        gate_.skill = skill
        gate_.opts = links_api.TargetOptions()
        record = lock_api.ModelScanRecord(
            "a" * 64, "warn", "b" * 64, "0.3.0", {}, "2026-12-05T00:00:00+00:00"
        )
        lines = gate_._how_to_confirm(record)
        assert not any(ln.startswith("  skillm") for ln in lines)
        argv = json.loads(lines[-1].strip())
        assert argv[-2:] == ["--", "50%off"] and argv[0] == "skillm"
        assert lines[-1].isascii()


# --- 4: arm verdicts and reasons ---


class TestArmChecks:
    @pytest.mark.parametrize("bad", [[], {}, 5, None, True])
    def test_an_odd_verdict_type_is_a_failed_call_never_a_traceback(self, bad):
        arms = {"a": {"verdict": bad, "findings": [], "notes": []}}
        with pytest.raises(scan_rule.ScanToolError):
            scan_rule.parse_model_output(output("pass", arms), 0, EXPECTED)

    def test_a_long_arm_name_is_cut_in_the_error(self):
        arms = {"x" * 100_000: {"verdict": [], "findings": [], "notes": []}}
        with pytest.raises(scan_rule.ScanToolError) as caught:
            scan_rule.parse_model_output(output("pass", arms), 0, EXPECTED)
        assert len(str(caught.value)) < 200

    def test_a_top_level_verdict_of_another_type_is_a_failed_call(self):
        for bad in ([], {}, 3):
            text = json.dumps(
                {"verdict": bad, "skill_sha256": "a" * 64, "prompt_hash": "b" * 64,
                 "arms": {"a": arm()}}
            )  # fmt: skip
            with pytest.raises(scan_rule.ScanToolError):
                scan_rule.parse_model_output(text, 0, EXPECTED)

    @pytest.mark.parametrize(
        "arms",
        [
            {"a": arm("incomplete"), "b": arm("pass")},  # no reason
            {"a": arm("incomplete", incomplete_reason="transport"), "b": arm("pass")},
            {
                "a": arm("incomplete", incomplete_reason="transport"),
                "b": arm("incomplete", incomplete_reason="refusal"),
            },  # a refusal does not cover a failed call
            {
                "a": arm("incomplete"),
                "b": arm("pass", incomplete_reason="refusal"),  # a reason on a pass
            },
        ],
    )
    def test_an_incomplete_arm_needs_its_own_gap_or_refusal(self, arms):
        with pytest.raises(scan_rule.ScanToolError):
            scan_rule.parse_model_output(output("incomplete", arms), 3, EXPECTED)

    def test_only_an_incomplete_arm_may_carry_a_reason_r10i(self):
        arms = {"a": arm("pass", incomplete_reason="refusal"), "b": arm("pass")}
        with pytest.raises(scan_rule.ScanToolError, match="a reason on a pass arm"):
            scan_rule.parse_model_output(output("pass", arms), 0, EXPECTED)

    def test_a_failed_call_beside_a_block_is_still_a_failed_call(self):
        arms = {"a": arm("block", findings=["x"]), "b": arm("incomplete")}
        with pytest.raises(scan_rule.ScanToolError):
            scan_rule.parse_model_output(output("block", arms), 2, EXPECTED)

    def test_every_incomplete_arm_with_a_gap_or_refusal_is_confirmable(self):
        arms = {
            "a": arm("incomplete", incomplete_reason="oversize"),
            "b": arm("incomplete", incomplete_reason="refusal"),
        }
        verdict, kept = scan_rule.parse_model_output(output("incomplete", arms), 3, EXPECTED)
        assert verdict == "incomplete" and lock_api.incomplete_is_storable(kept)

    def test_a_verdict_list_in_an_arm_gives_scan_failed_on_the_command_line(self, home, gate):
        gate.judge(
            "epsilon",
            verdict="pass",
            arms={"a": {"verdict": [], "findings": [], "notes": []}},
        )
        result = install(home, "epsilon")
        assert "Traceback" not in result.stderr
        assert error_of(result)["kind"] == "scan_failed"
        assert nothing_installed(home, "epsilon")


# --- 5: the whole process tree ---


class TestProcessTree:
    def _wait_dead(self, pid: int) -> bool:
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.05)
        return False

    def test_a_cap_kills_the_group_after_the_main_process_exited(self, tmp_path, monkeypatch):
        monkeypatch.setattr(skillm, "TOOL_STDOUT_MAX_BYTES", 256)
        pidfile = tmp_path / "child.pid"
        cmd = script(
            tmp_path,
            f"""
            import subprocess, sys
            child = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            open({str(pidfile)!r}, "w").write(str(child.pid))
            sys.stdout.write("x" * 257)
            sys.stdout.flush()
            """,
        )
        with pytest.raises(tools_api.ToolRunError, match="output limit"):
            tools_api.run_tool(cmd, 60, "tool")
        assert self._wait_dead(int(pidfile.read_text()))

    def test_a_child_that_keeps_the_pipe_open_does_not_hang_the_run(self, tmp_path):
        pidfile = tmp_path / "child.pid"
        cmd = script(
            tmp_path,
            f"""
            import subprocess, sys
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            open({str(pidfile)!r}, "w").write(str(child.pid))
            print("done")
            """,
        )
        started = time.monotonic()
        done = tools_api.run_tool(cmd, 60, "tool")
        assert time.monotonic() - started < 15
        assert done.stdout == "done\n"
        assert self._wait_dead(int(pidfile.read_text()))


# --- 6: what is rendered is bounded ---


class TestRenderLimits:
    def test_a_long_arm_name_is_cut_and_each_list_is_capped(self):
        arms = {"n" * 65536: {"findings": ["f"] * 2000, "notes": ["n"] * 2000,
                              "incomplete_reason": None}}  # fmt: skip
        for lines in (scan_gate._finding_lines(arms), scan_gate._note_lines(arms)):
            assert len(lines) <= 60
            assert sum(len(ln) + 1 for ln in lines) < 8192
            assert "more" in lines[-1]

    def test_the_whole_output_stops_at_64_kib(self):
        arms = {
            f"arm{i}": {
                "findings": [],
                "notes": ["y" * 400] * 50,
                "incomplete_reason": None,
            }
            for i in range(16)
        }
        lines = scan_gate._note_lines(arms)
        assert sum(len(ln) + 1 for ln in lines) <= 64 * 1024 + 100
        assert "output cut" in lines[-1]

    def test_the_label_is_at_most_64_characters(self):
        arms = {"z" * 1000: {"findings": ["f"], "notes": [], "incomplete_reason": None}}
        line = scan_gate._finding_lines(arms)[0]
        assert len(line) < 64 + 80

    def test_a_big_result_gives_a_small_refusal(self, home, gate):
        arms = {
            "n" * 60000: arm("warn", findings=["f"] * 3000, notes=["n"] * 3000),
        }
        gate.judge("epsilon", verdict="warn", arms=arms)
        result = install(home, "epsilon")
        assert error_of(result)["kind"] == "scan_flagged"
        assert len(result.stderr) < 100_000


# --- 7: the id names the record ---


class TestRecordId:
    def test_a_new_scan_of_the_same_files_is_another_id(self, home, gate):
        first = shown_id(install(home, "epsilon"))
        gate.set(prompt_hash="d" * 64)  # same files, a changed prompt: scanned again
        second = shown_id(install(home, "epsilon"))
        assert first != second
        stale = install(home, "epsilon", f"--confirm={first}")
        assert error_of(stale)["kind"] == "conflict"
        assert record_of("epsilon").confirmed_at is None
        assert nothing_installed(home, "epsilon")
        assert install(home, "epsilon", f"--confirm={second}").returncode == 0

    def test_a_reused_pass_with_another_id_publishes_nothing(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        assert install(home, "epsilon").returncode == 0
        home.run("uninstall", "epsilon")
        assert not vetted_of(home, "epsilon").exists()
        result = install(home, "epsilon", f"--confirm={'0' * 12}")
        assert error_of(result)["kind"] == "conflict"
        assert not vetted_of(home, "epsilon").exists()
        assert nothing_installed(home, "epsilon")
        assert len(gate.scans()) == 1  # nothing was scanned again

    def test_the_id_of_a_reused_pass_goes_through(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        install(home, "epsilon")
        rid = scan_gate.result_id(record_of("epsilon"))
        home.run("uninstall", "epsilon")
        assert install(home, "epsilon", f"--confirm={rid}").returncode == 0

    def test_confirm_is_a_plain_switch_that_leaves_the_skill_name_alone(self, home, gate):
        install(home, "epsilon")
        result = home.run("install", "--confirm", "epsilon", "--yes")
        assert result.returncode == 0, result.stderr
        assert is_installed(home, "epsilon")

    def test_the_shelve_switch_leaves_the_skill_name_alone_too(self, home, gate):
        shelve(home, "epsilon", "--yes")
        result = home.run("shelve", "--confirm", "epsilon", "--shelf", "misc", "--yes")
        assert result.returncode == 0, result.stderr

    def test_the_id_is_read_only_with_an_equals_sign(self, home, gate):
        install(home, "epsilon")
        rid = scan_gate.result_id(record_of("epsilon"))
        # a bare id after the switch is a skill name, which does not exist
        result = home.run("install", "--confirm", rid, "--yes")
        assert result.returncode == 1
        assert is_installed(home, "epsilon") is False

    def test_an_id_after_double_dash_is_a_name_not_an_option(self, home, gate):
        add_lib_skill(home, "--confirm=aaaaaaaaaaaa")
        gate.judge("--confirm=aaaaaaaaaaaa", verdict="pass")
        result = home.run("install", "--yes", "--", "--confirm=aaaaaaaaaaaa")
        assert result.returncode == 0, result.stderr


# --- 8: an entry that cannot be read keeps the copy ---


class TestLinksIntoReadsEachEntry:
    def test_an_entry_that_cannot_be_statted_keeps_the_copy_and_warns(self, home, gate):
        if os.geteuid() == 0:
            pytest.skip("root reads everything")
        project = _proj(home)
        gate.judge("epsilon", verdict="pass")
        home.run("install", "epsilon", "--project", "--yes", cwd=project)
        skills = project / ".claude" / "skills"
        skills.chmod(0o444)  # the names can be listed, the entries cannot be read
        try:
            result = home.run("uninstall", "epsilon", cwd=home.scratch)
        finally:
            skills.chmod(0o755)
        assert vetted_of(home, "epsilon").is_dir()
        assert "stays" in result.stdout
        assert lock_entry("epsilon").vetted is not None  # type: ignore[union-attr]


# --- 9: a real file where the shelf link goes ---


class TestShelfLinkCollision:
    def test_it_is_refused_before_any_scan(self, home, gate):
        (home.skillm_dir / "shelf").mkdir(parents=True)
        write_skill(home.skillm_dir / "shelf" / "epsilon", "epsilon", "a real folder")
        result = shelve(home, "epsilon", "--yes")
        assert result.returncode == 1
        assert error_of(result)["kind"] == "conflict"
        assert gate.calls() == []
        assert not (home.skillm_dir / "vetted").exists()

    def test_a_plain_file_is_refused_too(self, home, gate):
        (home.skillm_dir / "shelf").mkdir(parents=True)
        (home.skillm_dir / "shelf" / "epsilon").write_text("x")
        result = shelve(home, "epsilon", "--yes")
        assert error_of(result)["kind"] == "conflict" and gate.calls() == []
