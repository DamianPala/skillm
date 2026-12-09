"""R5a and R4c: mutation outcomes and R46 confirmation in structured CLI results."""

import json

import pytest
import send2trash

from conftest import write_skill
from skillm import app as app_module
from skillm.commands import actions
from skillm.core import errors as errors_module
from skillm.core.errors import COMMAND_META
from test_apply_update import (
    IN,
    LI,
    apply_args,
    decisions,
    install_delta,
    real_folder,
    run_update,
    skill_text,
    snapshot,
)
from test_cli_standard import conforms, last_stderr_object
from test_scan_gate import install_links, vetted_of

pytest_plugins = ("test_apply_update",)


def result(call):
    assert call.returncode == 0, call.stderr
    return json.loads(call.stdout)


def assert_real(data, *, changed):
    assert data["changed"] is changed
    assert "targets" not in data
    assert "requires_confirmation" not in data


def assert_preview(data, targets, *, gated=False):
    assert data["changed"] is False
    assert data["targets"] == targets
    assert data["requires_confirmation"] is gated


def refused_targets(call):
    assert call.returncode == 1, call.stderr
    error = last_stderr_object(call.stderr)["error"]
    assert error["kind"] == "confirmation_required"
    return error["context"]["would_change"]


def test_every_conforming_mutation_requires_changed():
    """D7, R5a: a new state-changing registry entry must declare its outcome."""
    for name, meta in COMMAND_META.items():
        if meta.effects == "read_only" or not meta.conforming:
            continue
        assert meta.output is not None, name
        required = meta.output["required"]
        props = meta.output["properties"]
        assert isinstance(required, list) and isinstance(props, dict), name
        assert "changed" in required, name
        assert props["changed"]["type"] == "boolean", name
        assert props["targets"]["type"] == "array", name
        assert props["requires_confirmation"]["type"] == "boolean", name
        assert "targets" not in required, name
        assert "requires_confirmation" not in required, name


@pytest.mark.parametrize("command", ["install", "uninstall"])
def test_own_links_report_a_transition_and_then_a_noop(spec_home, command):
    """R5a, R4c: target paths match the links changed by install and uninstall."""
    if command == "uninstall":
        assert spec_home.run("install", "alpha").returncode == 0
    args = (command, "alpha", "--json")
    preview = result(spec_home.run(*args, "--dry-run"))
    actual = result(spec_home.run(*args))
    targets = [link["path"] for link in actual["skills"][0]["links"]]
    assert_preview(preview, targets)
    assert_real(actual, changed=True)
    assert_preview(result(spec_home.run(*args, "--dry-run")), [])
    assert_real(result(spec_home.run(*args)), changed=False)
    conforms(preview, COMMAND_META[command].output)


@pytest.mark.parametrize(
    "command",
    [("install", "epsilon"), ("shelve", "epsilon", "--shelf", "web")],
    ids=["install", "shelve"],
)
def test_library_preview_names_what_the_confirmation_gate_lists(home, gate, command):
    """R3c, R4c, R5a, R46: --yes has no effect in a preview."""
    gate.judge("epsilon", verdict="pass")
    args = (*command, "--json")
    refusal = refused_targets(home.run(*args))
    preview = result(home.run(*args, "--dry-run"))
    assert preview == result(home.run(*args, "--dry-run", "--yes"))
    assert preview["changed"] is False
    assert preview["requires_confirmation"] is True
    assert preview["targets"][: len(refusal)] == refusal
    assert_real(result(home.run(*args, "--yes")), changed=True)
    before = snapshot(home)
    assert_real(result(home.run(*args, "--yes")), changed=False)
    assert snapshot(home) == before


def test_a_flagged_install_reports_its_stored_scan_result(home, gate):
    """R5a, R10k: a refusal that stored a new scan result still changed state."""
    gate.judge("epsilon", verdict="warn")
    for changed in (True, False):
        call = home.run("install", "epsilon", "--yes", "--json")
        assert call.returncode == 1
        assert last_stderr_object(call.stderr)["error"]["kind"] == "scan_flagged"
        assert_real(json.loads(call.stdout), changed=changed)


def test_a_repeat_install_republishes_a_damaged_vetted_copy(home, gate):
    """R32a, R35, R5a: a vetted copy that no longer matches its record is made again."""
    gate.judge("epsilon", verdict="pass")
    assert home.run("install", "epsilon", "--yes").returncode == 0
    skill_md = vetted_of(home, "epsilon") / "SKILL.md"
    original = skill_md.read_text()
    skill_md.chmod(0o644)
    skill_md.write_text(original + "\nchanged on disk\n")
    assert_real(result(home.run("install", "epsilon", "--yes", "--json")), changed=True)
    assert skill_md.read_text() == original


