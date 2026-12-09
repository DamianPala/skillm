"""Slice 18: a working row on the page (R24e, D109).

The page's own script runs in node against the fake DOM of tests/test_dashboard_layout.py
with a fake clock, so the display times are exact: a reported step stays at least 2 s
(0,25 s more for each word past 8) before the next step or the result replaces it, the
row shows a spinner and the seconds elapsed while it works, and the neutral first text
depends on the skill's origin. No test opens a browser or reaches the network.
"""

import json
from collections.abc import Iterator
from typing import Any

import pytest

from conftest import HomeEnv, write_skill
from test_dashboard import Client, cli, running
from test_dashboard_layout import fixture_of, needs_node, run_page
from test_scan_gate import Gate, add_lib_skill

CLOCK = (
    r"""
let nowMs = 1000000;
let seq = 0;
let timers = [];
Date.now = () => nowMs;
"""
    "globalThis.setTimeout = (fn, ms) => { timers.push({ id: ++seq, at: nowMs + "
    "(ms || 0), fn, every: 0 }); return seq; };\n"
    "globalThis.setInterval = (fn, ms) => { timers.push({ id: ++seq, at: nowMs + ms, "
    "fn, every: ms }); return seq; };\n"
    "globalThis.clearTimeout = globalThis.clearInterval = (id) => { timers = "
    "timers.filter((t) => t.id !== id); };\n"
    "const flush = async () => { for (let i = 0; i < 50; i++) await Promise.resolve(); };\n"
    r"""const advance = async (ms) => {
  const end = nowMs + ms;
  for (;;) {
"""
    "    const due = timers.filter((t) => t.at <= end).sort((a, b) => a.at - b.at || "
    "a.id - b.id)[0];\n"
    "    if (!due) break;\n"
    r"""    nowMs = due.at;
    if (due.every) due.at += due.every; else timers = timers.filter((t) => t !== due);
    await due.fn();
    await flush();
  }
  nowMs = end;
  await flush();
};
let progress = { running: false, text: '' };
let release = null;
let result = null;
const changeGate = new Promise((resolve) => { release = resolve; });
let changeNow = false;
fetch = async (path) => {
  const key = path.split('?')[0];
  if (key === '/api/progress') return { ok: true, status: 200, json: async () => progress };
  if (key === '/api/change') {
    if (!changeNow) await changeGate;
    return { ok: true, status: 200, json: async () => result };
  }
  if (key in FIXTURE) return { ok: true, status: 200, json: async () => FIXTURE[key] };
  throw new Error('no fixture for ' + key);
};
"""
    "const rowOf = (name) => byTag(app(), 'tr').find((r) => byClass(r, 'name').some("
    "(n) => textOf(n).startsWith(name)));\n"
    "const press = (name, label) => byTag(rowOf(name), 'button').find("
    "(b) => textOf(b) === label).click();\n"
    r"""const shown = (name) => {
  const row = rowOf(name);
  const msg = byClass(row, 'msg')[0];
  return {
    text: msg ? textOf(msg) : '',
    step: byClass(row, 'step').map(textOf)[0] || null,
    spins: byClass(row, 'spin').length,
    secs: byClass(row, 'secs').map(textOf)[0] || null,
    cls: msg ? msg.className : '',
  };
};
"""
)

REUSED = "stored scan reused, nothing sent, no cost"
LONG_STEP = "one two three four five six seven eight nine ten eleven twelve thirteen"


@pytest.fixture
def served(spec_home: HomeEnv) -> Iterator[Client]:
    with running() as client:
        yield client


@pytest.fixture
def gate(spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch) -> Gate:
    return Gate(spec_home, monkeypatch)


def run(served: Client, fixture: dict[str, Any], result: dict[str, Any], body: str) -> Any:
    driver = CLOCK + "result = " + json.dumps(result) + ";\n" + body
    return run_page(served, fixture, driver)


def library_row(spec_home: HomeEnv, served: Client) -> tuple[dict[str, Any], dict[str, Any]]:
    """The page data with `zeta` in the library (its Skills tab row), and the row the
    change would return."""
    add_lib_skill(spec_home, "zeta")
    cli(spec_home, "install", "zeta", "--yes", "--force")
    served.change("zeta", "library")
    fixture = fixture_of(served)
    row = next(r for r in fixture["/api/skills"]["skills"] if r["name"] == "zeta")
    assert row["tier"] == "library" and row["origin"] == "third-party"
    return fixture, dict(row, tier="installed")


SKILLS_TAB = "tab('skills').click(); await flush();\n"


def done(row: dict[str, Any], steps: list[str], message: str) -> dict[str, Any]:
    return {
        "status": "done",
        "message": message,
        "notes": [],
        "steps": steps,
        "row": row,
    }


