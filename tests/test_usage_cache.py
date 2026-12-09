"""Slice 15: the dashboard's speed and progress (R25, R45).

The cheap line filter gives the counts of a full parse; the usage cache gives the
results of a cold read; one read serves the requests that come while it runs; the page
and the terminal are told how far it is. The page part runs its own function in node.
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import usage_fixtures as fx
from conftest import HomeEnv
from seam import skillm
from skillm.backend import review as review_api
from skillm.backend.usage import progress as usage_progress
from skillm.backend.usage import readers as usage_readers
from skillm.dashboard import app as dashboard_app_api
from test_dashboard import running

CC_PROJECTS = "projects/proj"


def collected(use_cache: bool = False) -> tuple[list[Any], dict[str, Any]]:
    """Every use and the figures of the header, in an order that can be compared."""
    data = usage_readers.usage_collect(use_cache=use_cache)
    uses = sorted((u.skill, u.harness, u.session, u.when) for u in data.uses)
    return uses, review_api.usage_header(data.stats)


def add_tricky_lines(home: Path) -> None:
    """Transcript lines the filter must not lose: a first line with no session id, a
    command after whitespace, a Windows path, and lines it may skip."""
    fx.write_lines(
        home / ".claude" / CC_PROJECTS / "tricky.jsonl",
        [
            json.dumps({"type": "summary", "summary": "no session id here"}),
            fx.claude_user_text("2026-12-02T10:00:00.000Z", "x"),
            json.dumps(
                {
                    "type": "user",
                    "sessionId": "late-id",
                    "timestamp": "2026-12-02T10:01:00.000Z",
                    "message": {"role": "user", "content": "\n  /alpha now"},
                }
            ),
            fx.claude_tool_use(
                "2026-12-02T10:02:00.000Z", "Read", file_path="C:\\s\\beta\\SKILL.md"
            ),
            fx.claude_tool_use("2026-12-02T10:03:00.000Z", "Bash", command="ls /x"),
            fx.claude_user_text("2026-12-02T10:04:00.000Z", "not /alpha at the start"),
            '{"type": "user", "truncated": ',
            '["a", "list"]',
            fx.claude_user_blocks(
                "2026-12-02T10:05:00.000Z", [{"type": "text", "text": "\t/zeta go"}]
            ),
        ],
    )
    shell = {"command": ["cat", "/s/theta/SKILL.md"]}
    fx.write_lines(  # the other call kinds, and a user line of the older format
        home / ".codex" / "sessions" / "2026" / "12" / "06" / "rollout-tricky.jsonl",
        [
            json.dumps({"payload": {"type": "custom_tool_call", "input": "skillm path eta"}}),
            json.dumps({"payload": {"type": "local_shell_call", "action": shell}}),
            json.dumps({"type": "message", "role": "user", "content": "use $iota"}),
        ],
    )


class TestLineFilter:
    def test_the_filter_gives_the_counts_of_a_full_parse_r25(
        self, usage_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        add_tricky_lines(usage_home.home)
        monkeypatch.setattr(skillm, "USAGE_LINE_FILTER", False)
        full = collected()
        monkeypatch.setattr(skillm, "USAGE_LINE_FILTER", True)
        assert collected() == full
        names = {use[0] for use in full[0]}
        assert {"alpha", "beta", "zeta", "eta", "theta", "iota"} <= names

    def test_the_session_id_of_a_late_line_is_still_found_r25(self, usage_home: HomeEnv) -> None:
        add_tricky_lines(usage_home.home)
        data = usage_readers.usage_collect(use_cache=False)
        assert "late-id" in data.stats.claude_session_ids

    def test_a_line_without_a_marker_is_not_parsed_r25(
        self, usage_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        parsed = []
        real = json.loads

        def counting(text: Any, *args: Any, **kw: Any) -> Any:
            parsed.append(1)
            return real(text, *args, **kw)

        monkeypatch.setattr(skillm, "USAGE_LINE_FILTER", False)
        monkeypatch.setattr(json, "loads", counting)
        usage_readers.usage_collect(use_cache=False)
        every_line = len(parsed)
        parsed.clear()
        monkeypatch.setattr(skillm, "USAGE_LINE_FILTER", True)
        usage_readers.usage_collect(use_cache=False)
        assert 0 < len(parsed) < every_line

    def test_a_truncated_line_is_still_counted_as_malformed_r25b(self, usage_home: HomeEnv) -> None:
        before = usage_readers.usage_collect(use_cache=False).stats.bad_lines
        path = usage_home.home / ".claude" / CC_PROJECTS / "cut.jsonl"
        fx.write_lines(path, [fx.claude_tool_use("2026-12-01T10:00:00Z", "Bash")])
        with open(path, "a", encoding="utf-8") as handle:
            handle.write('{"type": "assistant", "message": {"content": [')
        assert usage_readers.usage_collect(use_cache=False).stats.bad_lines == before + 1


def cache_file(env: HomeEnv) -> Path:
    return env.skillm_dir / "usage-cache.json"


class TestUsageCache:
    def test_a_warm_read_equals_a_cold_one_and_opens_no_session_file_r45(
        self, usage_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        add_tricky_lines(usage_home.home)
        cold = collected(use_cache=False)
        assert collected(use_cache=True) == cold  # fills the cache
        assert cache_file(usage_home).is_file()
        readers = []
        for name in ("_read_claude_transcript", "_read_codex_session"):
            real = getattr(skillm, name)
            monkeypatch.setattr(
                skillm, name, lambda *a, _real=real, **k: readers.append(a) or _real(*a)
            )
        assert collected(use_cache=True) == cold
        assert readers == []

    def test_a_changed_file_is_read_again_r45(self, usage_home: HomeEnv) -> None:
        collected(use_cache=True)
        path = usage_home.home / ".claude" / CC_PROJECTS / "session-b.jsonl"
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(fx.claude_tool_use("2026-12-03T09:00:00Z", "Skill", skill="beta"))
            handle.write("\n")
        warm = collected(use_cache=True)
        assert warm == collected(use_cache=False)
        assert "beta" in {use[0] for use in warm[0] if use[1] == "claude"}

    def test_the_cache_drops_files_that_are_gone_r45(self, usage_home: HomeEnv) -> None:
        collected(use_cache=True)
        stored = json.loads(cache_file(usage_home).read_text())["files"]
        assert len(stored) == 5  # two transcripts and three sessions
        gone = usage_home.home / ".claude" / CC_PROJECTS / "session-b.jsonl"
        gone.unlink()
        warm = collected(use_cache=True)
        assert warm == collected(use_cache=False)
        left = json.loads(cache_file(usage_home).read_text())["files"]
        assert len(left) == 4
        assert not [key for key in left if key.endswith("session-b.jsonl")]

    def test_the_cache_file_is_owner_only_and_leaves_no_temporary_r45(
        self, usage_home: HomeEnv
    ) -> None:
        collected(use_cache=True)
        assert cache_file(usage_home).stat().st_mode & 0o777 == 0o600
        assert [p.name for p in usage_home.skillm_dir.iterdir()] == ["usage-cache.json"]

    @pytest.mark.parametrize(
        "damage",
        [
            "not json at all",
            "[1, 2]",
            json.dumps({"version": 99, "files": {}}),
            json.dumps({"version": 1, "files": "no"}),
            json.dumps({"version": 1, "files": {"/x": {"size": "big"}}}),
        ],
    )
    def test_a_corrupt_or_foreign_cache_is_ignored_and_rebuilt_r45(
        self, usage_home: HomeEnv, damage: str
    ) -> None:
        cold = collected(use_cache=False)
        usage_home.skillm_dir.mkdir(parents=True)
        cache_file(usage_home).write_text(damage)
        assert collected(use_cache=True) == cold
        rebuilt = json.loads(cache_file(usage_home).read_text())
        assert rebuilt["version"] == usage_readers.USAGE_CACHE_VERSION
        assert len(rebuilt["files"]) == 5

    def test_an_entry_of_another_file_state_is_not_trusted_r45(self, usage_home: HomeEnv) -> None:
        collected(use_cache=True)
        document = json.loads(cache_file(usage_home).read_text())
        for entry in document["files"].values():
            entry["uses"] = [["planted", "2026-01-01T00:00:00+00:00"]]
            entry["size"] += 1  # the file is not the one the entry was made for
        cache_file(usage_home).write_text(json.dumps(document))
        assert "planted" not in {use[0] for use in collected(use_cache=True)[0]}

    @pytest.mark.parametrize(
        "uses", [[["planted", "2026-01-01T00:00:00"]], [[7, "2026-01-01T00:00:00Z"]]]
    )
    def test_an_entry_a_cold_read_cannot_give_is_not_trusted_r45(
        self, usage_home: HomeEnv, uses: list[Any]
    ) -> None:
        cold = collected(use_cache=False)
        collected(use_cache=True)
        document = json.loads(cache_file(usage_home).read_text())
        for entry in document["files"].values():
            entry["uses"] = uses  # a time without a zone, a name that is no text
        cache_file(usage_home).write_text(json.dumps(document))
        assert collected(use_cache=True) == cold

    def test_no_cache_reads_every_file_and_writes_nothing_r45(self, usage_home: HomeEnv) -> None:
        collected(use_cache=True)
        document = json.loads(cache_file(usage_home).read_text())
        for entry in document["files"].values():
            entry["uses"] = [["planted", "2026-01-01T00:00:00+00:00"]]
        planted = json.dumps(document)
        cache_file(usage_home).write_text(planted)
        result = usage_home.run("dashboard", "--json", "--no-cache")
        assert result.returncode == 0, result.stderr
        assert "planted" not in result.stdout
        assert cache_file(usage_home).read_text() == planted  # read nor written

    def test_the_dashboard_command_fills_the_cache_r45(self, usage_home: HomeEnv) -> None:
        assert not cache_file(usage_home).exists()
        first = usage_home.run("dashboard", "--json")
        assert first.returncode == 0, first.stderr
        assert cache_file(usage_home).is_file()
        second = usage_home.run("dashboard", "--json")
        assert json.loads(second.stdout)["usage"] == json.loads(first.stdout)["usage"]

    def test_a_skillm_folder_that_is_a_link_gets_no_cache_r45(self, usage_home: HomeEnv) -> None:
        elsewhere = usage_home.scratch / "elsewhere"
        elsewhere.mkdir()
        (usage_home.home / ".agents").mkdir(exist_ok=True)
        usage_home.skillm_dir.symlink_to(elsewhere)
        assert collected(use_cache=True) == collected(use_cache=False)
        assert list(elsewhere.iterdir()) == []

    def test_an_unreadable_file_is_skipped_and_not_cached_r25b(self, usage_home: HomeEnv) -> None:
        if os.geteuid() == 0:
            pytest.skip("root reads every file")
        path = usage_home.home / ".claude" / CC_PROJECTS / "session-b.jsonl"
        path.chmod(0)
        try:
            data = usage_readers.usage_collect(use_cache=True)
        finally:
            path.chmod(0o644)
        assert data.stats.skipped == 1
        stored = json.loads(cache_file(usage_home).read_text())["files"]
        assert not [key for key in stored if key.endswith("session-b.jsonl")]


class TestProgress:
    def test_the_text_says_how_far_with_spaced_thousands_r45(self) -> None:
        progress = usage_progress.Progress()
        progress.update("Reading sessions", 4200, 13377)
        assert progress.text() == "Reading sessions: 4 200 of 13 377"
        progress.update("Listing session files")
        assert progress.text() == "Listing session files"
        assert progress.document()["running"] is True
        progress.finish()
        assert progress.document()["text"] == ""

    def test_a_read_reports_every_file_r45(self, usage_home: HomeEnv) -> None:
        seen: list[tuple[str, int, int]] = []

        class Recording(usage_progress.Progress):
            def update(self, label: str, done: int = 0, total: int = 0) -> None:
                seen.append((label, done, total))
                super().update(label, done, total)

        usage_readers.usage_collect(use_cache=False, progress=Recording())
        reading = [s for s in seen if s[0] == "Reading sessions"]
        assert reading[0] == ("Reading sessions", 0, 5)
        assert reading[-1] == ("Reading sessions", 5, 5)
        assert [s[1] for s in reading] == sorted(s[1] for s in reading)

    def test_the_terminal_line_exists_only_on_a_terminal_r45(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(sys.stderr, "isatty", lambda: False)
        assert usage_progress.stderr_progress_sink() is None
        monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
        sink = usage_progress.stderr_progress_sink()
        assert sink is not None
        progress = usage_progress.Progress(sink)
        progress.update("Reading sessions", 5, 5)
        progress.finish()
        written = capsys.readouterr().err
        assert "Reading sessions: 5 of 5" in written
        assert written.endswith("\r\x1b[K")

    def test_the_command_prints_no_progress_without_a_terminal_r45(
        self, usage_home: HomeEnv
    ) -> None:
        result = usage_home.run("dashboard", "--json", "--no-cache")
        assert "Reading sessions" not in result.stderr


@pytest.fixture
def slow_read(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`usage_collect` held open at its first file until the test lets it go."""
    state: dict[str, Any] = {
        "calls": 0,
        "entered": threading.Event(),
        "release": threading.Event(),
    }
    real = usage_readers.usage_collect

    def held(*args: Any, **kwargs: Any) -> Any:
        state["calls"] += 1
        progress = kwargs["progress"]
        progress.update("Reading sessions", 1, 2)
        state["entered"].set()
        assert state["release"].wait(30)
        return real(*args, **kwargs)

    monkeypatch.setattr(skillm, "usage_collect", held)
    return state