def test_a_new_scan_result_for_the_same_files_is_a_change(home, gate):
    """R5a, R32c: a fresh stored model scan changes state even when the files are equal."""
    gate.judge("epsilon", verdict="pass")
    assert home.run("install", "epsilon", "--yes").returncode == 0
    lock = home.skillm_dir / "lock.json"
    data = json.loads(lock.read_text())
    del data["skills"]["lib/epsilon"]["model_scan"]
    lock.write_text(json.dumps(data))
    scans = len(gate.scans())
    assert_real(result(home.run("install", "epsilon", "--yes", "--json")), changed=True)
    assert len(gate.scans()) == scans + 1


def test_a_shelf_conflict_after_a_publish_still_reports_the_change(home, gate):
    """R11d, R5a: the vetted copy made before the refusal counts as a change."""
    gate.judge("epsilon", verdict="pass")
    assert home.run("shelve", "epsilon", "--shelf", "web", "--yes").returncode == 0
    state = home.skillm_dir / "shelves.json"
    data = json.loads(state.read_text())
    data["entries"]["epsilon"]["folder"] = str(home.sources / "elsewhere" / "epsilon")
    state.write_text(json.dumps(data))
    (vetted_of(home, "epsilon") / "SKILL.md").chmod(0o644)  # the gate makes it again
    call = home.run("install", "epsilon", "--yes", "--json")
    assert call.returncode == 1
    assert last_stderr_object(call.stderr)["error"]["kind"] == "conflict"
    assert_real(json.loads(call.stdout), changed=True)


def test_shelve_reports_a_noop_and_unshelve_reports_removal(spec_home):
    """R4c, R5a: unshelve of an absent entry retains its not-found result."""
    shelve = ("shelve", "alpha", "--shelf", "web", "--json")
    preview = result(spec_home.run(*shelve, "--dry-run"))
    actual = result(spec_home.run(*shelve))
    assert_preview(preview, ["alpha (shelf-web)", actual["shelf_link"]["path"]])
    assert_real(actual, changed=True)
    assert_preview(result(spec_home.run(*shelve, "--dry-run")), [])
    assert_real(result(spec_home.run(*shelve)), changed=False)
    unshelve = ("unshelve", "alpha", "--json")
    preview = result(spec_home.run(*unshelve, "--dry-run"))
    actual = result(spec_home.run(*unshelve))
    assert_preview(preview, ["alpha (shelf-web)", actual["uninstalled"][0]["path"]])
    assert_real(actual, changed=True)
    for flags in ((), ("--dry-run",)):
        error = spec_home.run(*unshelve, *flags)
        assert error.returncode == 1
        assert last_stderr_object(error.stderr)["error"]["kind"] == "not_found"


def test_confirm_preview_and_repeated_confirmation(home, gate):
    """R3c, R4c, R5a, R46: a stored result can be confirmed once."""
    gate.judge("epsilon", verdict="warn")
    assert home.run("install", "epsilon", "--yes").returncode == 1
    args = ("confirm", "epsilon", "--json")
    targets = refused_targets(home.run(*args))
    assert_preview(result(home.run(*args, "--dry-run")), targets, gated=True)
    assert_real(result(home.run(*args, "--yes")), changed=True)
    assert_preview(result(home.run(*args, "--dry-run")), [])
    assert_real(result(home.run(*args)), changed=False)


def test_apply_preview_and_noop_after_execution(home, gate):
    """R27, R3c, R4c, R5a, R46: --go supplies the mutation being previewed."""
    gate.uvx_passes("delta")
    skills = {"delta": {"decision": IN}}
    args = ("--go", "--json")
    refusal = refused_targets(apply_args(home, skills, *args))
    preview = result(apply_args(home, skills, *args, "--dry-run"))
    plan_targets = [f"delta: {item['text']}" for item in preview["plan"][0]["changes"]]
    assert_preview(preview, [*refusal, *plan_targets], gated=True)
    assert_preview(result(apply_args(home, skills, "--json", "--dry-run")), [])
    assert_real(result(apply_args(home, skills, *args, "--yes")), changed=True)
    assert_preview(result(apply_args(home, skills, *args, "--dry-run")), [])
    assert_real(result(apply_args(home, skills, *args)), changed=False)


