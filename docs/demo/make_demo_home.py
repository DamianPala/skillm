"""Build the synthetic skillm dashboard demo with the checkout's Python."""

import argparse
import json
import os
import shlex
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

INSTALLED = {
    "api-mock": "Create deterministic HTTP fixtures from an API contract",
    "build-matrix": "Review build coverage across platforms and toolchain versions",
    "changelog-gen": "Turn merged changes into a concise changelog",
    "css-grid-fix": "Diagnose layout shifts and inconsistent grid tracks",
    "git-review": "Review a branch for regressions before merging",
    "k8s-triage": "Triage failing deployments from pod events and manifests",
    "openapi-lint": "Check an OpenAPI document for schema and naming drift",
    "pr-draft": "Draft a pull request summary from the branch diff",
    "regex-test": "Check regular expressions against representative inputs",
    "release-notes": "Write user-facing release notes from merged changes",
    "sql-explain": "Explain query plans and estimate the impact of index changes",
    "terraform-diff": "Summarize infrastructure changes in a plan",
}
SHELVED = {
    "writing": {
        "cli-copy": "Tighten the language in CLI help and examples",
        "incident-summary": "Condense an incident timeline into a handoff",
        "migration-guide": "Document migration steps from a versioned change",
    },
    "frontend": {
        "ui-state-audit": "Audit component states for inconsistent behavior",
        "svg-clean": "Simplify SVG exports while preserving appearance",
    },
    "ops": {
        "restore-check": "Review backup manifests and restore evidence",
        "log-sample": "Select representative log lines for an incident handoff",
    },
}
LIBRARY = {
    "acme-dev/agent-skills": {
        "csv-audit": ("Check a CSV export for missing and malformed values", "pass", []),
        "env-check": (
            "Check which settings a sample environment file declares",
            "block",
            ["Requests disclosure of local environment values outside the workspace."],
        ),
        "fixture-index": ("Index local test fixtures by feature", None, []),
    },
    "northwind-tools/prompts": {
        "db-snapshot": (
            "Summarize a database snapshot manifest before a restore",
            "warn",
            [
                "Suggests checking a fixture URL on an external service.",
                "Does not explain what request metadata would leave the machine.",
            ],
        ),
        "schema-diff": ("Summarize changes between two local schemas", "pass", []),
        "yaml-tidy": ("Check YAML examples for inconsistent formatting", None, []),
    },
}
CONTEXT = (
    "Start from the files and examples in the working tree. Identify the scope, inputs, "
    "and expected output before proposing a change. Check nearby conventions and show the "
    "smallest example that demonstrates the issue. Keep observations tied to a file, "
    "line, or command result. Include boundary cases such as missing values and empty "
    "inputs where relevant. Summarize what you found, what should change, and how to verify it."
)
DETAIL = (
    "Use when a change needs a reviewer to trace the expected result back to concrete "
    "evidence. Compare the old and new behavior with one representative case. Consider "
    "what happens when an operation fails halfway or is run twice. If the available "
    "examples leave a question open, name the missing evidence and keep the proposed "
    "change scoped to the cases you can verify."
)

JUDGE = """\
import hashlib
import json
import re
import sys
from pathlib import Path

mode, target, *_ = sys.argv[1:]
folder = Path(target)
if mode not in ("hash", "scan") or not (folder / "SKILL.md").is_file():
    sys.exit(4)
digest = hashlib.sha256()
for path in sorted(p for p in folder.rglob("*") if p.is_file()):
    digest.update(str(path.relative_to(folder)).encode() + b"\\0" + path.read_bytes())
result = {
    "skill_sha256": digest.hexdigest(),
    "prompt_hash": hashlib.sha256(b"demo judge v1").hexdigest(),
}
if mode == "hash":
    print(json.dumps(dict(result, version="0.3.0")))
    sys.exit(0)
name = re.search(r"^name: (.+)$", (folder / "SKILL.md").read_text(), re.M)[1]
stored = Path(__file__).with_name("verdicts.json")
verdict, findings = json.loads(stored.read_text())[name]
arm = dict(verdict=verdict, findings=findings, notes=[], incomplete_reason=None)
print(json.dumps(dict(result, verdict=verdict, arms={"security": arm})))
sys.exit({"pass": 0, "warn": 1, "block": 2}[verdict])
"""

