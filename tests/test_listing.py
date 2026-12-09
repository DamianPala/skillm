"""Slice 17: the header's listing lines from the harnesses' newest logs (R24c, R28).

Every log here is synthetic: a Claude Code transcript with `skill_listing` attachments,
a Codex rollout (plain and zstd) with its `### Available skills` catalog, and an
Antigravity conversation database built in the test. No real log is read.
"""

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from conftest import HomeEnv, _zstd_compress, write_skill
from seam import skillm
from skillm.backend import listings as listings_module
from test_dashboard import Client, cli, running


@pytest.fixture
def served(spec_home: HomeEnv) -> Any:
    with running() as client:
        yield client


def aged(path: Path, seconds: int) -> Path:
    """Set the modification time `seconds` after a fixed start (a larger one is newer)."""
    stamp = 1_700_000_000 + seconds
    os.utime(path, (stamp, stamp))
    return path


# --- The three log formats ---


def claude_transcript(
    env: HomeEnv,
    session: str,
    initial: str,
    later: tuple[str, ...] = (),
    *,
    age: int = 100,
    stamp: str = "2026-12-06T10:00:00.000Z",
) -> Path:
    path = env.home / ".claude" / "projects" / "proj" / f"{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)

    def line(content: str, is_initial: bool) -> str:
        attachment = {
            "type": "skill_listing",
            "content": content,
            "isInitial": is_initial,
            "skillCount": content.count("\n- ") + 1,
        }
        return json.dumps(
            {
                "type": "attachment",
                "timestamp": stamp,
                "sessionId": session,
                "attachment": attachment,
            }
        )

    lines = ["not json at all", json.dumps({"type": "user", "message": {}})]
    lines += [line(initial, True)] + [line(text, False) for text in later]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return aged(path, age)


def codex_rollout(
    env: HomeEnv, name: str, catalog: str, *, age: int = 100, zst: bool = False
) -> Path:
    text = (
        "## Skills\nA skill is a folder.\n### Available skills\n"
        + catalog
        + "### How to use skills\n- not a skill: ignore me\n"
    )
    lines = [
        {"timestamp": "2026-12-06T16:00:00Z", "type": "session_meta", "payload": {}},
        {
            "timestamp": "2026-12-06T16:03:00Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": text}],
            },
        },
    ]
    data = ("\n".join(json.dumps(x) for x in lines) + "\n").encode()
    path = env.home / ".codex" / "sessions" / "2026" / "12" / "06"
    path.mkdir(parents=True, exist_ok=True)
    if zst:
        path = path / f"{name}.jsonl.zst"
        path.write_bytes(_zstd_compress(data))
    else:
        path = path / f"{name}.jsonl"
        path.write_bytes(data)
    return aged(path, age)


def antigravity_db(env: HomeEnv, conversation: str, rows: list[bytes], *, age: int = 100) -> Path:
    folder = env.home / ".gemini" / "antigravity-cli" / "conversations"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{conversation}.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE gen_metadata (id INTEGER PRIMARY KEY, data BLOB)")
    con.execute("CREATE TABLE other (secret TEXT)")
    con.execute("INSERT INTO other VALUES ('never read')")
    con.executemany("INSERT INTO gen_metadata (data) VALUES (?)", [(r,) for r in rows])
    con.commit()
    con.close()
    return aged(path, age)


def ag_row(*entries: str) -> bytes:
    body = "".join(f"- {e}\n" for e in entries)
    return b"\x0a\x20junk Available skills:\n" + body.encode() + b"\x12\x03tail"


CLAUDE_LIST = (
    "- alpha: Own skill alpha\n"
    "- shelf-misc: Shelf of misc skills\n"
    "- code-review:code-review: Review a pull request\n"
)
CODEX_LIST = (
    "- alpha: Own skill alpha (file: r0/alpha/SKILL.md)\n"
    "- imagegen: Make images (file: r1/imagegen/SKILL.md)\n"
    "- shelf-misc: Shelf (file: r0/shelf-misc/SKILL.md)\n"
)


