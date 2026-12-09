"""Slice 12a: O2c, JSON by default when stdout is not a terminal, for every command that
has a JSON result (action commands too). Every `HomeEnv.run` here has piped streams."""

import json
from typing import Any

import pytest

from skillm.commands import click_tree as click_tree_module
from skillm.core import errors as errors_module
from skillm.core import output as output_module
from test_cli_standard import last_stderr_object

JSON_COMMANDS = (
    "add",
    "remove",
    "install",
    "confirm",
    "uninstall",
    "shelve",
    "unshelve",
    "update",
    "apply",
    "list",
    "info",
    "doctor",
)


def detail(env, name: str) -> dict[str, Any]:
    return json.loads(env.run("schema", name).stdout)


class TestDeclaredDefaults:
    def test_the_tool_declares_json_for_a_pipe(self, spec_home):
        index = json.loads(spec_home.run("schema").stdout)
        assert index["format_defaults"] == {"tty": "text", "non_tty": "json"}

    @pytest.mark.parametrize("name", JSON_COMMANDS)
    def test_a_json_command_does_not_differ_from_the_tool(self, spec_home, name):
        assert "format_defaults" not in detail(spec_home, name)

    def test_path_declares_its_text_default(self, spec_home):
        assert detail(spec_home, "path")["format_defaults"] == {
            "tty": "text",
            "non_tty": "text",
        }

    def test_the_default_follows_the_declaration(self, monkeypatch):
        monkeypatch.setattr(output_module.sys.stdout, "isatty", lambda: False, raising=False)
        for name in JSON_COMMANDS:
            assert click_tree_module._json_by_default(name), name
        for name in ("path", "no-such-command"):
            assert not click_tree_module._json_by_default(name), name
        monkeypatch.setattr(output_module.sys.stdout, "isatty", lambda: True, raising=False)
        assert not click_tree_module._json_by_default("install")


class TestActionCommandsPrintJsonInAPipe:
    def test_install_and_uninstall(self, spec_home):
        done = spec_home.run("install", "alpha")
        assert done.returncode == 0, done.stderr
        doc = json.loads(done.stdout)
        assert doc["skills"][0]["skill"] == "alpha" and doc["failed"] == 0
        gone = json.loads(spec_home.run("uninstall", "alpha").stdout)
        assert gone["skills"][0]["links"][0]["status"] == "removed"

    def test_a_preview_is_json_too(self, spec_home):
        doc = json.loads(spec_home.run("install", "alpha", "--dry-run").stdout)
        assert doc["dry_run"] is True

    def test_apply_and_update(self, spec_home):
        decisions = spec_home.scratch / "d.json"
        decisions.write_text(json.dumps({"skills": {"alpha": {"decision": "installed"}}}))
        plan = json.loads(spec_home.run("apply", str(decisions)).stdout)
        assert plan["go"] is False and plan["plan"]
        updated = spec_home.run("update", "--dry-run")
        assert isinstance(json.loads(updated.stdout), dict)

    def test_path_stays_one_line_of_text(self, spec_home):
        out = spec_home.run("path", "alpha").stdout
        assert out.startswith("/") and out.count("\n") == 1
        doc = json.loads(spec_home.run("path", "alpha", "--json").stdout)
        assert doc["name"] == "alpha"

    def test_the_text_survives_an_explicit_flag_only_as_json(self, spec_home):
        # there is no `--text`: text is what a terminal gets, so a caller who wants
        # the prose reads the `message` and `notes` fields of the object
        out = spec_home.run("install", "alpha", "--dry-run").stdout
        assert out.lstrip().startswith("{")


class TestARefusalStaysReadableInJson:
    def test_install_of_a_library_skill_without_yes(self, spec_home):
        result = spec_home.run("install", "delta", "--from", "lib")
        assert result.returncode == 1
        assert result.stdout == ""
        error = last_stderr_object(result.stderr)["error"]
        assert error["kind"] == "confirmation_required"
        assert error["action"] == "user"
        assert errors_module.ASK_OWNER_LINE in error["hint"]
        assert "next" not in error  # a refusal never hands over the consent
        assert error["context"]["would_change"] and error["context"]["cost"]
        assert "delta" in error["message"]

    def test_the_last_stderr_line_is_the_whole_object(self, spec_home):
        result = spec_home.run("install", "delta", "--from", "lib")
        lines = [ln for ln in result.stderr.splitlines() if ln.strip()]
        assert json.loads(lines[-1])["error"]["kind"] == "confirmation_required"
