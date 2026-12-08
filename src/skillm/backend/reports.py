from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from skillm.backend.discovery import _repo_url
from skillm.backend.discovery import _skill_priority
from skillm.backend.discovery import estimate_tokens
from skillm.backend.discovery import estimate_tokens_marked
from skillm.backend.discovery import find_skill
from skillm.backend.discovery import library_repo_name
from skillm.backend.discovery import library_repo_origin
from skillm.backend.discovery import scan_all_marked
from skillm.backend.discovery import skill_repo_name
from skillm.backend.frontmatter import Skill
from skillm.backend.fsutil import CopyError
from skillm.backend.fsutil import _real
from skillm.backend.fsutil import lock_key
from skillm.backend.links import _is_link
from skillm.backend.links import find_project_root
from skillm.backend.lock import Lock
from skillm.backend.lock import LockEntry
from skillm.backend.lock import LockFileError
from skillm.backend.lock import ModelScanRecord
from skillm.backend.lock import RuleScanRecord
from skillm.backend.lock import load_lock
from skillm.backend.lookup import _folder_entries
from skillm.backend.lookup import _scope_folders
from skillm.backend.lookup import pick_skill
from skillm.backend.paths import CHARS_PER_TOKEN
from skillm.backend.paths import get_paths
from skillm.backend.paths import home_short
from skillm.backend.review import TIER_INSTALLED
from skillm.backend.review import TIER_LIBRARY
from skillm.backend.review import TIER_SHELVED
from skillm.backend.review import _origin_of
from skillm.backend.scan.gate import _data_line
from skillm.backend.scan.gate import result_id
from skillm.backend.scan.rule import _FINDINGS_SHOWN
from skillm.backend.scan.rule import _as_text
from skillm.backend.shelf_state import ShelfState
from skillm.backend.shelf_state import load_shelf_state
from skillm.backend.usage.progress import Progress
from skillm.backend.usage.readers import SHELF_PREFIX
from skillm.backend.vetted import check_vetted_copy
from skillm.backend.vetted import vetted_path
from skillm.core.errors import CliError
from skillm.core.output import scanner_text


# Report data shared by list, info and doctor


@dataclass
class _ReportContext:
    """What the reports read once: the lock file, the shelf state and the install
    folders' entries by real folder; a file that cannot be read is a warning."""

    lock: Lock
    state: ShelfState
    installs: dict[str, list[str]]
    warnings: list[str]
    lock_ok: bool = True
    state_ok: bool = True


def _report_context() -> _ReportContext:
    warnings: list[str] = []
    lock_ok = state_ok = True
    try:
        lock = load_lock()
    except LockFileError as exc:
        lock, lock_ok = Lock(), False
        warnings.append(scanner_text(str(exc)))
    state = load_shelf_state()
    if isinstance(state, CliError):
        warnings.append(scanner_text(state.message))
        state, state_ok = ShelfState(), False
    installs: dict[str, list[str]] = {}
    for _scope, folder in _scope_folders():
        for entry in _folder_entries(folder):
            installs.setdefault(_real(entry), []).append(str(folder))
    return _ReportContext(lock, state, installs, warnings, lock_ok, state_ok)


def _lock_entry(ctx: _ReportContext, skill: Skill) -> tuple[str, LockEntry | None]:
    """(clone, lock entry) of a library skill; ("", None) for any other."""
    clone = library_repo_name(skill) if skill.source == "library" else None
    if clone is None:
        return "", None
    try:
        return clone, ctx.lock.skills.get(lock_key(clone, skill.name))
    except CopyError:
        return clone, None


def _tier_of(
    skill: Skill, clone: str, ctx: _ReportContext
) -> tuple[str, str | None, list[str]]:
    """(tier, shelf topic, install folders): installed when an install folder holds a
    link to the skill's folder or to its vetted copy, shelved when the shelf state
    holds one of them, else library."""
    targets = {_real(skill.path)}
    if clone:
        try:
            targets.add(_real(vetted_path(clone, skill.name)))
        except CopyError:
            pass
    folders = sorted({f for t in targets for f in ctx.installs.get(t, [])})
    if folders:
        return TIER_INSTALLED, None, folders
    shelved = ctx.state.entries.get(skill.name)
    if shelved is not None and _real(shelved.folder) in targets:
        return TIER_SHELVED, shelved.topic, []
    return TIER_LIBRARY, None, []


