"""Process dispatch, exit codes (F1) and the single error location (F2)."""

import os
import sys
from collections.abc import Sequence

import click

from skillm.core.errors import (
    EXIT_OK,
    KIND_INTERRUPTED,
    KIND_INVALID_INPUT,
    CliError,
    RunContext,
    set_run_context,
)
from skillm.core.output import emit_error
from skillm.core.registry import reject_dash_prefixed_option_values


def rewrite_confirm_ids(argv: Sequence[str]) -> list[str]:
    """Route --confirm=ID to its value option, respecting the end-of-options marker."""
    rewritten: list[str] = []
    for index, arg in enumerate(argv):
        if arg == "--":
            return [*rewritten, *argv[index:]]
        if arg.startswith("--confirm="):
            arg = "--confirm-result=" + arg.removeprefix("--confirm=")
        rewritten.append(arg)
    return rewritten


def _usage_error(error: click.ClickException) -> CliError:
    ctx = error.ctx if isinstance(error, click.UsageError) else None
    path = ctx.command_path if ctx is not None else "skillm"
    return CliError(
        KIND_INVALID_INPUT,
        f"{path}: {error.format_message()}",
        hint=f"Run `{path} --help` for the accepted form",
        next_argv=[*path.split(), "--help"],
    )


def _silence_stdout() -> int:
    """A reader closed stdout (O8)."""
    try:
        fd = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(fd, sys.stdout.fileno())
        finally:
            os.close(fd)
    except (OSError, ValueError):
        pass
    return EXIT_OK


class Root(click.Group):
    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        reject_dash_prefixed_option_values(ctx, args, self.get_params(ctx))
        return super().parse_args(ctx, args)

    def run(self, argv: Sequence[str]) -> int:
        before_separator = argv[: argv.index("--")] if "--" in argv else argv
        set_run_context(
            RunContext(json_output="--json" in before_separator, argv=tuple(argv))
        )
        try:
            if instruction := os.environ.get("_SKILLM_COMPLETE"):
                from click.shell_completion import shell_complete

                return shell_complete(
                    self, {}, "skillm", "_SKILLM_COMPLETE", instruction
                )
            with self.make_context("skillm", rewrite_confirm_ids(argv)) as ctx:
                code = self.invoke(ctx)
            sys.stdout.flush()
            return code
        except click.exceptions.Exit as request:
            return request.exit_code
        except click.ClickException as error:
            return emit_error(_usage_error(error))
        except CliError as error:
            return emit_error(error)
        except (click.Abort, KeyboardInterrupt):
            return emit_error(CliError(KIND_INTERRUPTED, "interrupted by the user"))
        except BrokenPipeError:
            return _silence_stdout()

    def format_epilog(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        if self.epilog:
            formatter.write_paragraph()
            formatter.write(self.epilog + "\n")