class TestServedProgress:
    def test_the_progress_is_token_checked_and_knows_its_tabs_r45(
        self, usage_home: HomeEnv
    ) -> None:
        with running() as client:
            assert client.call("GET", "/api/progress", token=None)[0] == 403
            assert client.call("GET", "/api/progress", token="x" * 43)[0] == 403
            idle = client.get("/api/progress?task=review")
            assert idle["running"] is False
            assert client.call("GET", "/api/progress?task=nothing")[0] == 404
            assert client.call("POST", "/api/progress", {})[0] == 405

    def test_the_page_can_see_how_far_the_data_is_while_it_builds_r45(
        self, usage_home: HomeEnv, slow_read: dict[str, Any]
    ) -> None:
        with running() as client:
            answer: list[Any] = []
            worker = threading.Thread(target=lambda: answer.append(client.rows()))
            worker.start()
            assert slow_read["entered"].wait(30)
            seen = client.get("/api/progress?task=review")
            assert seen["running"] is True
            assert seen["text"] == "Reading sessions: 1 of 2"
            assert client.get("/api/progress?task=skills")["running"] is False
            slow_read["release"].set()
            worker.join(30)
            assert answer
            assert client.get("/api/progress?task=review")["running"] is False

    def test_requests_during_a_read_share_it_r45(
        self, usage_home: HomeEnv, slow_read: dict[str, Any]
    ) -> None:
        with running() as client:
            answers: list[Any] = []

            def ask() -> None:
                answers.append(client.get("/api/data")["usage"])

            workers = [threading.Thread(target=ask) for _ in range(3)]
            workers[0].start()
            assert slow_read["entered"].wait(30)
            for worker in workers[1:]:
                worker.start()
            time.sleep(0.3)  # the others are waiting for the read, not starting one
            slow_read["release"].set()
            for worker in workers:
                worker.join(30)
            assert slow_read["calls"] == 1
            assert len(answers) == 3 and answers[0] == answers[1] == answers[2]

    def test_a_failed_read_reaches_every_waiter_and_the_next_request_retries_r45(
        self, usage_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken(*args: Any, **kwargs: Any) -> Any:
            raise PermissionError(13, "Permission denied")

        real = usage_readers.usage_collect
        monkeypatch.setattr(skillm, "usage_collect", broken)
        with running() as client:
            warnings = client.get("/api/data")["warnings"]
            assert any("cannot be listed" in w for w in warnings)
            monkeypatch.setattr(skillm, "usage_collect", real)
            assert client.get("/api/data")["usage"]["claude_transcripts"] == 2

    def test_the_skills_tab_reports_its_rows_r45(
        self, spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with running() as client:
            app = client.server.app
            told: list[str] = []
            real = app.progress[dashboard_app_api.PROGRESS_SKILLS].update

            def spy(label: str, done: int = 0, total: int = 0) -> None:
                told.append(f"{label} {done}/{total}")
                real(label, done, total)

            monkeypatch.setattr(app.progress[dashboard_app_api.PROGRESS_SKILLS], "update", spy)
            rows = client.get("/api/skills")["skills"]
            assert f"Building skill rows {len(rows)}/{len(rows)}" in told
            assert told[0] == "Listing skill folders 0/0"
            assert client.get("/api/progress?task=skills")["running"] is False


# --- The page ---

PAGE_STUBS = (
    """
const timers = [];
const box = { textContent: 'Loading.' };
let lastPath = null;
"""
    "let reply = { ok: true, status: 200, json: { running: true, "
    "text: 'Reading sessions: 4 200 of 13 377' } };\n"
    """async function api(path) { lastPath = path; return reply; }
const document = { getElementById: (id) => (id === 'loading' ? box : null) };
let now = 0;
Date.now = () => now;
function setInterval(fn, ms) { timers.push({ fn, ms, live: true }); return timers.length - 1; }
function clearInterval(id) { timers[id].live = false; }
"""
)


def run_node(page: str, body: str) -> Any:
    head = page.index("function watchProgress")
    tail = page.index("async function load()")
    script = PAGE_STUBS + page[head:tail] + body
    out = subprocess.run(
        [shutil.which("node") or "node", "-e", script],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return json.loads(out)


@pytest.mark.skipif(shutil.which("node") is None, reason="no node to run it")
class TestPageProgress:
    def test_the_page_shows_what_the_server_is_doing_r45(self, usage_home: HomeEnv) -> None:
        with running() as client:
            page = client.call("GET", "/")[2].decode()
        body = """
        (async () => {
          const stop = watchProgress('skills');
          await new Promise((r) => setImmediate(r));
          const first = box.textContent;
          now = 2400;
          await timers[0].fn();
          const later = box.textContent;
          reply = { ok: true, status: 200, json: { running: false, text: '' } };
          now = 3000;
          await timers[0].fn();
          const idle = box.textContent;
          stop();
          now = 5000;
          reply = { ok: true, status: 200, json: { running: true, text: 'late' } };
          await timers[0].fn();
          process.stdout.write(JSON.stringify({
            first, later, idle, after: box.textContent, interval: timers[0].ms,
            live: timers[0].live, path: lastPath,
          }));
        })();
        """
        seen = run_node(page, body)
        assert seen["first"] == "Reading sessions: 4 200 of 13 377"  # no bare Loading
        assert seen["later"] == "Reading sessions: 4 200 of 13 377 (2 s)"
        assert seen["idle"] == "Loading (3 s)"  # the server has nothing to say yet
        assert seen["after"] == "Loading (3 s)"  # stopped: a late answer is dropped
        assert seen["interval"] <= 1000  # never a static text for more than a second
        assert seen["live"] is False
        assert seen["path"] == "/api/progress?task=skills"

    def test_every_tab_loads_through_the_progress_watch_r45(self, usage_home: HomeEnv) -> None:
        with running() as client:
            page = client.call("GET", "/")[2].decode()
        for task, loader in (
            ("review", "async function load()"),
            ("skills", "async function loadSkills()"),
            ("health", "async function loadHealth()"),
        ):
            start = page.index(loader)
            assert f"watchProgress('{task}')" in page[start : start + 400]
        assert '<p id="loading">Loading.</p>' in page
        assert "loading.id = 'loading'" in page