def test_apply_preview_keeps_targets_for_other_decisions(home):
    """R4b, R27: a local refusal does not suppress the rest of the preview."""
    (home.skillm_dir / "lock.json").write_text("{")
    skills = {"epsilon": {"decision": IN}, "alpha": {"decision": IN}}
    before = snapshot(home)
    call = apply_args(home, skills, "--go", "--yes", "--json", "--dry-run")
    assert call.returncode == 1
    preview = json.loads(call.stdout)
    assert preview["failed"] == 1
    items = {item["skill"]: item for item in preview["plan"]}
    assert_preview(preview, [f"alpha: {c['text']}" for c in items["alpha"]["changes"]], gated=True)
    assert any(note.startswith("--go will refuse this:") for note in items["epsilon"]["notes"])
    assert snapshot(home) == before
    actual = apply_args(home, skills, "--go", "--yes", "--json")
    assert actual.returncode == call.returncode
    assert last_stderr_object(actual.stderr) == last_stderr_object(call.stderr)
    results = {item["skill"]: item for item in json.loads(actual.stdout)["results"]}
    assert results["alpha"]["ok"] and not results["epsilon"]["ok"]


@pytest.mark.parametrize("where", ["install_folder", "leftover"])
def test_apply_reports_a_new_rescue_when_trash_fails(own, where, monkeypatch, capsys):
    """R27b, R5a: the rescue survives a failed removal, including on retries."""
    if where == "leftover":
        folder = write_skill(own.home / ".codex" / "skills" / "solo", "solo", "Old solo")
    else:
        folder = real_folder(own, "solo")

    def fail(_path: str) -> None:
        raise OSError("trash is unavailable")

    monkeypatch.setattr(send2trash, "send2trash", fail)
    path = decisions(own, {"solo": {"decision": LI}})
    errors_module.set_run_context(errors_module.RunContext(json_output=True))
    for changed in (True, False):
        assert actions.cmd_apply(file=path, go=True, eu=False, confirm=False) == 1
        assert_real(json.loads(capsys.readouterr().out), changed=changed)
        assert folder.is_dir()
        assert (own.skillm_dir / "rescued" / "solo" / "SKILL.md").is_file()


def test_apply_reports_release_as_the_only_change(home, gate, monkeypatch, capsys):
    """R9a, R5a: apply can release a copy even if its links disappear after planning."""
    install_delta(home, gate)
    file = decisions(home, {"delta": {"decision": LI}})
    run_apply = actions.run_apply

    def remove_links_before_execution(items, options):
        for link in install_links(home, "delta"):
            link.unlink()
        return run_apply(items, options)

    monkeypatch.setattr(actions, "run_apply", remove_links_before_execution)
    assert app_module.main(["apply", file, "--go", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["results"][0]["links"] == []
    assert_real(data, changed=True)
    assert not vetted_of(home, "delta").exists()


@pytest.mark.parametrize("where", ["install_folder", "leftover"])
def test_apply_reports_a_rescue_and_trash_as_a_change(own, where):
    """R27b, R4c, R5a: a real folder sent to the trash is a state change."""
    if where == "leftover":
        write_skill(own.home / ".codex" / "skills" / "solo", "solo", "Old solo")
    else:
        real_folder(own, "solo")
    skills = {"solo": {"decision": LI}}
    preview = result(apply_args(own, skills, "--go", "--json", "--dry-run"))
    actual = result(apply_args(own, skills, "--go", "--json"))
    assert_preview(preview, [f"solo: {c['text']}" for c in actual["plan"][0]["changes"]])
    assert own.trashed_sources()
    assert_real(actual, changed=True)
    assert_real(result(apply_args(own, skills, "--go", "--json")), changed=False)


def test_update_preview_reports_clone_and_scan_targets(home, gate, up, capsys):
    """R31c, R3c, R4c, R5a, R46: a moved clone and replaced copy count as changes."""
    install_delta(home, gate)
    up.change({"delta/SKILL.md": skill_text("delta"), "delta/new.md": "new"})
    code, _, err = run_update(capsys, "lib", "--json")
    assert code == 1
    error = last_stderr_object(err)["error"]
    assert error["kind"] == "confirmation_required"
    code, out, _ = run_update(capsys, "lib", "--json", "--dry-run")
    assert code == 0
    assert_preview(
        json.loads(out),
        [*error["context"]["would_change"], f"lib: move to {up.upstream_head()}"],
        gated=True,
    )
    code, out, _ = run_update(capsys, "lib", "--json", "--yes")
    assert code == 0
    assert_real(json.loads(out), changed=True)
    code, out, _ = run_update(capsys, "lib", "--json", "--dry-run")
    assert code == 0
    assert_preview(json.loads(out), [])
    code, out, _ = run_update(capsys, "lib", "--json")
    assert code == 0
    assert_real(json.loads(out), changed=False)
