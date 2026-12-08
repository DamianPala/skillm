"""Click command declarations and the shared adapter to skillm command bodies."""

import re
import sys
from collections.abc import Callable, Sequence
from typing import Any

import click

from skillm.backend.links import extra_agent_names
from skillm.commands import actions
from skillm.commands.prepare import prepare_command
from skillm.core.errors import (
    COMMAND_META,
    SCHEMA_COMMAND,
    TOOL_FORMAT_DEFAULTS,
    RunContext,
    _FALLBACK_META,
    run_context,
    set_run_context,
)
from skillm.core.introspection import emit_schema
from skillm.core.registry import RegisteredCommand
import skillm.commands.metadata  # noqa: F401 (register the shared command contracts)


class ResultId(click.ParamType):
    name = "result id"

    def convert(
        self, value: Any, param: click.Parameter | None, ctx: click.Context | None
    ) -> str:
        if not re.fullmatch(r"[0-9a-f]{12}", value):
            self.fail(
                f"{value!r} is not a result id (12 lowercase hex digits); "
                "write it as --confirm=ID",
                param,
                ctx,
            )
        return value


def _confirm_options() -> list[click.Option]:
    return [
        click.Option(
            ["--confirm"],
            is_flag=True,
            help="confirm a stored warn or incomplete result this run reuses, then go on; "
            "write --confirm=ID to confirm only the result with that id",
        ),
        click.Option(["--confirm-result", "confirm_id"], type=ResultId(), hidden=True),
    ]


def _json_by_default(command: str) -> bool:
    """O2c: respect the command's declared output format for piped stdout."""
    meta = COMMAND_META.get(command, _FALLBACK_META)
    declared = (meta.format_defaults or TOOL_FORMAT_DEFAULTS)["non_tty"]
    return declared == "json" and not sys.stdout.isatty()


def _run_body(
    body: Callable[..., int],
    *,
    ctx: click.Context,
    writes: bool,
    values: dict[str, Any],
) -> int:
    command = ctx.command.name or ""
    set_run_context(
        RunContext(
            json_output=values.pop("json_output"),
            json_default=_json_by_default(command),
            yes=values.pop("yes"),
            dry_run=values.pop("dry_run"),
            argv=run_context().argv,
        )
    )
    code = prepare_command(
        command=command,
        skills_dir=values.pop("skills_dir"),
        verbose=values.pop("verbose"),
        writes=writes,
        go=values.get("go", False),
    )
    if code:
        return code

    for param in ctx.command.params:
        if isinstance(param, click.Argument) and param.nargs == -1:
            values[param.name] = list(values[param.name])
    return body(**values)


def _adapt(body: Callable[..., int], *, writes: bool) -> Callable[..., int]:
    @click.pass_context
    def invoke(ctx: click.Context, **values: Any) -> int:
        return _run_body(body, ctx=ctx, writes=writes, values=values)

    return invoke


def _show_schema(*, path: Sequence[str]) -> int:
    root = click.get_current_context().find_root().command
    assert isinstance(root, click.Group)
    return emit_schema(root, path)


def click_commands() -> list[RegisteredCommand]:
    return [
        *_discovery_commands(),
        *_installation_commands(),
        *_shelves_commands(),
        *_library_commands(),
        *_other_commands(),
    ]


def _discovery_commands() -> list[RegisteredCommand]:
    return [
        RegisteredCommand(
            "path",
            callback=_adapt(actions.cmd_path, writes=False),
            help="print the folder of a skill (never scans; a library skill only when "
            "installed or shelved)",
            params=[
                click.Option(
                    ["--from", "from_repo"],
                    help="pick skill from specific library repo",
                ),
                click.Argument(["skill"], help="skill name"),
            ],
        ),
        RegisteredCommand(
            "list",
            callback=_adapt(actions.cmd_list, writes=False),
            help="list available skills",
            params=[
                click.Argument(
                    ["query"], required=False, help="filter by name or description"
                ),
                click.Option(
                    ["--installed"], is_flag=True, help="show only installed skills"
                ),
            ],
        ),
        RegisteredCommand(
            "info",
            callback=_adapt(actions.cmd_info, writes=False),
            help="show skill details",
            params=[
                click.Argument(["skill"], help="skill name"),
                click.Option(
                    ["--from", "from_repo"], help="show specific library repo version"
                ),
            ],
        ),
    ]


def _installation_commands() -> list[RegisteredCommand]:
    return [
        RegisteredCommand(
            "install",
            callback=_adapt(actions.cmd_install, writes=True),
            help="install skills",
            params=[
                click.Option(
                    ["--project"],
                    is_flag=True,
                    help="write the project root's install folders instead of the global ones",
                ),
                click.Option(
                    ["--agent"],
                    type=click.Choice(extra_agent_names()),
                    help="also write this harness's skills folder",
                ),
                click.Option(
                    ["--force"],
                    is_flag=True,
                    help="skip both scans for library skills (the files are still copied)",
                ),
                *_confirm_options(),
                click.Option(
                    ["--eu"],
                    is_flag=True,
                    help="send the model scan to OpenRouter's EU endpoint",
                ),
                click.Option(
                    ["--from", "from_repo"],
                    help="pick skill from specific library repo",
                ),
                click.Argument(
                    ["skills"], nargs=-1, required=True, help="skill name(s)"
                ),
            ],
        ),
        RegisteredCommand(
            "confirm",
            callback=_adapt(actions.cmd_confirm, writes=True),
            help="confirm the last stored warn or incomplete scan of a skill",
            params=[
                click.Option(
                    ["--from", "from_repo"],
                    help="pick skill from specific library repo",
                ),
                click.Argument(["skill"], help="library skill name"),
                click.Argument(
                    ["id"],
                    required=False,
                    type=ResultId(),
                    help="the result id a refusal printed: confirm only that result",
                ),
            ],
        ),
        RegisteredCommand(
            "uninstall",
            callback=_adapt(actions.cmd_uninstall, writes=True),
            help="uninstall skills",
            params=[
                click.Option(
                    ["--project"],
                    is_flag=True,
                    help="remove from the project root's install folders instead of the "
                    "global ones",
                ),
                click.Option(
                    ["--agent"],
                    type=click.Choice(extra_agent_names()),
                    help="also remove from this harness's skills folder",
                ),
                click.Argument(
                    ["skills"], nargs=-1, required=True, help="skill name(s)"
                ),
            ],
        ),
    ]


