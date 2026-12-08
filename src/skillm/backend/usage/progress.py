import sys
import time
from collections.abc import Callable

PROGRESS_SINK_SECONDS = 0.1  # the terminal line is redrawn at most this often


def _spaced(number: int) -> str:
    return f"{number:,}".replace(",", " ")


class Progress:
    """What a long read is doing and how far (R45): a label, and `done` of `total`.

    The dashboard page polls `document()`; a terminal gets the same text on one
    redrawn line through `sink`, which is given None when the work ends.
    """

    def __init__(self, sink: Callable[[str | None], None] | None = None) -> None:
        self.label = ""
        self.done = 0
        self.total = 0
        self.running = False
        self._sink = sink
        self._drawn = 0.0

    def update(self, label: str, done: int = 0, total: int = 0) -> None:
        self.label, self.done, self.total, self.running = label, done, total, True
        if self._sink is not None:
            now = time.monotonic()
            if now - self._drawn >= PROGRESS_SINK_SECONDS or done == total:
                self._drawn = now
                self._sink(self.text())

    def finish(self) -> None:
        self.running = False
        if self._sink is not None:
            self._sink(None)

    def text(self) -> str:
        if not self.total:
            return self.label
        return f"{self.label}: {_spaced(self.done)} of {_spaced(self.total)}"

    def document(self) -> dict[str, object]:
        label, done, total = self.label, self.done, self.total
        return {
            "running": self.running,
            "label": label,
            "done": done,
            "total": total,
            "text": self.text() if self.running else "",
        }


def stderr_progress_sink() -> Callable[[str | None], None] | None:
    """A redrawn progress line on stderr, or None when stderr is not a terminal."""
    if not sys.stderr.isatty():
        return None

    def sink(text: str | None) -> None:
        sys.stderr.write("\r" + (text or "") + "\x1b[K")
        sys.stderr.flush()

    return sink
