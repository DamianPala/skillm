"""The CLI standard layer (spec R42, R46, R49): claim, exit codes, envelope, gate."""

import io
import json
import re
import subprocess
import sys

import pytest

import seam
from seam import skillm
from skillm.core.entry import Root
from skillm.core.errors import COMMAND_META

CLAIM = {
    "name": "cli-design-standard",
    "standard": "0.2.0-draft.12",
    "extensions": [],
}


@pytest.fixture(autouse=True)
def _fresh_run_context():
    skillm.set_run_context(skillm.RunContext())
    yield
    skillm.set_run_context(skillm.RunContext())


def schema(env, *path):
    result = env.run("schema", *path)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def last_stderr_object(text):
    return json.loads([ln for ln in text.splitlines() if ln.strip()][-1])


def test_commands_with_confirmation_gates_declare_them():
    """R3a, D7, R46: require_yes and require_library_yes can be reached via these commands."""
    gated_commands = {"apply", "confirm", "install", "shelve", "update"}
    assert {name for name, meta in COMMAND_META.items() if meta.confirm} == gated_commands


def conforms(value, schema_):
    """The O4a subset: type, enum, properties, required, items."""
    types = {
        "object": dict,
        "array": list,
        "string": str,
        "boolean": bool,
        "integer": int,
        "number": (int, float),
        "null": type(None),
    }
    kinds = schema_["type"]
    kinds = kinds if isinstance(kinds, list) else [kinds]
    assert any(isinstance(value, types[k]) for k in kinds), (value, schema_)
    if "enum" in schema_:
        assert value in schema_["enum"]
    if isinstance(value, dict):
        for name in schema_.get("required", []):
            assert name in value, name
        for name, item in value.items():
            assert name in schema_["properties"], f"undeclared field {name}"
            conforms(item, schema_["properties"][name])
    if isinstance(value, list):
        for item in value:
            conforms(item, schema_["items"])


class TestConformanceClaim:
    def test_claim_matches_the_code(self, spec_home):
        index = schema(spec_home)
        assert index["conformance"] == CLAIM
        assert index["conformance"]["standard"] == skillm.STANDARD_VERSION
        assert index["conformance"]["name"] == skillm.STANDARD_NAME
        assert index["schema_version"] == skillm.SCHEMA_VERSION
        assert index["tool_version"] == skillm.__version__

    def test_exit_code_table_matches_the_code(self, spec_home):
        table = schema(spec_home)["exit_codes"]
        assert table == skillm.EXIT_CODES
        assert set(table) == {"0", "1", "2"}
        assert spec_home.run("--version").returncode == int(skillm.EXIT_OK)
        assert spec_home.run("no-such-command").returncode == skillm.EXIT_USAGE
        assert spec_home.run("info", "no-such-skill").returncode == skillm.EXIT_FAILURE

    def test_every_kind_maps_to_one_documented_code(self):
        documented = {int(k) for k in skillm.EXIT_CODES}
        for kind in skillm.STANDARD_KINDS | skillm.TOOL_KINDS:
            assert skillm.exit_code_for(kind) in documented
        assert skillm.exit_code_for(skillm.KIND_INVALID_INPUT) == 2
        assert skillm.exit_code_for(skillm.KIND_CONFIRMATION_REQUIRED) == 1

    def test_tool_kinds_do_not_shadow_the_shared_ones(self):
        assert not skillm.TOOL_KINDS & skillm.STANDARD_KINDS
        assert len(skillm.STANDARD_KINDS) == 13

    def test_format_default_is_declared(self, spec_home):
        assert schema(spec_home)["format_defaults"] == {
            "tty": "text",
            "non_tty": "json",
        }


