"""Run the CLI with stdout on a terminal, to test the text view.

In a pipe every command with a JSON result prints JSON (O2c), so the prose of a result
is only reachable at a terminal. `run_text` gives the child a pseudo-terminal for
stdout; stdin and stderr stay pipes, so errors are still the JSON object of F2b.
"""

import os
import subprocess

import pytest

import seam
from conftest import HomeEnv


def run_text(env: HomeEnv, *args: str) -> subprocess.CompletedProcess[str]:
    # `pty` is POSIX only: imported here, so the test modules still load elsewhere
    if os.name != "posix":
        pytest.skip("the text view needs a pseudo-terminal")
    import pty

    master, slave = pty.openpty()
    try:
        proc = subprocess.Popen(
            [*seam.CLI, *args],
            env={**env.env, "COLUMNS": "80", "NO_COLOR": "1"},
            cwd=env.home,
            stdin=subprocess.DEVNULL,
            stdout=slave,
            stderr=subprocess.PIPE,
            text=True,
        )
    finally:
        os.close(slave)
    chunks: list[bytes] = []
    try:
        while True:
            data = os.read(master, 65536)
            if not data:
                break
            chunks.append(data)
    except OSError:  # EIO: the child closed the terminal
        pass
    finally:
        os.close(master)
    _, err = proc.communicate()
    out = b"".join(chunks).decode("utf-8", "replace").replace("\r\n", "\n")
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