CLONE_LINK = "clone"  # `link` of a row linked into a library clone, not a vetted copy


def _in_clone(real: Path | str) -> bool:
    """True below the library folder: a link there reaches an unscanned clone."""
    return Path(real).is_relative_to(_real(get_paths().library))


def _clone_linked(skill: Skill, clone: str, tier: str, ctx: _ReportContext) -> bool:
    """Whether the skill's install folder entry or shelf entry points at its clone
    folder (R35: it must point at the vetted copy)."""
    if not clone:
        return False
    target = _real(skill.path)
    if tier == TIER_INSTALLED:
        return target in ctx.installs
    shelved = ctx.state.entries.get(skill.name)
    return (
        tier == TIER_SHELVED and shelved is not None and _real(shelved.folder) == target
    )


def _scan_summary(record: ModelScanRecord | None) -> dict[str, object] | None:
    """The stored model-scan result with its findings, notes and reasons (R43b)."""
    if record is None:
        return None
    reasons = list(dict.fromkeys(record.incomplete_reasons))
    return {
        "verdict": record.verdict,
        "time": record.time,
        "confirmed_at": record.confirmed_at,
        "result_id": result_id(record),
        "commit": record.commit,
        "findings": [_as_text(f) for f in record.findings],
        "notes": [_as_text(n) for n in record.notes],
        "incomplete_reason": ", ".join(reasons) or None,
    }


def _rule_summary(record: RuleScanRecord | None) -> dict[str, object] | None:
    if record is None:
        return None
    return {"passed": record.passed, "version": record.version, "time": record.time}


def _vetted_summary(
    clone: str, name: str, entry: LockEntry | None
) -> dict[str, object]:
    """The vetted copy's state (R43): `ok`, `changed`, `missing` (recorded, folder
    gone) or `none` (no copy recorded); the check needs no `skilljudge` (R32a)."""
    record = entry.vetted if entry else None
    none: dict[str, object] = {"state": "none", "commit": None, "folder": None}
    if record is None:
        return none
    try:
        folder = vetted_path(clone, name)
    except CopyError:
        return none
    return {
        "state": check_vetted_copy(folder, record.sha256),
        "commit": record.commit,
        "folder": str(folder),
    }


def _skill_row(skill: Skill, ctx: _ReportContext) -> dict[str, object]:
    """One skill of the Skills tab (R43, R43b); `list --json` prints these rows."""
    idle, active, approximate = estimate_tokens_marked(skill)
    clone, entry = _lock_entry(ctx, skill)
    tier, shelf, folders = _tier_of(skill, clone, ctx)
    row: dict[str, object] = {
        "name": skill.name,
        "origin": skill.origin,
        "source": skill_repo_name(skill),
        "folder": str(skill.path),
        "tier": tier,
        "shelf": shelf,
        "install_folders": folders,
        "description": skill.description,
        "idle_tokens": idle,
        "active_tokens": active,
        "tokens_approximate": approximate,
        "shadowed": skill.shadowed,
        "link": CLONE_LINK if _clone_linked(skill, clone, tier, ctx) else None,
        "clone": clone or None,
        "vetted": None,
        "scan": None,
        "rule_scan": None,
    }
    if clone:
        row["vetted"] = _vetted_summary(clone, skill.name, entry)
        row["scan"] = _scan_summary(entry.model_scan if entry else None)
        row["rule_scan"] = _rule_summary(entry.rule_scan if entry else None)
    return row


def _matches_query(row: Mapping[str, object], query: str | None) -> bool:
    if not query:
        return True
    needle = query.lower()
    return (
        needle in str(row["name"]).lower()
        or needle in str(row.get("description") or "").lower()
    )


def skills_document(
    query: str | None = None, progress: Progress | None = None
) -> dict[str, object]:
    """`list --json` (R43a): every skill of the three roots, the shadowed ones marked
    (R3, R43c), with the Skills tab's fields. `progress` is told how many rows are
    built."""
    progress = progress or Progress()
    ctx = _report_context()
    progress.update("Listing skill folders")
    skills = sorted(scan_all_marked(), key=lambda s: (s.name, s.shadowed))
    rows: list[dict[str, object]] = []
    for built, skill in enumerate(skills, 1):
        row = _skill_row(skill, ctx)
        if _matches_query(row, query):
            rows.append(row)
        progress.update("Building skill rows", built, len(skills))
    progress.finish()
    return {"skills": rows, "warnings": ctx.warnings}