class TestIndex:
    def test_lists_every_registered_command_sorted(self, spec_home):
        index = schema(spec_home)
        names = [c["name"] for c in index["commands"]]
        assert set(names) == set(skillm.COMMAND_META)
        for name in names:
            assert spec_home.run(name, "--help").returncode == 0
        assert names == sorted(names)
        assert "schema" not in names

    def test_dropped_commands_are_not_listed(self, spec_home):
        names = {c["name"] for c in schema(spec_home)["commands"]}
        assert not names & {"status", "scan", "ls", "st", "i", "un", "rm"}

    def test_commands_off_the_standard_are_outside_the_claim(self, spec_home):
        entries = {c["name"]: c for c in schema(spec_home)["commands"]}
        conforming = (
            "apply",
            "path",
            "list",
            "info",
            "doctor",
            "install",
            "uninstall",
            "confirm",
            "shelve",
            "unshelve",
            "update",
            "dashboard",
        )
        for name in entries.keys() - set(conforming):
            assert entries[name]["conforming"] is False
            assert "Retained" in entries[name]["description"]
        for name in conforming:
            assert "conforming" not in entries[name]
        for entry in entries.values():
            assert entry["effects"] in skillm.EFFECTS

    def test_a_command_without_meta_is_listed_as_non_conforming(self, monkeypatch, capsys):
        seam.extra_command(monkeypatch, name="novel", help_text="a command nobody described")
        assert skillm.main(["schema"]) == 0
        index = json.loads(capsys.readouterr().out)
        entry = next(c for c in index["commands"] if c["name"] == "novel")
        assert entry["conforming"] is False

    def test_meta_names_only_real_commands(self, spec_home):
        for name in skillm.COMMAND_META:
            assert spec_home.run(name, "--help").returncode == 0

    def test_global_flags_are_declared_and_accepted_by_every_command(self, spec_home):
        index = schema(spec_home)
        flags = {f["name"] for f in index["global_flags"]}
        assert flags == {"json", "yes", "dry-run", "verbose", "skills-dir"}
        for name in [c["name"] for c in index["commands"]] + ["schema"]:
            assert flags <= self._help_flags(spec_home, name), name

    @staticmethod
    def _help_flags(spec_home, name):
        result = spec_home.run(name, "--help")
        assert result.returncode == 0
        return set(re.findall(r"^ +(?:-\w,? +)?--([\w-]+)(?=[ =,\n])", result.stdout, re.M))

    def test_command_detail_matches_the_parser(self, spec_home):
        index = schema(spec_home)
        global_flags = {f["name"] for f in index["global_flags"]}
        for entry in index["commands"]:
            name = entry["name"]
            detail = schema(spec_home, name)
            assert detail["name"] == name
            flags = {flag["name"] for flag in detail["flags"]}
            visible = self._help_flags(spec_home, name)
            hidden = flags - visible
            if name in {"install", "shelve"}:
                # The value-bearing form is intentionally excluded from human help.
                assert hidden == {"confirm-result"}
                argv = [name, "alpha", "--dry-run", "--confirm-result", "0123456789ab"]
                if name == "shelve":
                    argv.extend(["--shelf", "test"])
                result = spec_home.run(*argv)
                assert result.returncode == 0, result.stderr
            else:
                assert not hidden
            assert flags.isdisjoint(global_flags)
            assert {"effects", "confirm", "interactive", "args"} <= set(detail)
        install = schema(spec_home, "install")
        assert [a["name"] for a in install["args"]] == ["skills"]
        assert install["args"][0]["variadic"] is True
        force = next(f for f in install["flags"] if f["name"] == "force")
        assert force["default"] is False and force["type"] == "boolean"

    def test_unknown_path_is_a_usage_error_on_stderr(self, spec_home):
        result = spec_home.run("schema", "nope")
        assert result.returncode == 2
        assert result.stdout == ""
        error = last_stderr_object(result.stderr)["error"]
        assert error["kind"] == "invalid_input"
        assert error["next"] == ["skillm", "schema"]

    def test_schema_needs_no_home_state(self, bare_home):
        assert bare_home.run("schema").returncode == 0