def _shelves_commands() -> list[RegisteredCommand]:
    return [
        RegisteredCommand(
            "shelve",
            callback=_adapt(actions.cmd_shelve, writes=True),
            help="put a skill on a topic shelf",
            params=[
                click.Argument(["skill"], help="skill name"),
                click.Option(
                    ["--shelf"],
                    required=True,
                    metavar="TOPIC",
                    help="topic shelf, e.g. web",
                ),
                click.Option(
                    ["--from", "from_repo"],
                    help="pick skill from specific library repo",
                ),
                click.Option(
                    ["--hint"],
                    help="short note after the name on the shelf; empty clears",
                ),
                click.Option(
                    ["--about"],
                    help="lead sentence of the topic's shelf; empty restores the default",
                ),
                click.Option(
                    ["--force"],
                    is_flag=True,
                    help="skip security scan for library skills",
                ),
                *_confirm_options(),
                click.Option(
                    ["--eu"],
                    is_flag=True,
                    help="send the model scan to OpenRouter's EU endpoint",
                ),
            ],
        ),
        RegisteredCommand(
            "unshelve",
            callback=_adapt(actions.cmd_unshelve, writes=True),
            help="take a skill off its shelf",
            params=[
                click.Argument(["skill"], help="skill name"),
            ],
        ),
    ]


def _library_commands() -> list[RegisteredCommand]:
    return [
        RegisteredCommand(
            "add",
            callback=_adapt(actions.cmd_add, writes=True),
            help="add skill repo or single skill to library",
            params=[
                click.Argument(
                    ["source"],
                    help="git URL, owner/repo, local path, or .md URL (single skill)",
                ),
                click.Option(["--force"], is_flag=True, help="overwrite existing"),
            ],
        ),
        RegisteredCommand(
            "remove",
            callback=_adapt(actions.cmd_remove, writes=True),
            help="remove from library",
            params=[
                click.Argument(["name"], help="repo/folder name in library/"),
            ],
        ),
        RegisteredCommand(
            "update",
            callback=_adapt(actions.cmd_update, writes=True),
            help="fetch library clones and re-scan the skills that changed",
            params=[
                click.Argument(
                    ["repo"],
                    required=False,
                    help="specific clone (default: every git clone)",
                ),
                click.Option(
                    ["--force"],
                    is_flag=True,
                    help="skip both scans: changed skills are taken in as they are",
                ),
                click.Option(
                    ["--eu"],
                    is_flag=True,
                    help="send the model scan to OpenRouter's EU endpoint",
                ),
            ],
        ),
    ]


def _other_commands() -> list[RegisteredCommand]:
    return [
        RegisteredCommand(
            "apply",
            callback=_adapt(actions.cmd_apply, writes=True),
            help="Read a decisions file and print one line per change it needs now. "
            "With --go make the changes: real folders go to the trash, a copy of "
            "a copy-only skill stays in the rescued folder, and library skills "
            "go through the scans (they need --yes).",
            short_help="show, or with --go make, the tier changes of a decisions file",
            params=[
                click.Argument(["file"], help="the decisions file (JSON)"),
                click.Option(
                    ["--go"],
                    is_flag=True,
                    help="make the changes instead of printing them",
                ),
                click.Option(
                    ["--confirm"],
                    is_flag=True,
                    help="confirm stored warn or incomplete results this run reuses",
                ),
                click.Option(
                    ["--eu"],
                    is_flag=True,
                    help="send the model scan to OpenRouter's EU endpoint",
                ),
            ],
        ),
        RegisteredCommand(
            "doctor",
            callback=_adapt(actions.cmd_doctor, writes=False),
            help="report problems and notes about skills and folders",
            params=[],
        ),
        RegisteredCommand(
            SCHEMA_COMMAND,
            callback=_adapt(_show_schema, writes=False),
            help="Print JSON only: with no argument the index (conformance claim, "
            "global flags, exit codes, every command); with a command path, that "
            "command's arguments, flags, effects and output schema.",
            short_help="print the command index or one command's contract as JSON",
            params=[
                click.Argument(
                    ["path"],
                    nargs=-1,
                    required=False,
                    help="command path, for example `doctor`; none prints the index",
                ),
            ],
        ),
        RegisteredCommand(
            "dashboard",
            callback=_adapt(actions.cmd_dashboard, writes=False),
            help="serve the dashboard page on this machine (--json prints the Review rows)",
            params=[
                click.Option(
                    ["--eu"],
                    is_flag=True,
                    help="send the model scans the page starts to OpenRouter's EU endpoint",
                ),
                click.Option(
                    ["--no-cache"],
                    is_flag=True,
                    help="read every session file again instead of using the usage cache",
                ),
            ],
        ),
    ]
