"""Slice 6: the scan gate (R10 to R10k, R32c, R32e, R34, R35, R46, R9a, R26a).

The stubs here replace the conftest ones with configurable, call-recording versions:
`gate.judge(name, ...)` sets what `skilljudge scan` answers for a skill, and
`gate.calls()` lists every call either tool received. No test reaches the real
scanners, OpenRouter or the network.
"""

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import seam
from conftest import HomeEnv, _git, write_skill
from seam import skillm
from skillm import app as app_api
from skillm.backend import copies as copies_api
from skillm.backend import frontmatter as frontmatter_api
from skillm.backend import links as links_api
from skillm.backend import lock as lock_api
from skillm.backend import snapshot as snapshot_api
from skillm.backend import tools as tools_api
from skillm.backend import vetted as vetted_api
from skillm.backend.scan import gate as scan_gate
from skillm.backend.scan import rule as scan_rule
from skillm.core import errors as core_errors_api
from test_cli_standard import last_stderr_object
from textrun import run_text

PYTHON_LINE = "#!" + sys.executable + "\n"

JUDGE_STUB = r"""
import hashlib
import json
import os
import re
import sys
from pathlib import Path

cfg = json.loads(Path(os.environ["SKILLM_TEST_GATE"]).read_text())
args = sys.argv[1:]
with open(cfg["calls"], "a", encoding="utf-8") as record:
    record.write(
        json.dumps(
            {
                "tool": "skilljudge",
                "exe": sys.argv[0],
                "args": args,
                "key_set": bool(os.environ.get("OPENROUTER_API_KEY")),
            }
        )
        + "\n"
    )
EXIT = {"pass": 0, "warn": 1, "block": 2, "incomplete": 3}
DEFAULT = {"beta": "block", "epsilon": "incomplete"}
PROMPT = hashlib.sha256(b"stub prompt").hexdigest()


def folder_hash(folder):
    digest = hashlib.sha256()
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        name = str(path.relative_to(folder)).encode()
        data = path.read_bytes()
        digest.update(len(name).to_bytes(8, "big") + name)
        digest.update(len(data).to_bytes(8, "big") + data)
    return digest.hexdigest()


if len(args) < 2 or args[0] not in ("scan", "hash"):
    sys.exit(4)
folder = Path(args[1])
if not folder.is_dir():
    sys.exit(4)
digest = folder_hash(folder)
prompt = cfg.get("prompt_hash") or PROMPT
has_md = (folder / "SKILL.md").is_file()
if args[0] == "hash":
    if not has_md:
        sys.exit(4)
    print(
        json.dumps(
            {
                "skill_sha256": digest,
                "prompt_hash": prompt,
                "version": cfg.get("version", "0.3.0"),
            }
        )
    )
    sys.exit(0)
name = folder.name
if has_md:
    match = re.search(r"^name:\s*(\S+)", (folder / "SKILL.md").read_text(), re.M)
    name = match.group(1) if match else name
spec = cfg["judge"].get(name, {})
verdict = spec.get("verdict", DEFAULT.get(name, "pass"))
if not has_md:
    verdict, spec = "incomplete", {"reason": "missing_skill_md"}
reason = spec.get("reason", "oversize" if verdict == "incomplete" else None)
findings = spec.get(
    "findings", ["stub finding for " + name] if verdict in ("block", "warn") else []
)
notes = spec.get("notes", ["stub note for " + name] if verdict == "pass" else [])
arm = {
    "verdict": verdict,
    "findings": findings,
    "notes": notes,
    "incomplete_reason": reason,
}
result = {
    "verdict": spec.get("out_verdict", verdict),
    "skill_sha256": spec.get("scan_sha", digest),
    "prompt_hash": spec.get("scan_prompt", prompt),
    "arms": spec.get("arms", {"stub": arm}),
}
print(spec["raw"] if "raw" in spec else json.dumps(result))
if spec.get("stderr"):
    print(spec["stderr"], file=sys.stderr)
sys.exit(spec.get("exit", EXIT[verdict]))
"""

UVX_STUB = r"""
import json
import os
import re
import sys
from pathlib import Path

cfg = json.loads(Path(os.environ["SKILLM_TEST_GATE"]).read_text())
args = sys.argv[1:]
with open(cfg["calls"], "a", encoding="utf-8") as record:
    record.write(json.dumps({"tool": "uvx", "exe": sys.argv[0], "args": args}) + "\n")
if "scan" not in args:
    sys.exit(0)
target = Path(args[args.index("scan") + 1])
name = target.name
if (target / "SKILL.md").is_file():
    match = re.search(r"^name:\s*(\S+)", (target / "SKILL.md").read_text(), re.M)
    name = match.group(1) if match else name
if "uvx_raw" in cfg:  # a scripted report and exit code
    print(cfg["uvx_raw"])
    sys.exit(cfg.get("uvx_exit", 0))
if cfg.get("uvx_silent"):  # exits 0 and prints no report
    sys.exit(0)
if cfg.get("uvx_broken"):  # uvx itself fails: the scanner never reports
    print("error: Failed to fetch cisco-ai-skill-scanner", file=sys.stderr)
    sys.exit(2)
if name in cfg["uvx_refuse"]:
    print(f"stub scanner: {name} refused\nMax Severity: HIGH\nTotal Findings: 1")
    sys.exit(1)
print("stub scanner: ok\nMax Severity: SAFE\nTotal Findings: 0")
"""


class Gate:
    """Configurable, recording stand-ins for `uvx` and `skilljudge` in a fake home."""

    def __init__(self, env: HomeEnv, monkeypatch: pytest.MonkeyPatch) -> None:
        self.env = env
        self.path = env.scratch / "gate.json"
        self.cfg: dict[str, Any] = {
            "calls": str(env.scratch / "calls.jsonl"),
            "uvx_refuse": ["delta"],
            "judge": {},
            "prompt_hash": None,
            "version": "0.3.0",
        }
        self.save()
        for name, body in (("uvx", UVX_STUB), ("skilljudge", JUDGE_STUB)):
            stub = env.bin_dir / name
            stub.write_text(PYTHON_LINE + body, encoding="utf-8")
            stub.chmod(0o755)
        monkeypatch.setenv("SKILLM_TEST_GATE", str(self.path))
        env.env["SKILLM_TEST_GATE"] = str(self.path)

    def save(self) -> None:
        self.path.write_text(json.dumps(self.cfg), encoding="utf-8")

    def judge(self, name: str, **spec: Any) -> None:
        self.cfg["judge"][name] = spec
        self.save()

    def uvx_passes(self, name: str) -> None:
        self.cfg["uvx_refuse"] = [n for n in self.cfg["uvx_refuse"] if n != name]
        self.save()

    def set(self, **values: Any) -> None:
        self.cfg.update(values)
        self.save()

    def calls(self, tool: str | None = None) -> list[dict[str, Any]]:
        record = Path(self.cfg["calls"])
        if not record.is_file():
            return []
        found = [json.loads(line) for line in record.read_text().splitlines()]
        return [c for c in found if tool is None or c["tool"] == tool]

    def scans(self, name: str | None = None) -> list[dict[str, Any]]:
        found = [c for c in self.calls("skilljudge") if c["args"][0] == "scan"]
        return [c for c in found if name is None or Path(c["args"][1]).name == name]

    def rule_scans(self) -> list[dict[str, Any]]:
        return [c for c in self.calls("uvx") if "scan" in c["args"]]