class TestStepMinimum:
    @needs_node
    def test_a_step_stays_two_seconds_and_the_result_waits_for_it_r24e(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        fixture, row = library_row(spec_home, served)
        final = "'zeta' is installed; stored scan reused, nothing sent"
        seen = run(
            served,
            fixture,
            done(row, [REUSED], final),
            SKILLS_TAB
            + """
            changeNow = true;
            press('zeta', 'installed'); await flush();
            const start = shown('zeta');
            await advance(1900);
            const almost = shown('zeta');
            await advance(200);
            const end = shown('zeta');
            process.stdout.write(JSON.stringify({ start, almost, end }));
            """,
        )
        assert seen["start"]["step"] == REUSED and seen["start"]["spins"] == 1
        assert seen["almost"]["step"] == REUSED and seen["almost"]["secs"] == "1 s"
        assert seen["end"]["text"] == final and seen["end"]["spins"] == 0
        assert "working" not in seen["end"]["cls"]

    @needs_node
    def test_each_word_past_eight_adds_a_quarter_second_r24e(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        fixture, row = library_row(spec_home, served)
        assert len(LONG_STEP.split()) == 13  # 5 words over: 2 s and 1,25 s
        seen = run(
            served,
            fixture,
            done(row, [LONG_STEP], "'zeta' is installed"),
            SKILLS_TAB
            + """
            changeNow = true;
            press('zeta', 'installed'); await flush();
            await advance(3200);
            const before = shown('zeta');
            await advance(100);
            const after = shown('zeta');
            process.stdout.write(JSON.stringify({ before, after }));
            """,
        )
        assert seen["before"]["step"] == LONG_STEP
        assert seen["after"]["text"] == "'zeta' is installed"

    @needs_node
    def test_polled_steps_queue_and_the_result_waits_behind_them_r24e(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        add_lib_skill(spec_home, "zeta")
        cli(spec_home, "install", "zeta", "--yes", "--force")
        fixture = fixture_of(served)
        row = next(r for r in fixture["/api/data"]["rows"] if r["name"] == "zeta")
        assert row["tier"] == "installed" and row["origin"] == "third-party"
        seen = run(
            served,
            fixture,
            done(
                dict(row, tier="shelved", shelf="web"),
                ["step one", "step two"],
                "shelved",
            ),
            """
            press('zeta', 'shelved'); await flush();
"""
            "            byTag(rowOf('zeta'), 'input').find((i) => i.placeholder === "
            "'or a new topic').value = 'web';\n"
            """            press('zeta', 'Shelve'); await flush();
            const placeholder = shown('zeta');
            progress = { running: true, text: 'step one' };
            await advance(500);
            const first = shown('zeta');
            progress = { running: true, text: 'step two' };
            await advance(1000);
            const queued = shown('zeta');       // 1 s into step one
            await advance(1100);
            const second = shown('zeta');       // step one had its 2 s (shown at 0,5 s)
            release();
            await advance(1000);
            const waiting = shown('zeta');      // step two has had 1 s of its 2
            await advance(1000);
            const last = shown('zeta');
"""
            "            process.stdout.write(JSON.stringify({ placeholder, first, queued, second, "
            "waiting, last }));\n"
            "            ",
        )
        assert seen["placeholder"]["step"] == "Checking the stored scan\u2026"
        assert seen["first"]["step"] == "step one"
        assert seen["queued"]["step"] == "step one"
        assert seen["second"]["step"] == "step two"
        assert seen["waiting"]["step"] == "step two"
        assert seen["last"]["text"] == "shelved"

    @needs_node
    def test_an_own_skill_says_working_and_its_result_comes_at_once_r24e(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        write_skill(spec_home.sources / "own" / "mine", "mine", "My own skill.")
        cli(spec_home, "install", "mine")
        fixture = fixture_of(served)
        row = next(r for r in fixture["/api/data"]["rows"] if r["name"] == "mine")
        seen = run(
            served,
            fixture,
            done(dict(row, tier="library"), [], "'mine' is in the library"),
            """
            press('mine', 'library'); await flush();
            const start = shown('mine');
            release(); await flush();
            const end = shown('mine');
            process.stdout.write(JSON.stringify({ start, end }));
            """,
        )
        assert seen["start"]["step"] == "Working…" and seen["start"]["spins"] == 1
        assert seen["end"]["text"] == "'mine' is in the library"


class TestWorkingIndicator:
    @needs_node
    def test_the_row_has_a_spinner_and_counts_the_seconds_r24e(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        fixture, row = library_row(spec_home, served)
        seen = run(
            served,
            fixture,
            done(row, [], "'zeta' is installed"),
            SKILLS_TAB
            + """
            press('zeta', 'installed'); await flush();
            const marks = [shown('zeta')];
            for (const ms of [3000, 4000, 5000]) { await advance(ms); marks.push(shown('zeta')); }
            process.stdout.write(JSON.stringify(marks));
            """,
        )
        assert [m["secs"] for m in seen] == ["0 s", "3 s", "7 s", "12 s"]
        assert all(m["spins"] == 1 and "working" in m["cls"] for m in seen)

    @needs_node
    def test_the_skills_panel_shows_the_same_working_row_r24e(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        fixture, _ = library_row(spec_home, served)
        skill = next(r for r in fixture["/api/skills"]["skills"] if r["name"] == "zeta")
        final = "'zeta' is installed; stored scan reused, nothing sent"
        seen = run(
            served,
            fixture,
            done(dict(skill, tier="installed"), [REUSED], final),
            SKILLS_TAB
            + """
            changeNow = true;
            press('zeta', 'installed'); await flush();
            const start = shown('zeta');
            await advance(1900);
            const almost = shown('zeta');
            await advance(200);
            const end = shown('zeta');
            process.stdout.write(JSON.stringify({ start, almost, end }));
            """,
        )
        assert seen["start"]["step"] == REUSED and seen["start"]["spins"] == 1
        assert seen["almost"]["step"] == REUSED
        assert seen["end"]["text"] == final and seen["end"]["spins"] == 0

    def test_the_spinner_stops_for_reduced_motion_r24e(self, served: Client) -> None:
        page = served.call("GET", "/")[2].decode()
        block = page[page.index("@media (prefers-reduced-motion: reduce)") :]
        assert ".spin { animation: none; }" in block.split("}", 2)[0] + "}"
        assert "@keyframes spin" in page and "animation: spin" in page
