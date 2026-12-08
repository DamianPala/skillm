"""The Click-derived command index and details (D5–D8, I1)."""

import json
import sys
from collections.abc import Sequence

import click

from skillm import __version__
from skillm.core.errors import (
    COMMAND_META,
    EXIT_CODES,
    EXIT_OK,
    KIND_INVALID_INPUT,
    SCHEMA_COMMAND,
    SCHEMA_VERSION,
    STANDARD_NAME,
    STANDARD_VERSION,
    TOOL_FORMAT_DEFAULTS,
    _FALLBACK_META,
    CliError,
)
from skillm.core.registry import GlobalOption


def _parameter_type(param: click.Parameter) -> str:
    match param.type:
        case click.types.BoolParamType():
            return "boolean"
        case click.types.IntParamType():
            return "integer"
        case click.types.FloatParamType():
            return "number"
        case _:
            return "string"


def _describe_parameter(
    param: click.Argument | click.Option, ctx: click.Context
) -> dict[str, object]:
    name = param.name or ""
    aliases: list[str] = []
    if isinstance(param, click.Option):
        name, *aliases = sorted(
            (opt.lstrip("-") for opt in param.opts), key=len, reverse=True
        )

    # D5b compatibility with the existing index: the hidden confirmation
    # value option retains the index's existing suppression marker.
    help_text = (
        "==SUPPRESS=="
        if isinstance(param, click.Option) and param.hidden
        else param.help
    )
    descriptor: dict[str, object] = {"name": name}
    if aliases:
        descriptor["aliases"] = aliases
    descriptor.update(
        description=" ".join((help_text or f"Value of {name}").split()),
        type=_parameter_type(param),
        required=param.required,
    )
    default = param.get_default(ctx, call=False)
    if isinstance(default, (str, int, float)):
        descriptor["default"] = default
    if isinstance(param.type, click.Choice):
        descriptor["enum"] = list(param.type.choices)
    if param.nargs == -1:
        descriptor["variadic"] = True
    if isinstance(param, click.Option) and param.multiple:
        descriptor["repeatable"] = True
    return descriptor


def _listed_commands(root: click.Group) -> list[tuple[str, click.Command]]:
    return sorted(
        (name, command)
        for name, command in root.commands.items()
        if name != SCHEMA_COMMAND and not command.hidden
    )


def _entry(name: str, command: click.Command) -> dict[str, object]:
    meta = COMMAND_META.get(name, _FALLBACK_META)
    description = " ".join((command.short_help or command.help or name).split())
    entry: dict[str, object] = {
        "name": name,
        "description": description,
        "effects": meta.effects,
    }
    if not meta.conforming:
        entry["conforming"] = False
        entry["description"] = (
            f"{description}. Retained, outside the conformance claim: {meta.retained}"
        )
    return entry


def click_schema_index(root: click.Group) -> dict[str, object]:
    """The D6 index, including the root's declared global options."""
    ctx = click.Context(root)
    return {
        "schema_version": SCHEMA_VERSION,
        "tool_version": __version__,
        "conformance": {
            "name": STANDARD_NAME,
            "standard": STANDARD_VERSION,
            "extensions": [],
        },
        "global_flags": [
            _describe_parameter(param, ctx)
            for param in root.params
            if isinstance(param, GlobalOption)
        ],
        "format_defaults": dict(TOOL_FORMAT_DEFAULTS),
        "exit_codes": dict(EXIT_CODES),
        "commands": [_entry(name, command) for name, command in _listed_commands(root)],
    }


def click_schema_detail(root: click.Group, path: Sequence[str]) -> dict[str, object]:
    """The D7 detail of a listed command."""
    name = " ".join(path)
    command = dict(_listed_commands(root)).get(name)
    if command is None:
        raise CliError(
            KIND_INVALID_INPUT,
            f"schema: unknown command path '{name}'",
            hint="Run `skillm schema` to list the command paths",
            next_argv=["skillm", SCHEMA_COMMAND],
        )

    ctx = click.Context(command)
    meta = COMMAND_META.get(name, _FALLBACK_META)
    detail = {
        **_entry(name, command),
        "args": [
            _describe_parameter(param, ctx)
            for param in command.params
            if isinstance(param, click.Argument)
        ],
        "flags": [
            _describe_parameter(param, ctx)
            for param in command.params
            if isinstance(param, click.Option) and not isinstance(param, GlobalOption)
        ],
        "confirm": meta.confirm,
        "interactive": meta.interactive,
    }
    for key in ("output", "output_description", "exit_codes", "format_defaults"):
        value = getattr(meta, key)
        if value:
            detail[key] = value
    return detail


def emit_schema(root: click.Group, path: Sequence[str]) -> int:
    document = click_schema_detail(root, path) if path else click_schema_index(root)
    indent = 2 if sys.stdout.isatty() else None
    sys.stdout.write(json.dumps(document, ensure_ascii=False, indent=indent) + "\n")
    return EXIT_OK