@pytest.fixture
def gate(spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch) -> Iterator[Gate]:
    core_errors_api.set_run_context(core_errors_api.RunContext())
    yield Gate(spec_home, monkeypatch)
    core_errors_api.set_run_context(core_errors_api.RunContext())


@pytest.fixture
def home(spec_home: HomeEnv, gate: Gate) -> HomeEnv:
    """The spec `<home>` with the gate stubs installed."""
    return spec_home


def add_lib_skill(env: HomeEnv, name: str, files: dict[str, str] | None = None) -> Path:
    """A new skill in the `lib` clone, committed."""
    lib = env.library / "lib"
    folder = write_skill(lib / name, name, f"Library skill {name}")
    for rel, text in (files or {}).items():
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_text(text, encoding="utf-8")
    commit_lib(env, f"add {name}")
    return folder


def commit_lib(env: HomeEnv, message: str) -> None:
    lib = env.library / "lib"
    _git(lib, "add", "-A")
    _git(lib, "commit", "-q", "-m", message)


def lock_entry(name: str, clone: str = "lib") -> Any | None:
    return lock_api.load_lock().skills.get(f"{clone}/{name}")


def record_of(name: str) -> Any:
    entry = lock_entry(name)
    assert entry is not None and entry.model_scan is not None
    return entry.model_scan


def vetted_of(env: HomeEnv, name: str, clone: str = "lib") -> Path:
    return env.skillm_dir / "vetted" / clone / name


def install_links(env: HomeEnv, name: str) -> list[Path]:
    return [
        env.home / ".claude" / "skills" / name,
        env.home / ".agents" / "skills" / name,
    ]


def is_installed(env: HomeEnv, name: str) -> bool:
    return all(os.path.lexists(p) for p in install_links(env, name))


def nothing_installed(env: HomeEnv, name: str) -> bool:
    return not any(os.path.lexists(p) for p in install_links(env, name))


def action_log(env: HomeEnv) -> list[dict[str, str]]:
    log_file = env.skillm_dir / "actions.jsonl"
    if not log_file.is_file():
        return []
    return [json.loads(line) for line in log_file.read_text().splitlines()]