def _short(value: object) -> str:
    """A value from a skill, a clone or a scanner as one safe line."""
    return scanner_text(str(value))


def _active_text(row: Mapping[str, Any]) -> str:
    """The active cost of a row, `~` before a figure taken from the file's size."""
    return ("~" if row.get("tokens_approximate") else "") + str(row["active_tokens"])


def _skills_text(doc: Mapping[str, Any], query: str | None) -> str:
    rows: list[dict[str, Any]] = doc["skills"]
    if not rows:
        return f"No skills matching '{_short(query)}'." if query else "No skills found."
    width = max(max(len(str(r["name"])) for r in rows), 5)
    head = f"{'SKILL':<{width}}  {'ORIGIN':<11}  {'TIER':<9}  {'IDLE_TK':>7}  {'ACTIVE_TK':>9}"
    lines = ["", head + "  DESCRIPTION", "-" * len(head) + "  " + "-" * 24]
    shared = {
        n for n in (r["name"] for r in rows) if [r["name"] for r in rows].count(n) > 1
    }
    for r in rows:
        desc = _short(r["description"] or "(no description)")
        desc = desc if len(desc) <= 72 else desc[:69] + "..."
        lines.append(
            f"{r['name']:<{width}}  {r['origin']:<11}  {r['tier']:<9}  "
            f"{r['idle_tokens']:>7}  {_active_text(r):>9}  {desc}"
        )
        if r["link"]:
            lines.append(
                "  ↳ linked to its clone, not a vetted copy (see `skillm doctor`)"
            )
        if r["name"] in shared:
            mark = " (shadowed)" if r["shadowed"] else ""
            lines.append(f"  ↳ --from {_short(r['source'])}{mark}")
    lines += ["", f"Total: {len(rows)} skill(s)"]
    lines.append("  Install: skillm install <skill>    Info: skillm info <skill>")
    return "\n".join(lines)


# list --installed (R21, R21a)


def _installed_row(
    scope: str, entry: Path, topics: Mapping[str, str]
) -> dict[str, object] | None:
    """One entry of an install folder, or None when it is no skill (R21): a link whose
    target is missing is a broken row with cost 0 (R21a); a generated topic shelf is
    one row of kind `shelf` (R21)."""
    link = _is_link(entry)
    real = Path(_real(entry))
    row: dict[str, object] = {
        "scope": scope,
        "kind": "skill",
        "name": entry.name,
        "tier": TIER_INSTALLED,
        "shelf": None,
        "install_folders": [str(entry.parent)],
        "real_folder": not link,
        "link": None,
        "broken": False,
        "origin": "own",
        "folder": None,
        "description": None,
        "idle_tokens": 0,
        "listing_tokens": 0,
        "active_tokens": 0,
    }
    if not real.is_dir():
        return {**row, "broken": True} if link else None
    skill = find_skill(real)
    if skill is None:
        return None
    idle, active = estimate_tokens(skill)
    topic = topics.get(entry.name)
    return {
        **row,
        "link": CLONE_LINK if link and _in_clone(real) else None,
        "kind": "shelf" if topic else "skill",
        "tier": None if topic else TIER_INSTALLED,
        "shelf": topic,
        "origin": _origin_of(real),
        "folder": str(real),
        "description": skill.description,
        "idle_tokens": idle,
        "listing_tokens": idle,
        "active_tokens": active,
    }


def _scope_rows(scope: str, ctx: _ReportContext) -> list[dict[str, object]]:
    """The skills of one scope's install folders, one row per name (R21)."""
    topics = {f"{SHELF_PREFIX}{t}": t for t in ctx.state.topics()}
    merged: dict[str, dict[str, object]] = {}
    for where, folder in _scope_folders():
        if where != scope:
            continue
        for entry in _folder_entries(folder):
            row = _installed_row(scope, entry, topics)
            if row is None:
                continue
            seen = merged.setdefault(entry.name, row)
            if seen is not row:
                folders: list[str] = seen["install_folders"]  # type: ignore[assignment]
                folders.append(str(folder))
    return list(merged.values())


