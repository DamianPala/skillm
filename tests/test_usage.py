"""Usage readers: transcripts, sessions, counts, state and tokens (R25 to R25b, R24)."""

import json
import os
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import usage_fixtures
from conftest import HomeEnv
from seam import skillm
from skillm.backend import discovery as discovery_api
from skillm.backend import tools as tools_api
from skillm.backend.usage import readers as usage_readers

NAMES = ["alpha", "beta", "gamma", "delta", "epsilon"]


def _count(env: HomeEnv, names: list[str] = NAMES):
    data = usage_readers.usage_collect()
    return data, usage_readers.usage_counts(data.uses, names)


class TestClaudeTranscripts:
    def test_counts_every_rule_once_per_session(self, usage_home: HomeEnv) -> None:
        data, counts = _count(usage_home)
        # alpha: two Skill calls in session a (one use) plus one in session b
        assert (counts["alpha"].claude, counts["alpha"].codex) == (2, 1)
        assert counts["gamma"].claude == 1  # shelf call with the name as argument
        assert counts["beta"].claude == 1  # <command-name>/beta</command-name>
        assert counts["delta"].claude == 1  # plain "/delta ..." user text
        assert counts["epsilon"].claude == 1  # Read of epsilon/SKILL.md
        assert data.stats.claude_read == 2

    def test_ignores_what_is_not_a_use(self, usage_home: HomeEnv) -> None:
        data = usage_readers.usage_collect()
        names = {u.skill for u in data.uses if u.harness == "claude"}
        assert names == {"alpha", "beta", "gamma", "delta", "epsilon"}

    def test_a_shelf_call_counts_the_argument_not_the_shelf(self, usage_home: HomeEnv) -> None:
        data = usage_readers.usage_collect()
        assert not [u for u in data.uses if u.skill.startswith("shelf-")]

    def test_last_used_is_the_newest_evidence(self, usage_home: HomeEnv) -> None:
        _, counts = _count(usage_home)
        assert counts["alpha"].last_used == datetime(2026, 12, 5, 8, 0, tzinfo=UTC)
        assert counts["delta"].last_used == datetime(2026, 12, 1, 10, 8, tzinfo=UTC)

    def test_malformed_lines_are_counted_not_fatal(self, usage_home: HomeEnv) -> None:
        data = usage_readers.usage_collect()
        # two in the transcript ("{not json", "[1, 2]"), one in the compressed session
        assert data.stats.bad_lines == 3
        assert data.stats.skipped == 0

    def test_unreadable_transcript_is_skipped_and_counted(self, usage_home: HomeEnv) -> None:
        if os.geteuid() == 0:
            pytest.skip("root reads everything")
        path = usage_home.home / ".claude" / "projects" / "proj" / "session-b.jsonl"
        path.chmod(0)
        try:
            data, counts = _count(usage_home)
        finally:
            path.chmod(0o644)
        assert data.stats.skipped == 1
        assert data.stats.claude_read == 1
        assert counts["alpha"].claude == 1

    def test_subagent_transcripts_fold_into_the_parent_session(self, bare_home: HomeEnv) -> None:
        proj = bare_home.home / ".claude" / "projects" / "p"
        call = {
            "type": "assistant",
            "sessionId": "sid-1",
            "message": {
                "content": [{"type": "tool_use", "name": "Skill", "input": {"skill": "alpha"}}]
            },
        }
        sub = dict(call, isSidechain=True)
        usage_fixtures.write_lines(proj / "sid-1.jsonl", [json.dumps(call)])
        for rel in ("subagents/agent-a.jsonl", "subagents/workflows/w/agent-b.jsonl"):
            usage_fixtures.write_lines(proj / "sid-1" / rel, [json.dumps(sub)])
        data, counts = _count(bare_home, ["alpha"])
        assert data.stats.claude_read == 3
        assert counts["alpha"].claude == 1

    def test_line_without_timestamp_takes_the_file_mtime(self, bare_home: HomeEnv) -> None:
        path = usage_fixtures.write_lines(
            bare_home.home / ".claude" / "projects" / "p" / "s.jsonl",
            [
                '{"type": "assistant", "message": {"content": [{"type": "tool_use",'
                ' "name": "Skill", "input": {"skill": "alpha"}}]}}'
            ],
        )
        os.utime(path, (1_700_000_000, 1_700_000_000))
        _, counts = _count(bare_home, ["alpha"])
        assert counts["alpha"].last_used == datetime.fromtimestamp(1_700_000_000, tz=UTC)


