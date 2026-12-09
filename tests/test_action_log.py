"""R26a: the action log writer."""

import json
import threading
from datetime import UTC, datetime

from skillm.backend import paths as paths_module


def _lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class TestAppendActionLog:
    def test_writes_one_json_line_with_the_fields(self, bare_home):
        when = datetime(2026, 12, 5, 12, 30, 0, tzinfo=UTC)
        paths_module.append_action_log(
            "install",
            "alpha",
            "/h/.claude/skills",
            "/h/.agents/sources/own/alpha",
            when,
        )
        records = _lines(paths_module.get_paths().action_log)
        assert records == [
            {
                "time": "2026-12-05T12:30:00+00:00",
                "action": "install",
                "skill": "alpha",
                "folder": "/h/.claude/skills",
                "target": "/h/.agents/sources/own/alpha",
            }
        ]

    def test_creates_the_skillm_folder_inside_the_fake_home(self, bare_home):
        assert not bare_home.skillm_dir.exists()
        paths_module.append_action_log("uninstall", "beta", "f", "t")
        assert paths_module.get_paths().action_log.parent == bare_home.skillm_dir
        assert bare_home.skillm_dir.is_dir()

    def test_appends_and_keeps_earlier_lines(self, bare_home):
        paths_module.append_action_log("install", "a", "f", "t")
        paths_module.append_action_log("shelve", "b", "f", "t")
        records = _lines(paths_module.get_paths().action_log)
        assert [r["action"] for r in records] == ["install", "shelve"]
        assert [r["skill"] for r in records] == ["a", "b"]

    def test_default_time_is_utc_now(self, bare_home):
        paths_module.append_action_log("install", "a", "f", "t")
        stamp = _lines(paths_module.get_paths().action_log)[0]["time"]
        assert datetime.fromisoformat(stamp).utcoffset() == UTC.utcoffset(None)

    def test_non_ascii_names_survive(self, bare_home):
        paths_module.append_action_log("install", "zażółć", "f", "t")
        assert _lines(paths_module.get_paths().action_log)[0]["skill"] == "zażółć"

    def test_concurrent_writers_do_not_interleave(self, bare_home):
        def write(n):
            for i in range(25):
                paths_module.append_action_log("install", f"s{n}-{i}", "f", "x" * 200)

        threads = [threading.Thread(target=write, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(_lines(paths_module.get_paths().action_log)) == 100