class TestClaudeCode:
    def test_the_initial_listing_and_the_additions_after_it_r24c(self, spec_home: HomeEnv) -> None:
        claude_transcript(spec_home, "sess-1", CLAUDE_LIST, ("- later: Added later\n",))
        read = listings_module.read_harness_listing("claude")
        assert read.listing is not None and read.message is None
        found = read.listing
        assert [e.name for e in found.entries] == [
            "alpha",
            "shelf-misc",
            "code-review:code-review",
            "later",
        ]
        assert sum(e.chars for e in found.entries) + found.other_chars == len(CLAUDE_LIST) + len(
            "- later: Added later\n"
        )
        assert found.session == "sess-1" and found.when is not None
        assert found.when.isoformat().startswith("2026-12-06T10:00:00")

    def test_a_newer_initial_listing_replaces_the_older_one_r24c(self, spec_home: HomeEnv) -> None:
        path = claude_transcript(spec_home, "sess-1", "- old: Old\n")
        text = (
            path.read_text()
            + claude_transcript(spec_home, "tmp", "- new: New\n").read_text().splitlines()[2]
            + "\n"
        )
        path.write_text(text)
        listing = listings_module.read_harness_listing("claude").listing
        assert listing is not None
        names = [e.name for e in listing.entries]
        assert names == ["new"]

    def test_the_newest_file_without_a_listing_is_walked_past_r24c(
        self, spec_home: HomeEnv
    ) -> None:
        claude_transcript(spec_home, "sess-old", "- kept: In the older file\n", age=10)
        bare = spec_home.home / ".claude" / "projects" / "proj" / "sess-new.jsonl"
        bare.write_text(json.dumps({"type": "user", "message": {}}) + "\n")
        aged(bare, 500)
        read = listings_module.read_harness_listing("claude")
        assert read.listing is not None and read.listing.session == "sess-old"

    def test_only_the_newest_file_with_a_listing_is_read_r24c(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for n in range(5):
            claude_transcript(bare_home, f"s{n}", f"- e{n}: x\n", age=n)
        opened: list[str] = []
        real = listings_module.read_claude_listing
        monkeypatch.setitem(
            listings_module._LISTING_READERS,
            "claude",
            lambda p: (opened.append(p.stem), real(p))[1],
        )
        read = listings_module.read_harness_listing("claude")
        assert opened == ["s4"] and read.listing is not None

    def test_an_unchanged_transcript_is_parsed_once_and_a_changed_one_again_r24c(
        self, bare_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = claude_transcript(bare_home, "live", "- one: First\n", age=10)
        parsed: list[str] = []
        real = listings_module._claude_listing_lines
        monkeypatch.setattr(
            skillm,
            "_claude_listing_lines",
            lambda p: (parsed.append(p.stem), real(p))[1],
        )
        listings_module._CLAUDE_LISTING_CACHE.clear()
        first = listings_module.read_harness_listing("claude")
        second = listings_module.read_harness_listing("claude")
        assert parsed == ["live"]  # the second page load reads no transcript
        assert second.listing == first.listing and first.listing is not None
        assert [e.name for e in first.listing.entries] == ["one"]
        claude_transcript(bare_home, "live", "- one: First\n- two: Second\n", age=20)
        third = listings_module.read_harness_listing("claude")
        assert parsed == ["live", "live"]
        assert third.listing is not None
        assert [e.name for e in third.listing.entries] == ["one", "two"]
        assert path.is_file()

    def test_a_transcript_of_the_same_size_but_a_newer_time_is_read_again_r24c(
        self, bare_home: HomeEnv
    ) -> None:
        claude_transcript(bare_home, "live", "- aaa: Same size\n", age=10)
        listings_module._CLAUDE_LISTING_CACHE.clear()
        before = listings_module.read_harness_listing("claude").listing
        claude_transcript(bare_home, "live", "- bbb: Same size\n", age=20)
        after = listings_module.read_harness_listing("claude").listing
        assert before is not None and after is not None
        assert [e.name for e in before.entries] == ["aaa"]
        assert [e.name for e in after.entries] == ["bbb"]

    def test_no_transcript_says_no_session_yet_r24c(self, bare_home: HomeEnv) -> None:
        read = listings_module.read_harness_listing("claude")
        assert read.listing is None and "no session yet" in (read.message or "")


class TestCodex:
    def test_the_catalog_runs_to_the_next_heading_r24c(self, spec_home: HomeEnv) -> None:
        codex_rollout(spec_home, "rollout-1", CODEX_LIST)
        found = listings_module.read_harness_listing("codex").listing
        assert found is not None
        assert [e.name for e in found.entries] == ["alpha", "imagegen", "shelf-misc"]
        assert "not a skill" not in "".join(e.name for e in found.entries)
        assert found.session == "rollout-1"
        assert found.when is not None and found.when.hour == 16 and found.when.minute == 3
        heading = len("### Available skills\n")
        assert sum(e.chars for e in found.entries) + found.other_chars == heading + len(CODEX_LIST)

    def test_a_quoted_heading_before_the_catalog_is_skipped_r24c(self, spec_home: HomeEnv) -> None:
        path = codex_rollout(spec_home, "rollout-q", CODEX_LIST)
        quoted = {
            "timestamp": "2026-12-06T16:01:00Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "developer",
                "content": [
                    {
                        "type": "input_text",
                        "text": 'the "## Skills" section under "### Available skills".\n'
                        "Each entry includes a name.\n### When to use a skill\n- not one\n",
                    }
                ],
            },
        }
        lines = path.read_text().splitlines()
        path.write_text("\n".join([lines[0], json.dumps(quoted), *lines[1:]]) + "\n")
        found = listings_module.read_harness_listing("codex").listing
        assert found is not None
        assert [e.name for e in found.entries] == ["alpha", "imagegen", "shelf-misc"]

    def test_a_compressed_session_is_read_too_r24c(self, spec_home: HomeEnv) -> None:
        codex_rollout(spec_home, "rollout-2", CODEX_LIST, zst=True)
        found = listings_module.read_harness_listing("codex").listing
        assert found is not None and found.session == "rollout-2"
        assert len(found.entries) == 3

    def test_a_catalog_past_the_first_lines_is_not_searched_r24c(self, spec_home: HomeEnv) -> None:
        path = codex_rollout(spec_home, "rollout-3", CODEX_LIST)
        filler = json.dumps({"type": "event_msg", "payload": {}}) + "\n"
        path.write_text(filler * 40 + path.read_text())
        assert listings_module.read_harness_listing("codex").listing is None


class TestAntigravity:
    def test_the_newest_row_with_the_list_is_read_r24c_r28(self, spec_home: HomeEnv) -> None:
        db = antigravity_db(
            spec_home,
            "conv-1",
            [
                ag_row("old (/h/old/SKILL.md): Old"),
                ag_row(
                    "alpha (/h/.agents/skills/alpha/SKILL.md): Own skill alpha",
                    "browser (/x/browser/SKILL.md): built in",
                ),
                b"a row without the marker",
            ],
        )
        before = (db.read_bytes(), db.stat().st_mtime_ns)
        found = listings_module.read_harness_listing("antigravity").listing
        assert found is not None and found.session == "conv-1"
        assert [e.name for e in found.entries] == ["alpha", "browser"]
        assert (db.read_bytes(), db.stat().st_mtime_ns) == before
        assert sorted(p.name for p in db.parent.iterdir()) == ["conv-1.db"]

    def test_a_newest_row_that_lives_only_in_the_wal_is_read_r24c_r28(
        self, spec_home: HomeEnv
    ) -> None:
        folder = spec_home.home / ".gemini" / "antigravity-cli" / "conversations"
        folder.mkdir(parents=True)
        db = folder / "live.db"
        app = sqlite3.connect(db)  # the running app keeps its connection open
        app.execute("PRAGMA journal_mode=WAL")
        app.execute("PRAGMA wal_autocheckpoint=0")
        app.execute("CREATE TABLE gen_metadata (id INTEGER PRIMARY KEY, data BLOB)")
        app.execute("INSERT INTO gen_metadata (data) VALUES (?)", (ag_row("old (/o): O"),))
        app.commit()
        app.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        newest = ag_row("fresh (/f/SKILL.md): Only in the log")
        app.execute("INSERT INTO gen_metadata (data) VALUES (?)", (newest,))
        app.commit()
        wal = db.with_name("live.db-wal")
        assert wal.stat().st_size > 0
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()}
        try:
            found = listings_module.read_harness_listing("antigravity").listing
            assert found is not None
            assert [e.name for e in found.entries] == ["fresh"]
            after = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()}
            assert after == before  # the original: no write, no new -shm or journal
        finally:
            app.close()

    def count_copies(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
        """The files `skillm` copies, by name; a `-wal` that does not exist is no copy."""
        copied: list[str] = []
        real = listings_module.shutil.copyfile

        def counting(src: Any, dst: Any, **kwargs: Any) -> Any:
            if Path(src).exists():
                copied.append(Path(src).name)
            return real(src, dst, **kwargs)

        monkeypatch.setattr(listings_module.shutil, "copyfile", counting)
        listings_module._ANTIGRAVITY_LISTING_CACHE.clear()
        return copied

    def test_unchanged_databases_are_copied_once_with_and_without_a_list_r24c(
        self, spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        antigravity_db(spec_home, "has", [ag_row("alpha (/a/SKILL.md): A")], age=10)
        antigravity_db(spec_home, "none", [b"a row without the marker"], age=20)
        copied = self.count_copies(monkeypatch)
        first = listings_module.read_harness_listing("antigravity")
        assert sorted(copied) == ["has.db", "none.db"]  # walked past the newest
        second = listings_module.read_harness_listing("antigravity")
        assert sorted(copied) == ["has.db", "none.db"]  # nothing copied again
        assert first.listing is not None and second.listing == first.listing
        assert [e.name for e in first.listing.entries] == ["alpha"]

    def test_a_change_to_the_wal_copies_the_database_again_r24c(
        self, spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        folder = spec_home.home / ".gemini" / "antigravity-cli" / "conversations"
        folder.mkdir(parents=True)
        db = folder / "live.db"
        app = sqlite3.connect(db)
        app.execute("PRAGMA journal_mode=WAL")
        app.execute("PRAGMA wal_autocheckpoint=0")
        app.execute("CREATE TABLE gen_metadata (id INTEGER PRIMARY KEY, data BLOB)")
        insert = "INSERT INTO gen_metadata (data) VALUES (?)"
        app.execute(insert, (ag_row("one (/o): 1"),))
        app.commit()
        aged(db, 100)
        copied = self.count_copies(monkeypatch)
        try:
            first = listings_module.read_harness_listing("antigravity").listing
            assert first is not None and [e.name for e in first.entries] == ["one"]
            assert copied.count("live.db") == 1 and "live.db-wal" in copied
            listings_module.read_harness_listing("antigravity")
            assert copied.count("live.db") == 1  # unchanged: no copy
            app.execute(insert, (ag_row("two (/t): 2"),))
            app.commit()
            third = listings_module.read_harness_listing("antigravity").listing
            assert copied.count("live.db") == 2  # the -wal grew: copied again
            assert third is not None and [e.name for e in third.entries] == ["two"]
        finally:
            app.close()

    def test_the_private_copy_is_deleted_after_the_read_r28(
        self, spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        antigravity_db(spec_home, "conv-1", [ag_row("alpha (/a/SKILL.md): A")])
        made: list[Path] = []
        real = listings_module.tempfile.TemporaryDirectory

        def tracked(*args: Any, **kwargs: Any) -> Any:
            directory = real(*args, **kwargs)
            made.append(Path(directory.name))
            return directory

        monkeypatch.setattr(listings_module.tempfile, "TemporaryDirectory", tracked)
        assert listings_module.read_harness_listing("antigravity").listing is not None
        assert len(made) == 1 and not made[0].exists()

    def test_only_the_gen_metadata_data_column_is_read_r28(
        self, spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        antigravity_db(spec_home, "conv-1", [ag_row("alpha (/a/SKILL.md): A")])
        statements: list[str] = []
        real = sqlite3.connect

        def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            con = real(*args, **kwargs)
            con.set_trace_callback(statements.append)
            return con

        monkeypatch.setattr(sqlite3, "connect", traced)
        assert listings_module.read_harness_listing("antigravity").listing is not None
        assert statements and all("gen_metadata" in s for s in statements)
        assert not any("other" in s for s in statements)

    def test_an_unreadable_database_is_skipped_and_said_r24c(self, spec_home: HomeEnv) -> None:
        antigravity_db(spec_home, "conv-ok", [ag_row("alpha (/a/SKILL.md): A")], age=10)
        bad = spec_home.home / ".gemini" / "antigravity-cli" / "conversations" / "bad.db"
        bad.write_bytes(b"this is not a database" * 50)
        aged(bad, 900)
        read = listings_module.read_harness_listing("antigravity")
        assert read.listing is not None and read.listing.session == "conv-ok"
        assert read.message == "1 unreadable file(s) skipped"

    def test_nothing_that_parses_says_so_r24c(self, spec_home: HomeEnv) -> None:
        bad = antigravity_db(spec_home, "bad", [])
        bad.write_bytes(b"garbage" * 100)
        read = listings_module.read_harness_listing("antigravity")
        assert read.listing is None and "could not be read" in (read.message or "")


class TestLines:
    def line(self, client: Client, harness: str) -> dict[str, Any]:
        lines = client.get("/api/data")["listing"]["lines"]
        return next(x for x in lines if x["harness"] == harness)

    def test_a_harness_with_no_log_says_no_session_yet_r24c(self, served: Client) -> None:
        listing = served.get("/api/data")["listing"]
        assert [x["harness"] for x in listing["lines"]] == [
            "claude",
            "codex",
            "antigravity",
        ]
        assert {x["state"] for x in listing["lines"]} == {"none"}
        assert "no session yet" in listing["lines"][2]["message"]

    def test_managed_and_other_entries_are_split_by_name_r24c(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        cli(spec_home, "install", "alpha")
        claude_transcript(spec_home, "sess-1", CLAUDE_LIST)
        codex_rollout(spec_home, "rollout-1", CODEX_LIST)
        antigravity_db(
            spec_home,
            "conv-1",
            [ag_row("alpha (/a/SKILL.md): A", "built-in (/b/SKILL.md): B")],
        )
        claude = self.line(served, "claude")
        assert claude["state"] == "ok" and claude["session"] == "sess-1"
        assert claude["entries"] == 3
        assert claude["installed"]["entries"] == 1
        assert claude["shelves"]["entries"] == 1
        assert claude["other"]["entries"] == 1
        assert claude["tokens"] == len(CLAUDE_LIST) // 4
        assert claude["time"].startswith("2026-12-06T10:00:00")
        codex = self.line(served, "codex")
        assert (codex["installed"]["entries"], codex["other"]["entries"]) == (1, 1)
        assert codex["shelves"]["entries"] == 1 and "budget_tokens" not in codex
        agy = self.line(served, "antigravity")
        assert (agy["installed"]["entries"], agy["other"]["entries"]) == (1, 1)

    def test_only_skills_in_that_harness_folder_count_as_managed_r24c(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        cli(spec_home, "install", "alpha")
        (spec_home.home / ".claude" / "skills" / "alpha").unlink()  # shared only now
        claude_transcript(spec_home, "sess-1", CLAUDE_LIST)
        codex_rollout(spec_home, "rollout-1", CODEX_LIST)
        assert self.line(served, "claude")["installed"]["entries"] == 0
        assert self.line(served, "codex")["installed"]["entries"] == 1

    def test_the_budget_follows_the_setting_and_warns_from_90_percent_r24c(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        claude_transcript(spec_home, "sess-1", "- big: " + "x" * 27_100 + "\n")
        line = self.line(served, "claude")
        assert line["budget_tokens"] == 30_000 // 4 and line["budget_percent"] == 1
        assert line["near_budget"] is True and line["over_budget"] is False
        claude_transcript(spec_home, "sess-1", "- big: " + "x" * 30_100 + "\n")
        assert self.line(served, "claude")["over_budget"] is True
        (spec_home.home / ".claude" / "settings.json").write_text(
            json.dumps({"skillListingBudgetFraction": 0.02, "other": 1})
        )
        line = self.line(served, "claude")
        assert line["budget_tokens"] == 60_000 // 4 and line["budget_percent"] == 2
        assert line["over_budget"] is False and line["near_budget"] is False

    def test_an_unusable_setting_falls_back_with_a_note_r24c(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        (spec_home.home / ".claude" / "settings.json").write_text(
            json.dumps({"skillListingBudgetFraction": "lots"})
        )
        listing = served.get("/api/data")["listing"]
        assert "default budget" in listing["note"]

    def test_refresh_reads_the_newest_session_again_r24c(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        claude_transcript(spec_home, "sess-1", "- one: 1\n", age=10)
        assert self.line(served, "claude")["session"] == "sess-1"
        claude_transcript(spec_home, "sess-2", "- two: 2\n- three: 3\n", age=900)
        before = served.get("/api/summary")["listing"]["lines"][0]
        assert before["session"] == "sess-1"  # a summary does not read the logs again
        fresh = served.get("/api/listing")
        assert fresh["lines"][0]["session"] == "sess-2"
        assert fresh["lines"][0]["entries"] == 2
        assert served.get("/api/summary")["listing"]["lines"][0]["session"] == "sess-2"

    def test_refresh_needs_the_token_and_is_read_only_r23(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        assert served.call("GET", "/api/listing", token=None)[0] == 403
        assert served.call("POST", "/api/listing", {})[0] == 405
        assert not (spec_home.skillm_dir / "listing.json").exists()

    def test_the_typed_total_is_gone_r24c(self, served: Client) -> None:
        listing = served.get("/api/data")["listing"]
        assert "skills_total_tokens" not in json.dumps(listing)
        page = served.call("GET", "/")[2].decode()
        assert "/context" not in page


def test_a_shelf_and_a_skill_of_a_listing_do_not_need_their_folders_r24c(
    spec_home: HomeEnv,
) -> None:
    write_skill(spec_home.sources / "own" / "tiny", "tiny", "A tiny skill.")
    cli(spec_home, "shelve", "tiny", "--shelf", "web")
    claude_transcript(spec_home, "s", "- shelf-web: Web skills\n- tiny: gone\n")
    rows = [{"name": "tiny", "tier": "shelved", "install_folders": []}]
    document = listings_module.listing_document(
        rows, {"claude": listings_module.read_harness_listing("claude")}
    )
    line = document["lines"][0]  # type: ignore[index]
    assert line["shelves"]["entries"] == 1 and line["other"]["entries"] == 1  # type: ignore[index]
