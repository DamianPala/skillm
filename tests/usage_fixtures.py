"""Transcript and session fixtures for the usage readers (R25 to R25b).

Line shapes follow Claude Code transcripts and Codex session logs as the spec and
public documentation describe them. They are assumptions until checked against a real
sample; the field paths live in the "Assumed formats" constants of skillm.py.
"""

import json
from pathlib import Path

TEXT_ALPHA_MD = "/home/owner/.claude/skills/alpha/SKILL.md"


def _line(**fields: object) -> str:
    return json.dumps(fields)


def claude_tool_use(when: str, name: str, **tool_input: object) -> str:
    return _line(
        type="assistant",
        timestamp=when,
        message={
            "role": "assistant",
            "content": [{"type": "tool_use", "name": name, "input": tool_input}],
        },
    )


def claude_user_text(when: str, text: str) -> str:
    return _line(type="user", timestamp=when, message={"role": "user", "content": text})


def claude_user_blocks(when: str, blocks: list[dict]) -> str:
    return _line(
        type="user", timestamp=when, message={"role": "user", "content": blocks}
    )


def write_lines(path: Path, lines: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def codex_call(when: str, command: str) -> str:
    return _line(
        timestamp=when,
        type="response_item",
        payload={
            "type": "function_call",
            "name": "shell",
            "arguments": json.dumps({"command": ["bash", "-lc", command]}),
            "call_id": "call_1",
        },
    )


def codex_user(when: str, text: str) -> str:
    return _line(
        timestamp=when,
        type="response_item",
        payload={
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
        },
    )


def codex_user_event(when: str, text: str) -> str:
    return _line(
        timestamp=when,
        type="event_msg",
        payload={"type": "user_message", "message": text},
    )


def build_claude_transcripts(home: Path) -> None:
    """Two transcripts: alpha twice over two sessions, the rest once or not at all."""
    proj = home / ".claude" / "projects" / "proj"
    write_lines(
        proj / "session-a.jsonl",
        [
            claude_tool_use("2026-12-01T10:00:00.000Z", "Skill", skill="alpha"),
            "{not json",
            "",
            claude_tool_use("2026-12-01T10:05:00.000Z", "Skill", skill="alpha"),
            claude_tool_use(
                "2026-12-01T10:06:00.000Z", "Skill", skill="shelf-misc", args="gamma"
            ),
            claude_user_text(
                "2026-12-01T10:07:00.000Z",
                "<command-message>beta</command-message>\n"
                "<command-name>/beta</command-name>\n<command-args></command-args>",
            ),
            claude_user_text("2026-12-01T10:08:00.000Z", "/delta check this"),
            claude_tool_use(
                "2026-12-01T10:09:00.000Z", "Read", file_path="/x/epsilon/SKILL.md"
            ),
            claude_tool_use(
                "2026-12-01T10:10:00.000Z", "Read", file_path="/x/other/README.md"
            ),
            claude_tool_use("2026-12-01T10:11:00.000Z", "Read", file_path="./SKILL.md"),
            claude_user_blocks(
                "2026-12-01T10:12:00.000Z",
                [{"type": "tool_result", "content": "/delta is mentioned here"}],
            ),
            claude_user_text("2026-12-01T10:13:00.000Z", "/home/owner/file is not one"),
            _line(type="assistant", message={"content": "alpha, beta, /delta"}),
            "[1, 2]",
        ],
    )
    write_lines(
        proj / "session-b.jsonl",
        [claude_tool_use("2026-06-01T09:00:00.000Z", "Skill", skill="alpha")],
    )


def build_codex_sessions(home: Path, compress) -> None:  # noqa: ANN001
    """Plain and compressed sessions, a catalog sweep and a ten-skill session."""
    day = home / ".codex" / "sessions" / "2026" / "12" / "05"
    day.mkdir(parents=True, exist_ok=True)
    zst_lines = [
        codex_call("2026-12-05T08:00:00.000Z", f"cat {TEXT_ALPHA_MD}"),
        codex_call("2026-12-05T08:01:00.000Z", "skillm path gamma"),
        codex_user("2026-12-05T08:02:00.000Z", "use $beta, please."),
        codex_user_event("2026-12-05T08:02:00.000Z", "use $beta, please."),
        codex_user("2026-12-05T08:03:00.000Z", "# AGENTS.md instructions\n$delta"),
        "oops",
    ]
    (day / "rollout-a.jsonl.zst").write_bytes(
        compress(("\n".join(zst_lines) + "\n").encode("utf-8"))
    )
    sweep = [
        codex_call("2026-12-05T09:00:00.000Z", f"cat /s/skill-{i:02d}/SKILL.md")
        for i in range(11)
    ] + [codex_user("2026-12-05T09:30:00.000Z", "$epsilon")]
    write_lines(day / "rollout-sweep.jsonl", sweep)
    ten = [
        codex_call("2026-12-05T10:00:00.000Z", f"cat /s/ten-{i:02d}/SKILL.md")
        for i in range(10)
    ]
    write_lines(day / "rollout-ten.jsonl", ten)