class TestGlobalFlags:
    def test_flags_work_before_and_after_the_command(self, spec_home):
        for argv in (("--json", "doctor"), ("doctor", "--json")):
            result = spec_home.run(*argv)
            assert json.loads(result.stdout)["problems"] == 0

    def test_skills_dir_after_the_command_is_applied(self, spec_home, tmp_path):
        other = tmp_path / "other"
        (other / "solo").mkdir(parents=True)
        (other / "solo" / "SKILL.md").write_text("---\nname: solo\n---\n")
        result = spec_home.run("list", "--skills-dir", str(other))
        assert "solo" in result.stdout and "alpha" not in result.stdout

    def test_root_value_survives_the_subparser_default(self, spec_home, tmp_path):
        other = tmp_path / "other"
        (other / "solo").mkdir(parents=True)
        (other / "solo" / "SKILL.md").write_text("---\nname: solo\n---\n")
        result = spec_home.run("--skills-dir", str(other), "--yes", "list")
        assert "solo" in result.stdout

    def test_dry_run_on_a_command_without_preview_changes_nothing(self, spec_home):
        result = spec_home.run("remove", "lib", "--dry-run")
        assert result.returncode == 2
        assert last_stderr_object(result.stderr)["error"]["kind"] == "invalid_input"
        assert spec_home.run("doctor", "--dry-run").returncode == 0

    def test_yes_and_dry_run_reach_the_run_context(self, spec_home):
        assert skillm.main(["doctor", "--yes", "--dry-run", "--json"]) == 0
        ctx = skillm.run_context()
        assert (ctx.yes, ctx.dry_run, ctx.json_output) == (True, True, True)
        assert skillm.main(["doctor", "--yes", "--dry-run"]) == 0
        ctx = skillm.run_context()
        assert (ctx.yes, ctx.dry_run, ctx.json_output) == (True, True, False)