def _shelved_rows(ctx: _ReportContext) -> list[dict[str, object]]:
    """The skills on a shelf, global only (R11): not in an install folder, so the
    listing holds their name and nothing else (R24). `idle_tokens` stays the idle
    cost (R21, Terms); the name's cost is `listing_tokens`."""
    rows: list[dict[str, object]] = []
    for name, shelved in sorted(ctx.state.entries.items()):
        folder = Path(_real(shelved.folder))
        skill = find_skill(folder) if folder.is_dir() else None
        idle, active = estimate_tokens(skill) if skill else (0, 0)
        rows.append(
            {
                "scope": "global",
                "kind": "skill",
                "name": name,
                "tier": TIER_SHELVED,
                "shelf": shelved.topic,
                "install_folders": [],
                "real_folder": False,
                "link": CLONE_LINK if skill and _in_clone(folder) else None,
                "broken": skill is None,
                "origin": _origin_of(folder),
                "folder": str(folder),
                "description": skill.description if skill else None,
                "idle_tokens": idle,
                "listing_tokens": len(name) // CHARS_PER_TOKEN if skill else 0,
                "active_tokens": active,
            }
        )
    return rows


def installed_document(query: str | None = None) -> dict[str, object]:
    """`list --installed` (R21): per scope, every skill in an install folder, the
    shelved skills and one row per shelf."""
    ctx = _report_context()
    root = find_project_root()
    glob = _scope_rows("global", ctx) + _shelved_rows(ctx)
    project = _scope_rows("project", ctx) if root else []
    rows = [
        r
        for r in sorted(glob, key=lambda r: str(r["name"]))
        + sorted(project, key=lambda r: str(r["name"]))
        if _matches_query(r, query)
    ]
    return {
        "project_root": str(root) if root else None,
        "skills": rows,
        "warnings": ctx.warnings,
    }


def _tier_label(row: Mapping[str, Any]) -> str:
    if row["kind"] == "shelf":
        return "shelf"
    shelf = f" {_short(row['shelf'])}" if row["shelf"] else ""
    return f"{row['tier']}{shelf}" + (" (clone link)" if row["link"] else "")


def _scope_text(label: str, rows: list[dict[str, Any]]) -> list[str]:
    where = "globally" if label == "Global" else "in this project"
    if not rows:
        return [f"{label}:", f"  No skills installed {where}.", ""]
    names = [_short(r["name"]) + (" [broken]" if r["broken"] else "") for r in rows]
    tiers = [_tier_label(r) for r in rows]
    nw, tw = max(len(n) for n in names), max(len(t) for t in tiers + ["TIER"])
    lines = [f"{label}:", ""]
    lines.append(
        f"  {'SKILL':<{nw}}  {'TIER':<{tw}}  {'IDLE_TK':>7}  {'ACTIVE_TK':>9}  FOLDER"
    )
    for name, tier, r in zip(names, tiers, rows, strict=True):
        folder = _short(home_short(Path(r["folder"]))) if r["folder"] else "?"
        lines.append(
            f"  {name:<{nw}}  {tier:<{tw}}  {r['idle_tokens']:>7}  "
            f"{r['active_tokens']:>9}  {folder}"
        )
        if r["install_folders"]:
            folders = ", ".join(
                _short(home_short(Path(f))) for f in r["install_folders"]
            )
            lines.append(f"  {'':<{nw}}  in: {folders}")
    idle = sum(r["idle_tokens"] for r in rows)
    listing = sum(r["listing_tokens"] for r in rows)
    active = sum(r["active_tokens"] for r in rows)
    lines += [
        "",
        f"  {len(rows)} skills, ~{idle} idle / ~{active} active tokens, "
        f"~{listing} in the listing",
        "",
    ]
    return lines


def _installed_text(doc: Mapping[str, Any]) -> str:
    rows: list[dict[str, Any]] = doc["skills"]
    lines = [""]
    if doc["project_root"]:
        lines += [f"Project: {_short(doc['project_root'])}"]
        lines += _scope_text("Project", [r for r in rows if r["scope"] == "project"])
    else:
        lines += [
            "No project root found (run from a git repo to see local installs).",
            "",
        ]
    lines += _scope_text("Global", [r for r in rows if r["scope"] == "global"])
    return "\n".join(lines)


# info (R3, R3a, R43b)