TRASH = """\
import shutil
import sys
from pathlib import Path

trash = Path.home() / "demo-trash"
trash.mkdir(exist_ok=True)
for arg in sys.argv[1:]:
    path = Path(arg)
    if not path.resolve().is_relative_to(Path.home()):
        sys.exit("Can only trash files from the demo home")
    folder = trash / str(len(list(trash.iterdir())))
    folder.mkdir()
    shutil.move(str(path), folder / path.name)
"""


def write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def write_jsonl(path: Path, rows: list[dict]) -> None:
    write(path, "".join(json.dumps(row) + "\n" for row in rows))


def write_tools(home: Path) -> Path:
    cli = Path(__file__).resolve().parents[2] / ".venv/bin/skillm"
    if not cli.is_file():
        raise SystemExit("Run uv sync --locked from the checkout first.")
    tools = home / "bin"
    verdicts = {
        name: (verdict, findings)
        for repo in LIBRARY.values()
        for name, (_, verdict, findings) in repo.items()
        if verdict
    }
    write(tools / "verdicts.json", json.dumps(verdicts))
    stubs = {
        "skilljudge": JUDGE,
        "trash-put": TRASH,
        "uvx": 'print("Demo rule report\\nMax Severity: SAFE\\nTotal Findings: 0")\n',
    }
    for name, body in stubs.items():
        path = tools / name
        write(path, f"#!{sys.executable}\n{body}")
        path.chmod(0o700)

    # Start with an empty environment, including no API key or agent-specific overrides.
    env = {
        "HOME": str(home),
        "PATH": f"{tools}:/usr/bin:/bin",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "file",
        "PYTHONIOENCODING": "utf-8",
    }
    for name in ("CACHE", "CONFIG", "DATA", "RUNTIME", "STATE"):
        folder = home / "xdg" / name.lower()
        folder.mkdir(parents=True, mode=0o700)
        env[f"XDG_{name}_{'DIR' if name == 'RUNTIME' else 'HOME'}"] = str(folder)
    wrapper = tools / "demo-skillm"
    command = shlex.join([*(f"{key}={value}" for key, value in env.items()), str(cli)])
    write(
        wrapper,
        f"#!/bin/sh\nset -eu\ncd {shlex.quote(str(home))}\n"
        f'exec /usr/bin/env -u OPENROUTER_API_KEY -i {command} "$@"\n',
    )
    wrapper.chmod(0o700)
    return wrapper


def write_skill(repo: Path, name: str, description: str, *, long: bool = False) -> str:
    summary = f"{description}. {CONTEXT}"
    if long:
        summary += f" {DETAIL}"
    paragraphs = [
        f"## {stage}\n\n{DETAIL}\n\n{CONTEXT}"
        for stage in ("Inputs", "Scope", "Examples", "Review", "Verification", "Handoff", "Notes")
    ]
    body = "\n\n".join(paragraphs)
    write(
        repo / name / "SKILL.md",
        f"---\nname: {name}\ndescription: {summary}\n---\n\n# {description}\n\n{body}\n",
    )
    return summary


def git(home: Path, *args: str) -> None:
    env = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_DATE": "2025-01-01T12:00:00Z",
        "GIT_COMMITTER_DATE": "2025-01-01T12:00:00Z",
    }
    subprocess.run(
        [
            "/usr/bin/git",
            "-c",
            "user.name=Demo Maintainer",
            "-c",
            "user.email=maintainer@example.invalid",
            *args,
        ],
        env=env,
        cwd=home,
        check=True,
        stdout=subprocess.DEVNULL,
    )