class TestCodexSessions:
    def test_counts_reads_shelf_reads_and_mentions(self, usage_home: HomeEnv) -> None:
        _, counts = _count(usage_home)
        assert counts["gamma"].codex == 1  # skillm path gamma
        assert counts["beta"].codex == 1  # $beta in a user message, twice, once
        assert counts["delta"].codex == 0  # only in the injected instructions

    def test_catalog_sweep_counts_no_read_but_keeps_a_mention(self, usage_home: HomeEnv) -> None:
        data, counts = _count(usage_home, [*NAMES, "skill-03"])
        assert counts["skill-03"].uses == 0
        assert counts["epsilon"].codex == 1  # the owner's own $epsilon
        assert data.stats.catalog_sweeps == 1

    def test_ten_distinct_reads_are_not_a_sweep(self, usage_home: HomeEnv) -> None:
        _, counts = _count(usage_home, ["ten-00", "ten-09"])
        assert counts["ten-00"].codex == counts["ten-09"].codex == 1

    def test_header_counters(self, usage_home: HomeEnv) -> None:
        stats = usage_readers.usage_collect().stats
        assert (stats.codex_read, stats.codex_compressed) == (3, 1)
        text = stats.header()
        assert "2 Claude Code transcripts" in text
        assert "3 Codex sessions (1 compressed)" in text
        assert "skipped 0" in text
        assert "Antigravity usage is not counted" in text

    def test_zstdcat_is_used_without_the_python_module(
        self, usage_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if shutil.which("zstdcat") is None:
            pytest.skip("no zstdcat")
        monkeypatch.setattr(skillm, "_zstd_module", lambda: None)
        data, counts = _count(usage_home)
        assert counts["alpha"].codex == 1
        assert data.stats.codex_compressed == 1

    def test_no_zstd_support_skips_the_compressed_session(
        self, usage_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(skillm, "_zstd_module", lambda: None)
        real_find = tools_api.find_tool
        monkeypatch.setattr(
            skillm,
            "find_tool",
            lambda n: None if n == "zstdcat" else real_find(n),
        )
        data, counts = _count(usage_home)
        assert data.stats.skipped == 1
        assert data.stats.codex_compressed == 0
        assert counts["alpha"].codex == 0

    def test_corrupt_compressed_session_is_skipped(self, usage_home: HomeEnv) -> None:
        day = usage_home.home / ".codex" / "sessions" / "2026" / "12" / "05"
        (day / "rollout-bad.jsonl.zst").write_bytes(b"this is not zstd data")
        data, _ = _count(usage_home)
        assert data.stats.skipped == 1
        assert data.stats.codex_read == 3

    def test_item_completed_mirrors_are_not_read(self, bare_home: HomeEnv) -> None:
        mirror = {
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "item": {
                    "type": "CommandExecution",
                    "command": "cat /p/alpha/SKILL.md",
                },
            },
        }
        usage_fixtures.write_lines(
            bare_home.home / ".codex" / "sessions" / "s.jsonl", [json.dumps(mirror)]
        )
        data, counts = _count(bare_home, ["alpha"])
        assert counts["alpha"].codex == 0
        assert (data.stats.codex_read, data.stats.bad_lines) == (1, 0)

    def test_old_format_lines_without_payload_wrapper(self, bare_home: HomeEnv) -> None:
        usage_fixtures.write_lines(
            bare_home.home / ".codex" / "sessions" / "s.jsonl",
            [
                '{"type": "function_call", "name": "shell", "arguments":'
                ' "{\\"command\\": [\\"cat\\", \\"/p/alpha/SKILL.md\\"]}"}'
            ],
        )
        _, counts = _count(bare_home, ["alpha"])
        assert counts["alpha"].codex == 1


class TestSpecHome:
    def test_one_use_in_each_harness_and_one_compressed_session(self, spec_home: HomeEnv) -> None:
        data, counts = _count(spec_home, ["alpha", "beta"])
        assert (counts["alpha"].claude, counts["alpha"].codex) == (1, 1)
        assert counts["beta"].uses == 0
        assert counts["alpha"].last_used is not None  # the file mtime, no timestamp
        assert data.stats.codex_compressed == 1
        assert data.stats.skipped == 0


class TestStreaming:
    def test_lines_are_parsed_as_they_are_pulled(self) -> None:
        pulled: list[int] = []

        def lines() -> Iterator[str]:
            for i in range(1000):
                pulled.append(i)
                yield '{"a": 1}'

        stats = usage_readers.UsageStats()
        first = next(usage_readers._json_objects(lines(), stats))
        assert first == {"a": 1}
        assert len(pulled) == 1


class TestCounts:
    def _use(self, skill: str, session: str, day: int, harness: str = "claude"):
        return usage_readers.SkillUse(skill, harness, session, datetime(2026, 12, day, tzinfo=UTC))

    def test_aliases_and_one_count_per_session(self) -> None:
        uses = [
            self._use("alpha-dir", "s1", 1),
            self._use("alpha", "s1", 2),
            self._use("alpha", "s2", 3),
            self._use("alpha", "s3", 4, "codex"),
            self._use("unknown", "s1", 5),
        ]
        counts = usage_readers.usage_counts(uses, ["alpha", "beta"], {"alpha-dir": "alpha"})
        assert (counts["alpha"].claude, counts["alpha"].codex) == (2, 1)
        assert counts["alpha"].uses == 3
        assert counts["alpha"].last_used == datetime(2026, 12, 4, tzinfo=UTC)
        assert counts["beta"] == usage_readers.SkillUsage()
        assert "unknown" not in counts


class TestState:
    NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)

    def state(self, used_days: float | None, installed_days: float | None) -> str:
        last = None if used_days is None else self.NOW - timedelta(days=used_days)
        inst = None if installed_days is None else self.NOW - timedelta(days=installed_days)
        return usage_readers.usage_state(last, inst, self.NOW)

    def test_new_wins_under_seven_days(self) -> None:
        assert self.state(None, 6.9) == "new"
        assert self.state(1, 3) == "new"
        assert self.state(None, 7) == "unused"

    def test_active_dormant_unused(self) -> None:
        assert self.state(89, 400) == "active"
        assert self.state(90, 400) == "dormant"
        assert self.state(None, 400) == "unused"
        assert self.state(None, None) == "unused"

    def test_naive_times_are_read_as_utc(self) -> None:
        naive = datetime(2026, 12, 1)
        assert usage_readers.usage_state(naive, None, self.NOW) == "active"


class TestTokens:
    def test_per_tier(self, bare_home: HomeEnv) -> None:
        folder = bare_home.sources / "own" / "alphas"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(
            "---\nname: alphas\ndescription: " + "x" * 80 + "\n---\n", encoding="utf-8"
        )
        skill = discovery_api.find_skill(folder)
        assert skill is not None
        idle, _ = discovery_api.estimate_tokens(skill)
        assert usage_readers.usage_tokens(skill, "installed") == (idle, None)
        # the bare name, as a shelf lists it (R13): 6 chars, 1 token, not "- alphas"
        assert usage_readers.usage_tokens(skill, "shelved") == (1, idle)
        assert usage_readers.usage_tokens(skill, "library") == (None, idle)


def test_usage_collect_on_a_home_without_logs(bare_home: HomeEnv) -> None:
    data = usage_readers.usage_collect()
    assert data.uses == []
    assert data.stats == usage_readers.UsageStats()
    assert Path(bare_home.home).is_dir()
