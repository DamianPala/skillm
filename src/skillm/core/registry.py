"""Click declarations and global option handling (D5b, D6a)."""

import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import click
from click.core import ParameterSource


class GlobalOption(click.Option):
    """An option accepted both at the root and at a command."""


def reject_dash_prefixed_option_values(
    ctx: click.Context, args: Sequence[str], params: Sequence[click.Parameter]
) -> None:
    """Require the equals form for dash-prefixed option values."""
    options = {
        name: param
        for param in params
        if isinstance(param, click.Option)
        for name in (*param.opts, *param.secondary_opts)
    }
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            return
        option_name, separator, _ = token.partition("=")
        option = options.get(option_name)
        if option is None or option.is_flag or separator:
            index += 1
            continue
        for offset in range(option.nargs):
            value_index = index + offset + 1
            if value_index >= len(args):
                break
            _reject_dash_value(ctx, option, args[value_index])
            index = value_index
        index += 1


def _reject_dash_value(ctx: click.Context, option: click.Option, value: str) -> None:
    if value.startswith("-") and value != "-":
        names = ", ".join(option.opts)
        raise click.UsageError(
            f"Option {names!r} cannot take a value starting with '-': {value!r}",
            ctx=ctx,
        )


def global_options() -> list[GlobalOption]:
    return [
        GlobalOption(
            ["--json", "json_output"],
            is_flag=True,
            help="Print the result as one JSON document on stdout and "
            "errors as one JSON object on the last stderr line",
        ),
        GlobalOption(
            ["--yes"],
            is_flag=True,
            help="Confirm a command that needs the owner's yes; an agent "
            "asks the owner in the conversation before passing it",
        ),
        GlobalOption(
            ["--dry-run"],
            is_flag=True,
            help="Say what the command would do and change nothing; "
            "read-only commands ignore it",
        ),
        GlobalOption(
            ["--verbose", "-v"],
            is_flag=True,
            help="Print debug diagnostics on stderr",
        ),
        GlobalOption(
            ["--skills-dir"],
            type=click.Path(path_type=Path, readable=False),
            help="Override the sources folder (default: ~/.agents/sources)",
        ),
    ]


class RegisteredCommand(click.Command):
    """A command with the same global options as the root."""

    def __init__(
        self,
        name: str,
        *,
        callback: Callable[..., int],
        params: list[click.Parameter],
        help: str,
        short_help: str | None = None,
    ) -> None:
        super().__init__(
            name,
            callback=callback,
            params=[*params, *global_options()],
            help=help,
            short_help=short_help,
        )

    def get_short_help_str(self, limit: int = 45) -> str:
        # The root help lists each command's whole description, wrapped, never cut.
        return super().get_short_help_str(limit=sys.maxsize)

    def invoke(self, ctx: click.Context) -> Any:
        # An omitted command-level flag must leave a root value in place.
        root = ctx.find_root()
        for name, value in root.params.items():
            if ctx.get_parameter_source(name) != ParameterSource.COMMANDLINE:
                ctx.params[name] = value
        return super().invoke(ctx)

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        reject_dash_prefixed_option_values(ctx, args, self.get_params(ctx))
        # Click raises "requires an argument" and "does not take a value" without a
        # context; attach this one so the usage error's hint and next name the command.
        try:
            return super().parse_args(ctx, args)
        except click.UsageError as error:
            if error.ctx is None:
                error.ctx = ctx
            raise

    def format_options(
        self, ctx: click.Context, formatter: click.HelpFormatter
    ) -> None:
        local_options: list[tuple[str, str]] = []
        global_records: list[tuple[str, str]] = []
        for param in self.get_params(ctx):
            if not isinstance(param, click.Option):
                continue
            record = param.get_help_record(ctx)
            if record is not None:
                records = (
                    global_records if isinstance(param, GlobalOption) else local_options
                )
                records.append(record)
        if local_options:
            with formatter.section("Options"):
                formatter.write_dl(local_options)
        if global_records:
            with formatter.section("Global options (before or after the command path)"):
                formatter.write_dl(global_records)