class TestErrorEnvelope:
    def test_usage_error_under_json_is_the_last_stderr_line(self, spec_home):
        result = spec_home.run("list", "--bogus", "--json")
        assert result.returncode == 2
        error = last_stderr_object(result.stderr)["error"]
        assert error["kind"] == "invalid_input"
        assert "--bogus" in error["message"]
        assert result.stdout == ""

    def test_error_object_when_stderr_is_not_a_terminal(self, spec_home):
        result = spec_home.run("no-such-command")
        assert result.returncode == 2
        assert last_stderr_object(result.stderr)["error"]["kind"] == "invalid_input"

    def test_plain_lines_at_a_terminal(self, monkeypatch):
        class Tty(io.StringIO):
            def isatty(self):
                return True

        err = Tty()
        monkeypatch.setattr(sys, "stderr", err)
        code = skillm.emit_error(
            skillm.CliError(
                "not_found",
                "no such skill 'x'",
                hint="Run `skillm list`",
                next_argv=["skillm", "list", "a b"],
            )
        )
        assert code == 1
        assert err.getvalue().splitlines() == [
            "Error: no such skill 'x'",
            "Run `skillm list`",
            "Next: skillm list 'a b'",
        ]

    def test_envelope_has_one_top_level_field(self):
        err = skillm.CliError("conflict", "m", hint="h", next_argv=["skillm"], context={"a": 1})
        doc = err.document()
        assert list(doc) == ["error"]
        assert set(doc["error"]) == {"kind", "message", "hint", "next", "context"}

    def test_control_characters_are_shown_as_text(self):
        assert skillm.escape_controls("a\x1b[2Jb\x9bc\nd\te") == "a\\x1b[2Jb\\x9bc\nd\te"

    def test_interrupt_is_an_interrupted_error(self, monkeypatch, capsys):
        def boom(_root, _ctx):
            raise KeyboardInterrupt

        monkeypatch.setattr(Root, "invoke", boom)
        assert skillm.main(["doctor"]) == 1
        error = last_stderr_object(capsys.readouterr().err)["error"]
        assert error["kind"] == "interrupted"

    def test_closed_pipe_is_quiet(self, spec_home):
        proc = subprocess.Popen(
            [*seam.CLI, "schema"],
            env=spec_home.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdout is not None
        proc.stdout.close()
        _, err = proc.communicate()
        assert proc.returncode == 0
        assert err == b""


class TestRequireYes:
    def test_refuses_without_yes(self):
        with pytest.raises(skillm.CliError) as caught:
            skillm.require_yes("install epsilon", "needs a paid scan", ["lib/epsilon"])
        err = caught.value
        assert err.kind == "confirmation_required"
        assert err.exit_code == 1
        assert "--yes" in (err.hint or "")
        assert "ask the owner in this conversation before re-running with `--yes`" in (
            err.hint or ""
        )
        assert "paid scan" in err.message and "lib/epsilon" in err.message
        assert err.next_argv is None  # a refusal never hands over the consent
        assert err.document()["error"]["action"] == "user"

    def test_goes_on_with_yes(self):
        skillm.set_run_context(skillm.RunContext(yes=True))
        assert skillm.require_yes("a", "b") is True

    def test_dry_run_previews_and_never_asks(self):
        skillm.set_run_context(skillm.RunContext(dry_run=True))
        assert skillm.require_yes("a", "b") is False
        skillm.set_run_context(skillm.RunContext(dry_run=True, yes=True))
        assert skillm.require_yes("a", "b") is False

    def test_through_main(self, monkeypatch, capsys):
        def _gated():
            if skillm.require_yes("gated demo", "costs one scan", ["x"]):
                print("done")
            else:
                print("preview")
            return 0

        seam.extra_command(monkeypatch, name="gated", help_text="a gated demo", handler=_gated)
        monkeypatch.setitem(
            skillm.COMMAND_META,
            "gated",
            skillm.CommandMeta(effects="non_idempotent", confirm=True),
        )
        assert skillm.main(["gated"]) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        error = last_stderr_object(captured.err)["error"]
        assert error["kind"] == "confirmation_required"
        assert "ask the owner in this conversation" in error["hint"]
        assert skillm.main(["gated", "--yes"]) == 0
        assert capsys.readouterr().out == "done\n"
        assert skillm.main(["gated", "--dry-run"]) == 0
        assert capsys.readouterr().out == "preview\n"


class TestDoctorJson:
    def _schema(self):
        return skillm.COMMAND_META["doctor"].output

    def test_clean_result_matches_its_schema(self, spec_home):
        result = spec_home.run("doctor", "--json")
        assert result.returncode == 0
        data = json.loads(result.stdout)
        conforms(data, self._schema())
        assert data["problems"] == 0
        # `beta` is in the own repository and in the clone: a note, not a problem.
        assert [(i["severity"], i["skill"]) for i in data["checks"]] == [("note", "beta")]

    def test_problems_exit_1_with_result_and_error(self, spec_home):
        (skillm.get_paths().library / "empty-repo").mkdir(parents=True)
        result = spec_home.run("doctor", "--json")
        assert result.returncode == 1
        data = json.loads(result.stdout)
        conforms(data, self._schema())
        assert [i["code"] for i in data["checks"] if i["severity"] == "problem"] == ["empty_clone"]
        error = last_stderr_object(result.stderr)["error"]
        assert error["kind"] == "issues_found"
        assert error["kind"] in skillm.TOOL_KINDS

    def test_shared_names_are_notes(self, spec_home):
        folder = spec_home.sources / "own2" / "alpha"
        skillm_text = "---\nname: alpha\ndescription: again\n---\n"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(skillm_text)
        result = spec_home.run("doctor", "--json")
        data = json.loads(result.stdout)
        conforms(data, self._schema())
        notes = {(i["severity"], i["code"], i["skill"]) for i in data["checks"]}
        assert notes == {
            ("note", "shared_name", "alpha"),
            ("note", "shared_name", "beta"),
        }
        assert result.returncode == 0


class TestHelp:
    def test_r49_warning_and_yes_rule(self, spec_home):
        text = " ".join(spec_home.run("--help").stdout.split())
        assert "untrusted third-party skills" in text
        assert "must not open their files" in text
        assert "(list, info, path)" in text
        assert "install, shelve and confirm need the owner's yes before --yes" in text
        assert "ask the owner in this conversation before re-running with --yes" in text

    def test_d3a_root_help_names_introspection_json_and_exit_codes(self, spec_home):
        text = spec_home.run("--help").stdout
        assert "skillm schema" in text
        assert "--json" in text and "--yes" in text and "--dry-run" in text
        assert "0 success, 1 failure, 2 usage error" in text
        for command in ("list", "info", "install", "uninstall", "add", "remove"):
            assert command in text
        assert "doctor" in text and "schema" in text

    def test_each_command_has_help(self, spec_home):
        for entry in schema(spec_home)["commands"]:
            result = spec_home.run(entry["name"], "--help")
            assert result.returncode == 0
            assert "--json" in result.stdout