def library(home: Path, cli: Path) -> dict[str, str]:
    active = {}
    state = home / ".agents/_skillm"
    for remote, skills in LIBRARY.items():
        repo = home / "demo-remotes" / remote
        for name, (description, _, _) in skills.items():
            summary = write_skill(repo, name, description)
            if name == "csv-audit":
                active[name] = summary
        git(home, "-C", str(repo), "init", "-q")
        git(home, "-C", str(repo), "add", ".")
        git(home, "-C", str(repo), "commit", "-qm", "Add sample skills")
        clone = state / "library" / repo.name
        clone.parent.mkdir(parents=True, exist_ok=True)
        # skillm add treats a filesystem path as own. Use real local clones for the
        # third-party tier and a reserved origin for the UI.
        git(home, "clone", "-q", "--no-local", str(repo), str(clone))
        url = f"https://code.example.invalid/{remote}.git"
        git(home, "-C", str(clone), "remote", "set-url", "origin", url)
        for name, (_, verdict, _) in skills.items():
            if verdict:
                command = ["install", name]
                if name == "schema-diff":
                    command = ["shelve", name, "--shelf", "ops", "--hint", "Review schema changes"]
                subprocess.run([cli, *command, "--yes"], check=verdict == "pass")
    record_library_origins(state)
    return active


def record_library_origins(state: Path) -> None:
    lock_file = state / "lock.json"
    lock = json.loads(lock_file.read_text(encoding="utf-8"))
    for remote, skills in LIBRARY.items():
        for name, (_, verdict, _) in skills.items():
            key = f"{Path(remote).name}/{name}"
            entry = lock["skills"].setdefault(key, {})
            entry["repo_url"] = f"https://code.example.invalid/{remote}.git"
            if verdict and entry.get("model_scan", {}).get("verdict") != verdict:
                raise SystemExit(
                    f"The demo did not store the expected {verdict} verdict for {name}."
                )
    write(lock_file, json.dumps(lock, indent=2) + "\n")


def own_skills(home: Path, cli: Path) -> dict[str, str]:
    repo = home / "projects/forge-workbench"
    installed = {
        name: write_skill(repo, name, desc, long=name in {"changelog-gen", "build-matrix"})
        for name, desc in INSTALLED.items()
    }
    for skills in SHELVED.values():
        for name, desc in skills.items():
            write_skill(repo, name, desc, long=name == "cli-copy")
    git(home, "-C", str(repo), "init", "-q")
    git(home, "-C", str(repo), "add", ".")
    git(home, "-C", str(repo), "commit", "-qm", "Add workbench skills")
    subprocess.run([cli, "add", repo], check=True)
    for name in installed:
        subprocess.run([cli, "install", name], check=True)
    for topic, skills in SHELVED.items():
        for name, desc in skills.items():
            subprocess.run([cli, "shelve", name, "--shelf", topic, "--hint", desc], check=True)
    return installed


def listing_text(home: Path, installed: dict[str, str]) -> dict[str, str]:
    entries = installed.copy()
    for path in sorted((home / ".claude/skills").glob("shelf-*/SKILL.md")):
        # Generated shelf frontmatter stores the listing description on one line.
        desc = next(
            line for line in path.read_text().splitlines() if line.startswith("description: ")
        )
        entries[path.parent.name] = desc.removeprefix("description: ").strip('"')
    entries.update(
        {
            "workspace-map": f"Map the current workspace. {CONTEXT}",
            "test-navigator": f"Find the relevant test suite. {DETAIL}",
        }
    )
    return entries