def _extra_frontmatter(skill: Skill) -> list[dict[str, str]]:
    return [
        {"key": key, "value": value}
        for key, value in skill.frontmatter.items()
        if key not in ("name", "description") and value
    ]


def skill_info(name: str, from_repo: str | None = None) -> dict[str, object] | CliError:
    """What `info` shows (R43b): the skill the shared-name rule picks, with its tier,
    cost, source and, for a library skill, its stored scan result; the other skills
    of that name are listed apart."""
    picked = pick_skill(name, from_repo)
    if isinstance(picked, CliError):
        return picked
    skill, others = picked
    ctx = _report_context()
    row = _skill_row(skill, ctx)
    row["shadowed"] = False
    row["helpers"] = skill.helpers
    row["frontmatter"] = _extra_frontmatter(skill)
    row["repo_url"] = _repo_url(skill)
    row["repo_origin"] = library_repo_origin(skill)
    also = [
        {
            "from": skill_repo_name(s),
            "origin": s.origin,
            "folder": str(s.path),
            "active_tokens": estimate_tokens(s)[1],
            "shadowed": True,
        }
        for s in sorted(others, key=_skill_priority)
    ]
    return {"name": skill.name, "skill": row, "also": also, "warnings": ctx.warnings}


def _scan_lines(row: Mapping[str, Any]) -> list[str]:
    lines: list[str] = []
    scan = row["scan"]
    if scan:
        confirmed = (
            f", confirmed {scan['confirmed_at']}" if scan["confirmed_at"] else ""
        )
        lines.append(
            f"  Scan:        {_short(scan['verdict'])} on {_short(scan['time'])}"
            f"{_short(confirmed)} (result {_short(scan['result_id'])})"
        )
        if scan["incomplete_reason"]:
            lines.append(f"  Reason:      {_short(scan['incomplete_reason'])}")
        lines += [
            _data_line("    finding", f) for f in scan["findings"][:_FINDINGS_SHOWN]
        ]
        lines += [_data_line("    note", n) for n in scan["notes"][:_FINDINGS_SHOWN]]
    rule = row["rule_scan"]
    if rule:
        verdict = "passed" if rule["passed"] else "refused"
        lines.append(f"  Rule scan:   {verdict} ({_short(rule['version'])})")
    vetted = row["vetted"]
    if vetted:
        commit = f" at {_short(vetted['commit'])}" if vetted["commit"] else ""
        lines.append(f"  Vetted copy: {_short(vetted['state'])}{commit}")
    return lines


def _info_text(doc: Mapping[str, Any]) -> str:
    row: dict[str, Any] = doc["skill"]
    tier = str(row["tier"]) + (
        f" on shelf {_short(row['shelf'])}" if row["shelf"] else ""
    )
    where = ", ".join(_short(home_short(Path(f))) for f in row["install_folders"])
    source = f"{row['origin']} ({_short(row['source'])})"
    if row["repo_origin"]:
        source += f", {_short(row['repo_origin'])}"
    if row["link"]:
        tier += " (linked to its clone, not a vetted copy)"
    lines = ["", f"Name: {_short(doc['name'])}", "", f"  Tier:        {tier}"]
    lines.append(f"  Installed:   {where or 'no'}")
    lines.append(f"  Source:      {source}")
    if row["repo_url"]:
        lines.append(f"  Repo:        {_short(row['repo_url'])}")
    lines.append(f"  Description: {_short(row['description'] or '(no description)')}")
    lines.append(
        f"  Tokens:      ~{row['idle_tokens']} idle / ~{row['active_tokens']} active"
    )
    if row["helpers"]:
        lines.append(f"  Helpers:     {_short(', '.join(row['helpers']))}")
    lines.append(f"  Path:        {_short(home_short(Path(row['folder'])))}")
    lines += _scan_lines(row)
    if row["frontmatter"]:
        lines.append("  Frontmatter:")
        lines += [
            f"    {_short(i['key'])}: {_short(i['value'])}" for i in row["frontmatter"]
        ]
    if doc["also"]:
        lines += ["", f"  Also available ({len(doc['also'])}):"]
        lines += [
            f"    --from {_short(a['from'])}: {a['origin']}, ~{a['active_tokens']} active tokens"
            for a in doc["also"]
        ]
    return "\n".join([*lines, ""])