def error_of(result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    return last_stderr_object(result.stderr)["error"]


def install(env: HomeEnv, *args: str) -> subprocess.CompletedProcess[str]:
    return env.run("install", *args, "--yes")


def inproc(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = app_api.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


# --- R46: the gate comes first ---


class TestYesGate:
    def test_without_yes_nothing_runs_and_nothing_changes(self, home, gate):
        result = home.run("install", "delta", "--from", "lib")
        assert result.returncode != 0
        assert gate.calls() == []  # neither the scanner nor skilljudge ran
        assert nothing_installed(home, "delta")
        assert not (home.skillm_dir / "lock.json").exists()
        assert not (home.skillm_dir / "vetted").exists()
        assert action_log(home) == []
        error = error_of(result)
        assert error["kind"] == "confirmation_required"
        assert (
            "ask the owner in this conversation before re-running with `--yes`" in (error["hint"])
        )
        assert "next" not in error  # a refusal never hands over the consent

    def test_the_refusal_lists_skills_sources_and_paid_scans(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        assert install(home, "epsilon").returncode == 0  # a stored pass for epsilon
        home.run("uninstall", "epsilon")
        error = error_of(home.run("install", "delta", "epsilon"))
        assert error["kind"] == "confirmation_required"
        would = error["context"]["would_change"]
        assert any("delta" in w and "lib" in w and "needs a paid" in w for w in would)
        assert any("epsilon" in w and "no paid scan" in w for w in would)
        assert error["context"]["cost"].startswith("1 of 2 skill(s) need a paid")

    def test_a_mixed_call_is_refused_whole(self, home, gate):
        result = home.run("install", "alpha", "epsilon")
        assert result.returncode == 1
        assert nothing_installed(home, "alpha")
        assert gate.calls() == []

    def test_a_stored_flag_is_listed_as_paid_unless_skilljudge_is_unchanged(self, home, gate):
        # a stored non-pass is listed as paid unless skilljudge is unchanged
        assert install(home, "epsilon").returncode == 1
        again = home.run("install", "epsilon")
        would = error_of(again)["context"]["would_change"]
        assert any("stored incomplete" in w for w in would)
        assert len(gate.scans()) == 1

    def test_dry_run_runs_no_scanner_and_writes_nothing(self, home, gate):
        for extra in ([], ["--yes"]):
            result = run_text(home, "install", "epsilon", "--dry-run", *extra)
            assert result.returncode == 0, result.stderr
            assert "would scan" in result.stdout
            assert "Would install" in result.stdout
        assert gate.calls() == []
        assert nothing_installed(home, "epsilon")
        assert not (home.skillm_dir / "lock.json").exists()
        assert not (home.skillm_dir / "vetted").exists()
        assert action_log(home) == []

    def test_a_dry_run_of_a_stored_pass_says_no_paid_scan(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        assert install(home, "epsilon").returncode == 0
        home.run("uninstall", "epsilon")
        before = len(gate.calls())
        result = home.run("install", "epsilon", "--dry-run", "--json")
        note = json.loads(result.stdout)["skills"][0]["notes"][0]
        assert "no paid scan" in note
        assert len(gate.calls()) == before

    def test_dry_run_can_check_cached_rule_scan_without_uvx(self, home, gate):
        """R4b, R32e: the hash of the scanned copy decides cache reuse without uvx."""
        gate.judge("epsilon", verdict="pass")
        assert install(home, "epsilon").returncode == 0
        tools = home.scratch / "without-uvx"
        tools.mkdir()
        for name in ("git", "skilljudge"):
            target = shutil.which(name)
            assert target is not None
            (tools / name).symlink_to(target)
        home.env["PATH"] = str(tools)
        home.env["OPENROUTER_API_KEY"] = "not-a-real-key"
        before = len(gate.calls())
        preview = home.run("install", "epsilon", "--dry-run", "--json")
        assert preview.returncode == 0, preview.stderr
        (call,) = gate.calls()[before:]
        assert call["args"][0] == "hash"
        assert call["key_set"] is False
        assert Path(call["args"][1]) == vetted_of(home, "epsilon")
        assert install(home, "epsilon").returncode == 0

    def test_scan_gate_itself_refuses_without_yes(self, home, gate):
        skill = links_api.resolve_skill("epsilon", "lib")
        assert isinstance(skill, frontmatter_api.Skill)
        for ctx in (
            core_errors_api.RunContext(),
            core_errors_api.RunContext(dry_run=True, yes=True),
        ):
            core_errors_api.set_run_context(ctx)
            outcome = scan_gate.scan_gate(skill, links_api.TargetOptions())
            assert outcome.target is None
            assert outcome.error is not None
            assert outcome.error.kind == "confirmation_required"
        assert gate.calls() == []
        assert not (home.skillm_dir / "vetted").exists()

    def test_force_still_needs_yes(self, home, gate):
        result = home.run("install", "epsilon", "--force")
        assert result.returncode == 1
        assert nothing_installed(home, "epsilon")

    def test_the_json_refusal_is_one_object(self, home, gate):
        result = home.run("install", "epsilon", "--json")
        assert result.returncode == 1
        assert result.stdout == ""
        assert error_of(result)["kind"] == "confirmation_required"

    def test_own_skills_need_no_yes(self, home, gate):
        assert home.run("install", "alpha").returncode == 0
        assert gate.calls() == []


# --- R10, R32e: the rule-based scanner ---


class TestRuleScan:
    def test_the_pinned_scanner_runs_on_the_scanned_copy(self, home, gate):
        gate.uvx_passes("delta")
        assert install(home, "delta", "--from", "lib").returncode == 0
        (call,) = gate.rule_scans()
        args = call["args"]
        assert args[:5] == [
            "--from",
            "cisco-ai-skill-scanner==2.3.2",
            "skill-scanner",
            "scan",
            args[4],
        ]
        assert args[5:] == ["--fail-on-severity", "medium", "--format", "summary"]
        folder = Path(args[4])
        library = home.library.resolve()
        assert not folder.resolve().is_relative_to(library)
        assert not folder.exists()  # the scanned copy is removed after the run

    def test_the_pin_is_one_exact_release(self):
        assert scan_rule.RULE_SCANNER_VERSION == "2.3.2"
        assert scan_rule.RULE_SCANNER_PACKAGE == "cisco-ai-skill-scanner"

    def test_a_refusal_skips_the_skill_with_the_scanners_output(self, home, gate):
        result = install(home, "delta", "--from", "lib")
        assert result.returncode == 1
        error = error_of(result)
        assert error["kind"] == "scan_blocked"
        assert "stub scanner: delta refused" in error["hint"]
        assert gate.scans() == []  # skilljudge scan never ran
        assert nothing_installed(home, "delta")
        entry = lock_entry("delta")
        assert entry is not None and entry.rule_scan is not None
        assert entry.rule_scan.passed is False
        assert entry.rule_scan.version == "2.3.2"
        assert entry.model_scan is None and entry.vetted is None

    def test_a_stored_refusal_is_reused_without_running_the_scanner(self, home, gate):
        install(home, "delta", "--from", "lib")
        again = install(home, "delta", "--from", "lib")
        assert again.returncode == 1
        assert "stub scanner: delta refused" in error_of(again)["hint"]
        assert len(gate.rule_scans()) == 1

    def test_a_stored_pass_is_reused_after_an_uninstall(self, home, gate):
        assert install(home, "epsilon").returncode == 1
        home.run("uninstall", "epsilon")
        assert install(home, "epsilon").returncode == 1
        assert len(gate.rule_scans()) == 1

    def test_a_new_pin_runs_the_scanner_again(self, home, gate, monkeypatch, capsys):
        assert inproc(capsys, "install", "epsilon", "--yes")[0] == 1
        monkeypatch.setattr(skillm, "RULE_SCANNER_VERSION", "2.3.3")
        inproc(capsys, "install", "epsilon", "--yes")
        calls = gate.rule_scans()
        assert len(calls) == 2
        assert "cisco-ai-skill-scanner==2.3.3" in calls[1]["args"]

    def test_changed_files_run_the_scanner_again(self, home, gate):
        install(home, "epsilon")
        (home.library / "lib" / "epsilon" / "more.md").write_text("more")
        commit_lib(home, "more")
        install(home, "epsilon")
        assert len(gate.rule_scans()) == 2

    def test_a_missing_uvx_fails_the_skill_and_names_the_cause(
        self, home, gate, monkeypatch, capsys
    ):
        real = tools_api.find_tool

        def find(name: str) -> str | None:
            return None if name == "uvx" else real(name)

        monkeypatch.setattr(skillm, "find_tool", find)
        code, _, err = inproc(capsys, "install", "epsilon", "--yes", "--json")
        assert code == 1
        error = json.loads(err.strip().splitlines()[-1])["error"]
        assert error["kind"] == "scan_failed"
        assert "uvx is not on PATH" in error["message"]
        assert error["retryable"] is True
        assert nothing_installed(home, "epsilon")
        assert lock_entry("epsilon") is None
        assert gate.scans() == []

    def test_a_run_that_ends_before_the_summary_is_a_retry_and_stores_nothing(self, home, gate):
        gate.set(uvx_broken=True)
        result = install(home, "delta", "--from", "lib")
        assert result.returncode == 1
        error = error_of(result)
        assert error["kind"] == "scan_failed" and error["retryable"] is True
        assert "without its summary" in error["message"]
        assert "Failed to fetch" in error["message"]
        assert nothing_installed(home, "delta")
        entry = lock_entry("delta")
        assert entry is None or entry.rule_scan is None
        gate.set(uvx_broken=False)  # the retry runs the scanner again and stores it
        assert error_of(install(home, "delta", "--from", "lib"))["kind"] == "scan_blocked"
        assert len(gate.rule_scans()) == 2
        assert lock_entry("delta").rule_scan.passed is False  # type: ignore[union-attr]

    def test_a_scanner_that_is_killed_is_a_failed_call(self, tmp_path):
        stub = tmp_path / "uvx"
        stub.write_text(PYTHON_LINE + "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n")
        stub.chmod(0o755)
        old = os.environ["PATH"]
        os.environ["PATH"] = f"{tmp_path}{os.pathsep}{old}"
        try:
            with pytest.raises(scan_rule.ScanToolError, match="killed"):
                scan_rule.run_rule_scanner(tmp_path)
        finally:
            os.environ["PATH"] = old


# --- R10b to R10e: the model scan ---


class TestModelScan:
    def test_skilljudge_scans_the_scanned_copy_with_json(self, home, gate):
        gate.uvx_passes("delta")
        home.env["OPENROUTER_API_KEY"] = "not-a-real-key"
        assert install(home, "delta", "--from", "lib").returncode == 0
        (call,) = gate.scans()
        assert call["args"][0] == "scan" and call["args"][2:] == ["--json"]
        folder = Path(call["args"][1])
        assert not folder.resolve().is_relative_to(home.library.resolve())
        assert call["key_set"] is True  # the environment reaches skilljudge
        assert not folder.exists()

    def test_the_hash_is_asked_before_the_scan_for_the_same_folder(self, home, gate):
        gate.uvx_passes("delta")
        install(home, "delta", "--from", "lib")
        calls = gate.calls("skilljudge")
        assert [c["args"][0] for c in calls] == ["hash", "scan"]
        assert calls[0]["args"][1] == calls[1]["args"][1]

    def test_the_global_endpoint_is_the_default_and_eu_is_on_request(self, home, gate):
        gate.uvx_passes("delta")
        gate.judge("delta", verdict="warn")  # a stored warn is rescanned on a new prompt
        install(home, "delta", "--from", "lib")
        assert "--base-url" not in gate.scans()[0]["args"]
        gate.set(prompt_hash="b" * 64)
        install(home, "delta", "--from", "lib", "--eu")
        args = gate.scans()[1]["args"]
        assert args[-2:] == ["--base-url", "https://eu.openrouter.ai"]

    def test_only_the_named_skill_is_scanned(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        assert install(home, "epsilon").returncode == 0
        assert [Path(c["args"][1]).name for c in gate.scans()] == ["epsilon"]
        assert gate.rule_scans() and len(gate.rule_scans()) == 1

    def test_the_verdict_is_stored_with_both_hashes_and_the_arms(self, home, gate):
        gate.judge("epsilon", verdict="pass", notes=["fine"])
        assert install(home, "epsilon").returncode == 0
        entry = lock_entry("epsilon")
        assert entry is not None and entry.model_scan is not None
        record = entry.model_scan
        assert record.verdict == "pass" and record.confirmed_at is None
        assert len(record.skill_sha256) == 64 and len(record.prompt_hash) == 64
        assert record.skilljudge_version == "0.3.0"
        assert record.arms["stub"]["notes"] == ["fine"]
        assert record.fingerprint

    def test_no_key_is_read_by_skillm(self):
        source = seam.source_text()
        for read in ("environ[", "environ.get(", "getenv("):
            assert f'{read}"OPENROUTER' not in source


# --- R10c, R10h: verdicts ---


class TestVerdicts:
    def test_a_pass_installs_a_link_to_the_vetted_copy_and_shows_notes(self, home, gate):
        gate.judge("epsilon", verdict="pass", notes=["reads only its own files"])
        result = install(home, "epsilon")
        assert result.returncode == 0, result.stderr
        assert "reads only its own files" in result.stdout
        for link in install_links(home, "epsilon"):
            assert link.is_symlink()
            assert os.path.realpath(link) == os.path.realpath(vetted_of(home, "epsilon"))

    def test_a_block_is_skipped_with_its_findings_and_stored(self, home, gate):
        result = install(home, "beta", "--from", "lib")
        assert result.returncode == 1
        error = error_of(result)
        assert error["kind"] == "scan_blocked"
        assert "stub finding for beta" in error["hint"]
        assert nothing_installed(home, "beta")
        entry = lock_entry("beta")
        assert entry is not None and entry.model_scan is not None
        assert entry.model_scan.verdict == "block"
        assert entry.vetted is None and not vetted_of(home, "beta").exists()

    def test_a_warn_waits_for_the_owner_and_shows_findings_and_the_command(self, home, gate):
        gate.judge("epsilon", verdict="warn", findings=["curl | sh in setup.md"])
        result = install(home, "epsilon")
        assert result.returncode == 1
        error = error_of(result)
        assert error["kind"] == "scan_flagged"
        assert "curl | sh in setup.md" in error["hint"]
        assert "--confirm=" in error["hint"] and "-- epsilon" in error["hint"]
        assert nothing_installed(home, "epsilon")
        assert record_of("epsilon").verdict == "warn"  # type: ignore[union-attr]

    def test_an_incomplete_waits_then_confirm_and_install_go_through(self, home, gate):
        first = install(home, "epsilon")
        assert first.returncode == 1
        assert "-- epsilon" in error_of(first)["hint"]
        assert nothing_installed(home, "epsilon")
        confirm = home.run("confirm", "epsilon", "--yes")
        assert confirm.returncode == 0, confirm.stderr
        second = install(home, "epsilon")
        assert second.returncode == 0, second.stderr
        assert is_installed(home, "epsilon")
        assert len(gate.scans()) == 1  # the stored result was reused

    def test_a_stored_flag_asks_again_without_a_new_scan(self, home, gate):
        install(home, "epsilon")
        again = install(home, "epsilon")
        assert again.returncode == 1
        assert error_of(again)["kind"] == "scan_flagged"
        assert len(gate.scans()) == 1

    def test_the_command_carries_from_for_a_shared_name(self, home, gate):
        gate.judge("beta", verdict="warn")
        result = install(home, "beta", "--from", "lib")
        hint = error_of(result)["hint"]
        assert "--yes --from=lib -- beta" in hint

    def test_the_command_repeats_the_scope_and_the_endpoint(self, home, gate):
        project = home.scratch / "proj"
        (project / ".git").mkdir(parents=True)
        result = home.run("install", "epsilon", "--project", "--eu", "--yes", cwd=project)
        hint = error_of(result)["hint"]
        assert "skillm install --project --eu --confirm=" in hint

    def test_findings_show_as_text_with_controls_escaped(self, home, gate):
        gate.judge("epsilon", verdict="warn", findings=["\x1b[31mred\x1b[0m"])
        result = install(home, "epsilon")
        assert "\x1b" not in result.stderr
        assert "\\x1b" in error_of(result)["hint"] or "\\u001b" in result.stderr

    def test_many_failures_keep_each_hint(self, home, gate):
        gate.judge("epsilon", verdict="warn")
        gate.judge("beta", verdict="warn")
        result = install(home, "epsilon", "beta", "--from", "lib")
        assert result.returncode == 1
        text = result.stderr
        assert "-- epsilon" in text
        assert "--from=lib -- beta" in text

    def test_one_failed_skill_makes_the_exit_1_but_the_others_install(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        result = install(home, "epsilon", "delta")
        assert result.returncode == 1
        assert is_installed(home, "epsilon")
        assert nothing_installed(home, "delta")


# --- R10k, D106: --confirm ---


class TestConfirmFlag:
    def test_it_confirms_a_stored_result_the_run_reuses(self, home, gate):
        assert install(home, "epsilon").returncode == 1
        second = install(home, "epsilon", "--confirm")
        assert second.returncode == 0, second.stderr
        assert is_installed(home, "epsilon")
        assert len(gate.scans()) == 1
        assert record_of("epsilon").confirmed_at  # type: ignore[union-attr]
        assert any(e["action"] == "confirm" and e["skill"] == "epsilon" for e in action_log(home))

    def test_it_never_confirms_a_fresh_result(self, home, gate):
        first = install(home, "epsilon", "--confirm")
        assert first.returncode == 1
        assert error_of(first)["kind"] == "scan_flagged"
        assert nothing_installed(home, "epsilon")
        assert len(gate.scans()) == 1
        record = record_of("epsilon")
        assert record.confirmed_at is None
        assert not any(e["action"] == "confirm" for e in action_log(home))
        # the second run reuses the stored result, so now the flag confirms it
        assert install(home, "epsilon", "--confirm").returncode == 0
        assert len(gate.scans()) == 1

    def test_it_never_confirms_a_block(self, home, gate):
        install(home, "beta", "--from", "lib")
        again = install(home, "beta", "--from", "lib", "--confirm")
        assert again.returncode == 1
        assert error_of(again)["kind"] == "scan_blocked"
        assert nothing_installed(home, "beta")
        assert record_of("beta").confirmed_at is None  # type: ignore[union-attr]

    def test_it_confirms_nothing_on_a_pass(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        assert install(home, "epsilon", "--confirm").returncode == 0
        assert record_of("epsilon").confirmed_at is None  # type: ignore[union-attr]

    def test_a_changed_prompt_drops_the_confirmation(self, home, gate):
        gate.judge("epsilon", verdict="warn")
        install(home, "epsilon")
        home.run("confirm", "epsilon", "--yes")
        assert install(home, "epsilon").returncode == 0
        home.run("uninstall", "epsilon")
        gate.set(prompt_hash="c" * 64)
        again = install(home, "epsilon")
        assert again.returncode == 1  # rescanned: a new warn needs a new confirmation
        assert len(gate.scans()) == 2
        assert record_of("epsilon").confirmed_at is None  # type: ignore[union-attr]


# --- R10i: a failed call is no verdict ---


def _raw(text: str) -> dict[str, Any]:
    return {"raw": text, "exit": 0}


FAILURES = {
    "exit_mismatch": ({"verdict": "pass", "exit": 1}, "disagrees"),
    "transport": ({"verdict": "incomplete", "reason": "transport"}, "transport"),
    "rate_limited": (
        {"verdict": "incomplete", "reason": "rate_limited"},
        "rate_limited",
    ),
    "invalid_output": (
        {"verdict": "incomplete", "reason": "invalid_output"},
        "invalid_output",
    ),
    "no_reason": ({"verdict": "incomplete", "reason": None}, "no reason"),
    "exit_4": ({"raw": "", "exit": 4, "stderr": "no credit"}, "no credit"),
    "not_json": (_raw("oops"), "JSON"),
    "duplicate_keys": (_raw('{"verdict": "pass", "verdict": "block"}'), "JSON"),
    "list": (_raw("[1]"), "JSON object"),
    "other_sha": ({"scan_sha": "0" * 64}, "other files"),
    "other_prompt": ({"scan_prompt": "0" * 64}, "prompt"),
    "no_arms": ({"arms": {}}, "arms"),
    "empty_arm": ({"arms": {"haiku3": {}}}, "verdict"),
    "arm_without_verdict": (
        {"arms": {"a": {"findings": [], "notes": [], "incomplete_reason": None}}},
        "verdict",
    ),
    "arm_verdict_unknown": (
        {"arms": {"a": {"verdict": "ok", "findings": [], "notes": []}}},
        "verdict",
    ),
    "pass_over_a_block_arm": (
        {
            "verdict": "pass",
            "arms": {
                "a": {"verdict": "block", "findings": ["x"], "notes": []},
                "b": {"verdict": "pass", "findings": [], "notes": []},
            },
        },
        "worst",
    ),
    "deep_json": (_raw("[" * 300000), "JSON"),
    "deep_findings": (
        {
            "arms": {
                "a": {
                    "verdict": "pass",
                    "findings": [json.loads("[" * 40 + "]" * 40)],
                    "notes": [],
                }
            }
        },
        "deeply",
    ),
    "bad_arm": ({"arms": {"a": {"verdict": "pass", "findings": "x"}}}, "findings"),
    "unknown_verdict": ({"out_verdict": "maybe", "exit": 0}, "disagrees"),
    "huge": (_raw('{"pad": "' + "x" * (1024 * 1024 + 10) + '"}'), "output limit"),
}


class TestFailedCalls:
    @pytest.mark.parametrize("case", sorted(FAILURES))
    def test_the_skill_fails_with_a_retry_and_nothing_is_stored(self, home, gate, case):
        spec, needle = FAILURES[case]
        gate.judge("epsilon", **spec)
        result = install(home, "epsilon")
        assert result.returncode == 1
        error = error_of(result)
        assert error["kind"] == "scan_failed"
        assert error["retryable"] is True
        assert needle in error["message"]
        assert "retry" in error["message"]
        assert "--confirm" not in result.stderr  # no confirm command is printed
        assert nothing_installed(home, "epsilon")
        entry = lock_entry("epsilon")
        assert entry is None or entry.model_scan is None
        assert not vetted_of(home, "epsilon").exists()

    def test_a_retry_after_the_failure_goes_through(self, home, gate):
        gate.judge("epsilon", verdict="incomplete", reason="transport")
        assert install(home, "epsilon").returncode == 1
        gate.judge("epsilon", verdict="pass")
        assert install(home, "epsilon").returncode == 0
        assert len(gate.rule_scans()) == 1  # the rule result was kept

    def test_a_missing_skilljudge_fails_the_skill_and_stores_nothing(self, home, gate):
        (home.bin_dir / "skilljudge").unlink()
        real = shutil.which("skilljudge")
        env_path = home.env["PATH"]
        if real:  # a real one further down PATH must not be found
            home.env["PATH"] = os.pathsep.join(
                p for p in env_path.split(os.pathsep) if Path(p) != Path(real).parent
            )
        result = install(home, "epsilon")
        assert result.returncode == 1
        error = error_of(result)
        assert error["kind"] == "scan_failed" and "skilljudge" in error["message"]
        assert nothing_installed(home, "epsilon")
        assert not (home.skillm_dir / "lock.json").exists()

    def test_a_failed_model_call_after_a_stored_result_keeps_the_old_result(self, home, gate):
        gate.judge("epsilon", verdict="warn")
        install(home, "epsilon")
        gate.set(prompt_hash="d" * 64)  # forces a rescan
        gate.judge("epsilon", verdict="incomplete", reason="transport")
        assert install(home, "epsilon").returncode == 1
        assert record_of("epsilon").verdict == "warn"  # type: ignore[union-attr]


class TestParseModelOutput:
    EXPECTED = scan_rule.SkillHash("a" * 64, "b" * 64, "0.3.0")

    @staticmethod
    def _arm(verdict: str = "pass", **over: Any) -> dict[str, Any]:
        arm = {
            "verdict": verdict,
            "findings": [],
            "notes": [],
            "incomplete_reason": None,
        }
        return {**arm, **over}

    def _ok(self, verdict: str = "pass", **over: Any) -> str:
        data = {
            "verdict": verdict,
            "skill_sha256": "a" * 64,
            "prompt_hash": "b" * 64,
            "arms": {"x": self._arm(verdict)},
        }
        return json.dumps({**data, **over})

    def test_each_exit_code_has_one_verdict(self):
        for code, verdict in scan_rule.MODEL_EXIT_VERDICTS.items():
            arms = {"x": self._arm(verdict)}
            if verdict == "incomplete":
                arms["x"]["incomplete_reason"] = "refusal"
            got = scan_rule.parse_model_output(self._ok(verdict, arms=arms), code, self.EXPECTED)
            assert got[0] == verdict

    @pytest.mark.parametrize("code", [4, 5, 127, -9])
    def test_other_exit_codes_fail(self, code):
        with pytest.raises(scan_rule.ScanToolError):
            scan_rule.parse_model_output(self._ok(), code, self.EXPECTED)

    def test_the_arms_are_reduced_to_the_three_fields(self):
        arms = {"x": self._arm(findings=["f"], extra=1)}
        _, kept = scan_rule.parse_model_output(self._ok(arms=arms), 0, self.EXPECTED)
        assert kept == {"x": {"findings": ["f"], "notes": [], "incomplete_reason": None}}

    def test_a_refusal_and_a_gap_are_storable_incompletes(self):
        for reason in ("refusal", "oversize", "unreadable", "missing_skill_md"):
            arms = {"x": self._arm("incomplete", incomplete_reason=reason)}
            scan_rule.parse_model_output(self._ok("incomplete", arms=arms), 3, self.EXPECTED)


# --- R10f: links in the scanned copy ---


def add_linked_skill(env: HomeEnv, name: str = "eta") -> Path:
    folder = write_skill(env.library / "lib" / name, name, f"Library skill {name}")
    os.symlink("../../../../../outside.txt", folder / "outside.md")
    commit_lib(env, f"add {name}")
    return folder


class TestLinkRule:
    @pytest.mark.parametrize("verdict", ["pass", "warn"])
    def test_a_link_forces_incomplete_whatever_the_judge_says(self, home, gate, verdict):
        add_linked_skill(home)
        gate.uvx_passes("eta")
        gate.judge("eta", verdict=verdict)
        result = install(home, "eta")
        assert result.returncode == 1
        assert error_of(result)["kind"] == "scan_flagged"
        assert nothing_installed(home, "eta")
        record = record_of("eta")
        assert record.verdict == "incomplete"
        assert "symlink_outside" in record.incomplete_reasons
        assert any("outside.md" in str(f) for f in record.findings)

    def test_a_refusal_keeps_its_own_reason_next_to_the_link(self, home, gate):
        add_linked_skill(home)
        gate.judge("eta", verdict="incomplete", reason="refusal")
        install(home, "eta")
        record = record_of("eta")
        assert sorted(record.incomplete_reasons) == ["refusal", "symlink_outside"]

    def test_an_attack_the_judge_found_stays_a_block(self, home, gate):
        add_linked_skill(home)
        gate.judge("eta", verdict="block")
        result = install(home, "eta")
        assert error_of(result)["kind"] == "scan_blocked"
        assert record_of("eta").verdict == "block"  # type: ignore[union-attr]

    def test_after_the_owner_confirms_the_vetted_copy_has_no_link(self, home, gate):
        add_linked_skill(home)
        gate.judge("eta", verdict="pass")
        install(home, "eta")
        assert home.run("confirm", "eta", "--yes").returncode == 0
        result = install(home, "eta")
        assert result.returncode == 0, result.stderr
        vetted = vetted_of(home, "eta")
        assert (vetted / "SKILL.md").is_file()
        assert not (vetted / "outside.md").exists()
        assert not os.path.lexists(vetted / "outside.md")
        assert "outside.md" in result.stdout  # the left-out link is named

    def test_a_stored_pass_is_not_reused_for_a_copy_that_lost_links(self, home, gate):
        add_linked_skill(home)
        gate.judge("eta", verdict="pass")
        install(home, "eta")
        gate.judge("eta", verdict="pass")
        again = install(home, "eta", "--confirm")  # reuses the stored incomplete
        assert again.returncode == 0
        assert len(gate.scans()) == 1

    def test_a_link_inside_the_skill_becomes_a_copy_and_is_not_forced(self, home, gate):
        folder = write_skill(home.library / "lib" / "theta", "theta", "d")
        (folder / "data.md").write_text("data")
        os.symlink("data.md", folder / "ref.md")
        commit_lib(home, "theta")
        gate.judge("theta", verdict="pass")
        result = install(home, "theta")
        assert result.returncode == 0, result.stderr
        assert (vetted_of(home, "theta") / "ref.md").read_text() == "data"
        assert not (vetted_of(home, "theta") / "ref.md").is_symlink()

    def test_apply_link_rule_leaves_a_clean_copy_alone(self, tmp_path):
        arms = {"x": {"findings": [], "notes": [], "incomplete_reason": None}}
        copy = snapshot_api.ScannedCopy(tmp_path, tmp_path, None)
        assert scan_gate.apply_link_rule("pass", arms, copy) == ("pass", arms)
        copy.links.append(("a", "../b"))
        verdict, forced = scan_gate.apply_link_rule("pass", arms, copy)
        assert verdict == "incomplete" and len(forced) == 2


# --- R32c, R32e: reuse ---


class TestReuse:
    def test_a_stored_pass_survives_an_uninstall_and_a_new_install(self, home, gate):
        gate.uvx_passes("delta")
        install(home, "delta", "--from", "lib")
        home.run("uninstall", "delta")
        again = install(home, "delta", "--from", "lib")
        assert again.returncode == 0
        assert len(gate.scans()) == 1 and len(gate.rule_scans()) == 1
        assert is_installed(home, "delta")

    def test_a_stored_pass_survives_a_new_prompt_or_version(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        install(home, "epsilon")
        home.run("uninstall", "epsilon")
        gate.set(prompt_hash="e" * 64, version="0.4.0")
        assert install(home, "epsilon").returncode == 0
        assert len(gate.scans()) == 1

    def test_a_stored_warn_is_scanned_again_on_a_new_prompt(self, home, gate):
        gate.judge("epsilon", verdict="warn")
        install(home, "epsilon")
        gate.set(prompt_hash="f" * 64)
        install(home, "epsilon")
        assert len(gate.scans()) == 2

    def test_a_stored_flag_is_scanned_again_on_a_new_version(self, home, gate):
        install(home, "epsilon")
        gate.set(version="0.4.0")
        install(home, "epsilon")
        assert len(gate.scans()) == 2

    def test_changed_files_are_scanned_again_even_after_a_pass(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        install(home, "epsilon")
        (home.library / "lib" / "epsilon" / "more.md").write_text("more")
        commit_lib(home, "more")
        install(home, "epsilon")
        assert len(gate.scans()) == 2

    def test_a_scan_of_one_skill_is_not_reused_for_another(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        gate.uvx_passes("delta")
        install(home, "epsilon")
        install(home, "delta", "--from", "lib")
        assert len(gate.scans()) == 2


# --- R35, R7: the vetted copy ---


class TestVettedCopy:
    def test_the_vetted_copy_is_read_only_recorded_and_hash_checked(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        install(home, "epsilon")
        vetted = vetted_of(home, "epsilon")
        entry = lock_entry("epsilon")
        assert entry is not None and entry.vetted is not None
        assert entry.vetted.sha256 == copies_api.hash_folder(vetted, require_read_only=True)
        assert vetted_api.check_vetted_copy(vetted, entry.vetted.sha256) == "ok"
        assert entry.vetted.skill_sha256 == entry.model_scan.skill_sha256  # type: ignore[union-attr]
        assert entry.vetted.commit == entry.model_scan.commit  # type: ignore[union-attr]
        assert not os.access(vetted / "SKILL.md", os.W_OK) or os.geteuid() == 0

    def test_a_change_in_the_clone_does_not_reach_the_installed_files(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        install(home, "epsilon")
        before = (home.home / ".agents" / "skills" / "epsilon" / "SKILL.md").read_text()
        (home.library / "lib" / "epsilon" / "SKILL.md").write_text("hostile")
        after = (home.home / ".agents" / "skills" / "epsilon" / "SKILL.md").read_text()
        assert after == before
        assert "hostile" not in after

    def test_installing_again_is_harmless(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        install(home, "epsilon")
        again = home.run("install", "epsilon", "--yes", "--json")
        assert again.returncode == 0
        statuses = [
            link["status"] for s in json.loads(again.stdout)["skills"] for link in s["links"]
        ]
        assert statuses == ["already_installed"] * 2

    def test_force_skips_both_scans_but_still_makes_a_vetted_copy(self, home, gate):
        result = install(home, "delta", "--from", "lib", "--force")
        assert result.returncode == 0, result.stderr
        assert gate.calls() == []
        link = home.home / ".agents" / "skills" / "delta"
        assert os.path.realpath(link) == os.path.realpath(vetted_of(home, "delta"))
        entry = lock_entry("delta")
        assert entry is not None and entry.vetted is not None
        assert entry.model_scan is None and entry.rule_scan is None

    def test_an_own_skill_gets_no_vetted_copy(self, home, gate):
        install(home, "alpha")
        assert not (home.skillm_dir / "vetted").exists()
        assert not (home.skillm_dir / "lock.json").exists()

    def test_the_action_log_has_the_install_and_the_vetted_copy(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        install(home, "epsilon")
        actions = [(e["action"], e["skill"]) for e in action_log(home)]
        assert ("vetted_publish", "epsilon") in actions
        assert actions.count(("install", "epsilon")) == 2
        publish = next(e for e in action_log(home) if e["action"] == "vetted_publish")
        assert publish["target"] == str(vetted_of(home, "epsilon"))

    def test_a_scanner_that_changes_the_copy_fails_the_skill_item(self, home, gate):
        # the vetted copy is checked against the hash taken when the copy was built
        gate.judge("epsilon", verdict="pass")
        real = vetted_api.make_vetted_copy

        def tampered(source, clone, skill, expected_hash=None):
            return real(source, clone, skill, "0" * 64)

        old = vetted_api.make_vetted_copy
        skillm.make_vetted_copy = tampered
        try:
            code = app_api.main(["install", "epsilon", "--yes"])
        finally:
            skillm.make_vetted_copy = old
        assert code == 1
        assert nothing_installed(home, "epsilon")
        assert not vetted_of(home, "epsilon").exists()


# --- confirm (R10j, R46) ---


class TestConfirmCommand:
    def flagged(self, home, gate, name="epsilon", verdict="warn"):
        gate.judge(name, verdict=verdict)
        install(home, name)

    def test_it_needs_yes(self, home, gate):
        self.flagged(home, gate)
        result = home.run("confirm", "epsilon")
        assert result.returncode == 1
        error = error_of(result)
        assert error["kind"] == "confirmation_required"
        assert "ask the owner in this conversation" in error["hint"]
        assert record_of("epsilon").confirmed_at is None  # type: ignore[union-attr]

    def test_dry_run_changes_nothing(self, home, gate):
        self.flagged(home, gate)
        result = run_text(home, "confirm", "epsilon", "--dry-run", "--yes")
        assert result.returncode == 0
        assert "would confirm" in result.stdout
        assert record_of("epsilon").confirmed_at is None  # type: ignore[union-attr]

    def test_it_stores_the_confirmation_and_logs_it(self, home, gate):
        self.flagged(home, gate)
        result = home.run("confirm", "epsilon", "--yes", "--json")
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        assert data["changed"] is True and data["verdict"] == "warn"
        record = record_of("epsilon")
        assert record.confirmed_at == data["confirmed_at"]
        assert [e["action"] for e in action_log(home)].count("confirm") == 1
        assert nothing_installed(home, "epsilon")  # confirming installs nothing

    def test_confirming_twice_changes_nothing_the_second_time(self, home, gate):
        self.flagged(home, gate)
        home.run("confirm", "epsilon", "--yes")
        again = home.run("confirm", "epsilon", "--yes", "--json")
        assert again.returncode == 0
        assert json.loads(again.stdout)["changed"] is False
        assert [e["action"] for e in action_log(home)].count("confirm") == 1

    def test_a_gap_incomplete_can_be_confirmed(self, home, gate):
        install(home, "epsilon")
        assert home.run("confirm", "epsilon", "--yes").returncode == 0

    def test_a_skill_never_scanned_is_refused(self, home, gate):
        result = home.run("confirm", "epsilon", "--yes")
        assert result.returncode == 1
        assert error_of(result)["kind"] == "precondition_failed"
        assert gate.calls() == []

    def test_a_pass_is_refused(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        install(home, "epsilon")
        result = home.run("confirm", "epsilon", "--yes")
        assert error_of(result)["kind"] == "precondition_failed"
        assert record_of("epsilon").confirmed_at is None  # type: ignore[union-attr]

    def test_a_block_cannot_be_confirmed(self, home, gate):
        install(home, "beta", "--from", "lib")
        result = home.run("confirm", "beta", "--from", "lib", "--yes")
        assert result.returncode == 1
        assert error_of(result)["kind"] == "precondition_failed"
        assert record_of("beta").confirmed_at is None  # type: ignore[union-attr]

    def test_an_own_skill_has_nothing_to_confirm(self, home, gate):
        result = home.run("confirm", "alpha", "--yes")
        assert error_of(result)["kind"] == "precondition_failed"

    def test_an_unknown_name_is_not_found(self, home, gate):
        result = home.run("confirm", "no-such-skill-xyz", "--yes")
        assert result.returncode == 1
        assert error_of(result)["kind"] == "not_found"

    def test_a_shared_name_needs_from(self, home, gate):
        gate.judge("beta", verdict="warn")
        install(home, "beta", "--from", "lib")
        refused = home.run("confirm", "beta", "--yes")
        assert refused.returncode == 1
        assert error_of(refused)["kind"] == "conflict"
        assert home.run("confirm", "beta", "--from", "lib", "--yes").returncode == 0

    def test_it_runs_no_scanner(self, home, gate):
        self.flagged(home, gate)
        before = len(gate.calls())
        home.run("confirm", "epsilon", "--yes")
        assert len(gate.calls()) == before

    def test_a_new_scan_result_replaces_the_confirmation(self, home, gate):
        self.flagged(home, gate)
        home.run("confirm", "epsilon", "--yes")
        (home.library / "lib" / "epsilon" / "more.md").write_text("more")
        commit_lib(home, "more")
        again = install(home, "epsilon")
        assert again.returncode == 1  # rescanned: a new warn needs a new confirmation
        assert record_of("epsilon").confirmed_at is None  # type: ignore[union-attr]


# --- R9a: uninstall drops the vetted copy ---


def _pass(home, gate, name="epsilon"):
    gate.judge(name, verdict="pass")
    assert install(home, name).returncode == 0


def _project(home) -> Path:
    project = home.scratch / "proj"
    (project / ".git").mkdir(parents=True, exist_ok=True)
    return project


class TestUninstallDropsVettedCopy:
    def test_the_last_link_gone_drops_the_copy_and_keeps_the_results(self, home, gate):
        _pass(home, gate)
        result = home.run("uninstall", "epsilon")
        assert result.returncode == 0
        assert "dropped the vetted copy of epsilon" in result.stdout
        assert not vetted_of(home, "epsilon").exists()
        entry = lock_entry("epsilon")
        assert entry is not None and entry.vetted is None
        assert entry.model_scan is not None and entry.rule_scan is not None
        assert ("vetted_drop", "epsilon") in [(e["action"], e["skill"]) for e in action_log(home)]

    def test_a_project_link_keeps_the_copy(self, home, gate):
        project = _project(home)
        gate.judge("epsilon", verdict="pass")
        assert home.run("install", "epsilon", "--yes", cwd=project).returncode == 0
        assert home.run("install", "epsilon", "--project", "--yes", cwd=project).returncode == 0
        home.run("uninstall", "epsilon", cwd=project)
        assert vetted_of(home, "epsilon").is_dir()
        assert lock_entry("epsilon").vetted is not None  # type: ignore[union-attr]
        home.run("uninstall", "--project", "epsilon", cwd=project)
        assert not vetted_of(home, "epsilon").exists()

    def test_a_global_link_keeps_the_copy_when_the_project_one_goes(self, home, gate):
        project = _project(home)
        gate.judge("epsilon", verdict="pass")
        home.run("install", "epsilon", "--yes", cwd=project)
        home.run("install", "epsilon", "--project", "--yes", cwd=project)
        home.run("uninstall", "--project", "epsilon", cwd=project)
        assert vetted_of(home, "epsilon").is_dir()

    def test_an_agent_folder_link_keeps_the_copy(self, home, gate):
        gate.judge("epsilon", verdict="pass")
        install(home, "epsilon", "--agent", "cursor")
        home.run("uninstall", "epsilon")
        assert vetted_of(home, "epsilon").is_dir()
        assert (home.home / ".cursor" / "skills" / "epsilon").is_symlink()
        home.run("uninstall", "--agent", "cursor", "epsilon")
        assert not vetted_of(home, "epsilon").exists()

    def test_a_shelf_link_keeps_the_copy(self, home, gate):
        _pass(home, gate)
        shelf = home.skillm_dir / "shelf"
        shelf.mkdir(parents=True)
        (shelf / "epsilon").symlink_to(vetted_of(home, "epsilon"))
        home.run("uninstall", "epsilon")
        assert vetted_of(home, "epsilon").is_dir()
        assert lock_entry("epsilon").vetted is not None  # type: ignore[union-attr]

    def test_dry_run_drops_nothing(self, home, gate):
        _pass(home, gate)
        home.run("uninstall", "epsilon", "--dry-run")
        assert vetted_of(home, "epsilon").is_dir()
        assert is_installed(home, "epsilon")

    def test_a_new_install_after_the_drop_needs_no_new_scan(self, home, gate):
        _pass(home, gate)
        home.run("uninstall", "epsilon")
        assert install(home, "epsilon").returncode == 0
        assert vetted_of(home, "epsilon").is_dir()
        assert len(gate.scans()) == 1

    def test_uninstalling_an_own_skill_touches_no_vetted_copy(self, home, gate):
        _pass(home, gate)
        install(home, "alpha")
        home.run("uninstall", "alpha")
        assert vetted_of(home, "epsilon").is_dir()

    def test_a_broken_lock_file_does_not_stop_an_own_uninstall(self, home, gate):
        install(home, "alpha")
        home.skillm_dir.mkdir(parents=True, exist_ok=True)
        (home.skillm_dir / "lock.json").write_text("{not json")
        result = home.run("uninstall", "alpha")
        assert result.returncode == 0
        assert nothing_installed(home, "alpha")
        assert (home.skillm_dir / "lock.json").read_text() == "{not json"


# --- Stub alignment, constants ---


class TestConftestStub:
    def test_skilljudge_stub_reports_missing_skill_md_like_the_real_tool(self, spec_home, tmp_path):
        folder = tmp_path / "empty"
        folder.mkdir()
        (folder / "notes.txt").write_text("x")
        result = subprocess.run(
            ["skilljudge", "scan", str(folder), "--json"],
            env=spec_home.env,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 3
        data = json.loads(result.stdout)
        assert data["verdict"] == "incomplete"
        assert data["arms"]["stub"]["incomplete_reason"] == "missing_skill_md"


class TestOldPrototypeIsGone:
    def test_no_prototype_scan_code_remains(self):
        source = seam.source_text()
        for dead in ("run_security_scan", "SCANNER_PKG", "SCANNER_BIN"):
            assert dead not in source

    def test_force_stays_on_install_only(self, spec_home, monkeypatch, capsys):
        def install(*, force, **kwargs):
            assert force is True
            return 0

        monkeypatch.setattr(skillm, "cmd_install", install)
        assert app_api.main(["install", "--force", "x"]) == 0
        assert app_api.main(["confirm", "--force", "x", "--json"]) == 2
        error = json.loads(capsys.readouterr().err)["error"]
        assert error["kind"] == "invalid_input"
        assert "--force" in error["message"]