def session_logs(home: Path, entries: dict[str, str], today: datetime) -> None:
    catalog = "".join(f"- {name}: {desc}\n" for name, desc in entries.items())
    codex_catalog = "".join(
        f"- {name}: {desc} (file: /demo/skills/{name}/SKILL.md)\n" for name, desc in entries.items()
    )
    ag_catalog = "".join(f"- {name} ({desc})\n" for name, desc in entries.items())
    days = [*range(1, 28), 117]
    for index, age in enumerate(days):
        when = today - timedelta(days=age)
        stamp = when.isoformat()
        names = ["api-mock"]
        if index < 16:
            names += ["git-review"]
        if index < 3:
            names += ["cli-copy", "csv-audit"]
        if age == days[-1]:
            names = ["changelog-gen", "workspace-map", "test-navigator"]
        claude = [
            {
                "type": "assistant",
                "timestamp": stamp,
                "message": {
                    "content": [
                        {"type": "tool_use", "name": "Skill", "input": {"skill": name}},
                    ]
                },
            }
            for name in names
        ]
        if index == 0:
            attachment = {
                "type": "skill_listing",
                "content": catalog,
                "isInitial": True,
                "skillCount": len(entries),
            }
            claude.insert(
                0,
                {
                    "type": "attachment",
                    "timestamp": stamp,
                    "attachment": attachment,
                    "sessionId": "workspace-01",
                },
            )
        write_jsonl(home / f".claude/projects/forge/workspace-{age:02d}.jsonl", claude)
        write_codex(home, when, index, names, codex_catalog)

    # The recorded context is a historical snapshot and keeps its original budget.
    listing_fraction = round(len(catalog) / (0.94 * 3_000_000), 6)
    write(
        home / ".claude/settings.json", json.dumps({"skillListingBudgetFraction": listing_fraction})
    )
    db = home / ".gemini/antigravity-cli/conversations/workbench.db"
    db.parent.mkdir(parents=True)
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE gen_metadata (id INTEGER PRIMARY KEY, data BLOB)")
        connection.execute(
            "INSERT INTO gen_metadata (data) VALUES (?)",
            (b"\x0a\x20Available skills:\n" + ag_catalog.encode() + b"\x12\x03end",),
        )
    stamp = (today - timedelta(days=1)).timestamp()
    os.utime(db, (stamp, stamp))


def write_codex(home: Path, when: datetime, index: int, names: list[str], catalog: str) -> None:
    stamp = when.isoformat()
    rows = []
    if index == 0:
        listing = "## Skills\n### Available skills\n" + catalog + "### How to use skills\n"
        rows.append(
            {
                "timestamp": stamp,
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "developer",
                    "content": [{"type": "input_text", "text": listing}],
                },
            }
        )
    if index < 11 or index == 27:
        for name in names:
            rows.append(
                {
                    "timestamp": stamp,
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "shell",
                        "arguments": json.dumps(
                            {"command": ["cat", f"/demo/skills/{name}/SKILL.md"]}
                        ),
                    },
                }
            )
    if rows:
        write_jsonl(home / f".codex/sessions/{when:%Y/%m/%d}/rollout-demo-{index:02d}.jsonl", rows)


def age_install_history(home: Path, today: datetime) -> None:
    # Keep the CLI's actual paths and actions, but place installs before the sample
    # sessions, leaving one recent install to demonstrate the New state.
    path = home / ".agents/_skillm/actions.jsonl"
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    for record in records:
        age = 2 if record["skill"] == "css-grid-fix" else 123
        record["time"] = (today - timedelta(days=age)).isoformat()
    write_jsonl(path, records)
    stamp = (today - timedelta(days=123)).timestamp()
    for link in (home / ".agents/_skillm/shelf").iterdir():
        os.utime(link, (stamp, stamp), follow_symlinks=False)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="empty demo directory")
    args = parser.parse_args()
    home = args.directory.resolve()
    home.mkdir(parents=True, exist_ok=True)
    if any(home.iterdir()):
        parser.error(f"{home} must be empty")
    home.chmod(0o700)
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    cli = write_tools(home)
    (home / ".claude").mkdir()
    installed = own_skills(home, cli)
    installed.update(library(home, cli))
    age_install_history(home, today)
    session_logs(home, listing_text(home, installed), today)
    sys.stdout.write(f"Run {shlex.quote(str(cli))} dashboard\n")


if __name__ == "__main__":
    main()
