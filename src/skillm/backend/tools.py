import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any


def _kill(proc: subprocess.Popen[bytes]) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        pass


# Scanner processes: where they come from, and bounded output (R10i)


def find_tool(name: str) -> str | None:
    """The absolute path of `name` found in the absolute directories of PATH only.

    An empty or relative entry never counts, and the current directory is never
    searched, on any system: a skill clone the command runs in must not supply the
    scanner. On Windows the PATHEXT suffixes are tried."""
    suffixes = [""]
    if sys.platform == "win32" and not os.path.splitext(name)[1]:
        suffixes = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").lower().split(";")
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        for suffix in suffixes:
            candidate = os.path.join(entry, name + suffix)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


TOOL_STDOUT_MAX_BYTES = 1024 * 1024
TOOL_STDERR_MAX_BYTES = 256 * 1024
_READ_CHUNK = 64 * 1024


class ToolRunError(Exception):
    """A tool did not run to its end within its limits: it could not start, ran past
    its time, or printed more than its byte caps; the process group was killed."""


@dataclass(frozen=True)
class ToolRun:
    returncode: int
    stdout: str
    stderr: str


class _Capture(threading.Thread):
    """Read one pipe up to `cap` bytes, keeping the head; `over` is set at the first
    byte past the cap and the reader stops, so the caller can kill the process."""

    def __init__(self, stream: Any, cap: int) -> None:
        super().__init__(daemon=True)
        self.stream = stream
        self.cap = cap
        self.data = bytearray()
        self.over = threading.Event()

    def run(self) -> None:
        try:
            while chunk := self.stream.read1(_READ_CHUNK):
                room = self.cap - len(self.data)
                self.data += chunk[: max(room, 0)]
                if len(chunk) > room:
                    self.over.set()
                    return
        except (OSError, ValueError):
            return


def _wait_for_tool(
    proc: "subprocess.Popen[bytes]",
    readers: Sequence[_Capture],
    timeout: float,
    name: str,
) -> None:
    """Wait for the process; kill its group on the time limit or a byte cap."""
    end = time.monotonic() + timeout
    while True:
        try:
            proc.wait(timeout=0.05)
            for reader in readers:  # a last burst may still be in the pipe
                reader.join(1)
            return
        except subprocess.TimeoutExpired:
            pass
        if any(r.over.is_set() for r in readers):
            _kill(proc)
            proc.wait()
            raise ToolRunError(f"{name} printed more than its output limit")
        if time.monotonic() >= end:
            _kill(proc)
            proc.wait()
            raise ToolRunError(f"{name} did not finish within {timeout:.0f} s")


def _end_tool(proc: "subprocess.Popen[bytes]", readers: Sequence[_Capture]) -> None:
    """Leave no process of the tool behind and wait a bounded time for the pipes.

    The group dies after a byte cap even when the main process already exited (a
    child may still hold a pipe), and after a pipe that stays open for a second. A
    pipe whose reader is still blocked is not closed here: closing it would wait for
    that reader."""
    if any(r.over.is_set() for r in readers):
        _kill(proc)
    for reader in readers:
        reader.join(1)
    if any(r.is_alive() for r in readers):
        _kill(proc)
        for reader in readers:
            reader.join(2)
    for stream, reader in ((proc.stdout, readers[0]), (proc.stderr, readers[1])):
        if stream is not None and not reader.is_alive():
            stream.close()


def run_tool(
    command: Sequence[str], timeout: float, name: str, *, env: Mapping[str, str] | None = None
) -> ToolRun:
    """Run a tool with the caller's environment and no input, reading stdout up to 1
    MiB and stderr up to 256 KiB. A tool that goes past a cap or the time limit is
    killed with its process group and raises ToolRunError; text is decoded leniently,
    since it echoes a hostile skill."""
    try:
        proc = subprocess.Popen(
            list(command),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=os.name == "posix",
        )
    except OSError as exc:
        raise ToolRunError(f"cannot run {name}: {exc}") from exc
    assert proc.stdout is not None and proc.stderr is not None
    readers = [
        _Capture(proc.stdout, TOOL_STDOUT_MAX_BYTES),
        _Capture(proc.stderr, TOOL_STDERR_MAX_BYTES),
    ]
    for reader in readers:
        reader.start()
    try:
        _wait_for_tool(proc, readers, timeout, name)
    finally:
        _end_tool(proc, readers)
    if any(r.over.is_set() for r in readers):
        raise ToolRunError(f"{name} printed more than its output limit")
    out, err = (bytes(r.data).decode("utf-8", "replace") for r in readers)
    return ToolRun(proc.returncode, out, err)
