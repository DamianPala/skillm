import hashlib
import json
import os
import re
from collections.abc import Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from skillm.backend.discovery import (
    _SCP_LIKE,
    _in_library,
    classify_source,
    find_all_by_name,
    find_skill,
    scan_tree,
)
from skillm.backend.frontmatter import Skill, parse_frontmatter, safe_folder_name, unquote
from skillm.backend.fsutil import _check_name, _is_git_name, _resolve_path, _same_folder
from skillm.backend.git import (
    _HTTP_CREDENTIALS_PROBLEM,
    download_proxy_problem,
    download_url_problem,
    fetch_git_clone,
    fetch_url_text,
    git_credentials_problem,
    redact_source_error,
    redact_url_userinfo,
    repo_name_from_url,
)
from skillm.backend.links import (
    LINK_WOULD_INSTALL,
    LINK_WOULD_REMOVE,
    LINK_WOULD_REPLACE,
    InstallScope,
    SkillResult,
    TargetOptions,
    _create_link,
    _install_folders_to_check,
    _is_link,
    _link_lines,
    _link_text,
    install_into_folders,
    uninstall_from_folders,
)
from skillm.backend.lock import Lock, locked_lock
from skillm.backend.paths import append_action_log, get_paths, home_short
from skillm.backend.scan.gate import prepare_outcome, scan_preview
from skillm.backend.scan.release import release_vetted_targets
from skillm.backend.shelf_state import ShelfState, load_shelf_state
from skillm.backend.shelves import take_off_shelf
from skillm.backend.tools import find_tool
from skillm.backend.trash import trash_problem
from skillm.backend.vetted import _open_vetted_root, drop_vetted_copy, vetted_path
from skillm.core.errors import (
    EXIT_OK,
    KIND_CONFLICT,
    KIND_INVALID_INPUT,
    KIND_OPERATION_FAILED,
    KIND_PRECONDITION_FAILED,
    CliError,
    run_context,
)
from skillm.core.output import emit_result, escape_controls, fail, log, preview_fields


def _failure_error(command: str, results: list[SkillResult]) -> CliError | None:
    """The one error of the call: None when every skill went through (R10a)."""
    failed = [(r.skill, r.failure) for r in results if r.failure]
    if not failed:
        return None
    if len(failed) == 1:
        return failed[0][1]  # type: ignore[return-value]  # filtered above
    kinds = {err.kind for _, err in failed if err}
    kind = kinds.pop() if len(kinds) == 1 else KIND_OPERATION_FAILED
    return CliError(
        kind,
        f"{command} failed for {len(failed)} of {len(results)} skills",
        hint="\n".join(_failed_lines(failed)),
        context={
            "failed": [
                {
                    "skill": name,
                    "kind": err.kind,
                    "message": err.message,
                    **({"hint": err.hint} if err.hint else {}),
                }
                for name, err in failed
                if err
            ]
        },
    )


def _failed_lines(failed: Sequence[tuple[str, CliError | None]]) -> list[str]:
    """One line per failed skill, with its hint (the findings, the command that
    confirms a flagged result) indented below it."""
    lines: list[str] = []
    for name, err in failed:
        if err is None:
            continue
        lines.append(f"{name}: {err.message}")
        if err.hint:
            lines.extend(f"  {line}" for line in err.hint.splitlines())
    return lines


def _report(
    command: str,
    scope: InstallScope,
    results: list[SkillResult],
    done_word: str,
    done_statuses: tuple[str, ...],
) -> int:
    """Print the result of an install or uninstall call and give the exit code."""
    dry_run = run_context().dry_run
    failure = _failure_error(command, results)
    count = sum(1 for r in results for link in r.links if link.status in done_statuses)
    lines = [line for r in results for line in _link_lines(r)]
    lines += [f"{r.skill}: {note}" for r in results for note in r.notes]
    if count:
        lines.append(f"{done_word} {count} link(s) in the {scope.label} scope")
    elif command == "uninstall":
        lines.append("Nothing to uninstall")
    data: dict[str, object] = {
        "scope": scope.label,
        "dry_run": dry_run,
        "skills": [r.as_dict() for r in results],
        "failed": sum(1 for r in results if r.failure),
        "changed": not dry_run and any(r.changed for r in results),
    }
    if dry_run:
        data.update(_link_preview(results))
    emit_result(data, "\n".join(lines))
    return fail(failure) if failure else EXIT_OK


def _link_preview(results: list[SkillResult]) -> dict[str, object]:
    targets = [
        str(link.path)
        for result in results
        for link in result.links
        if link.status in (LINK_WOULD_INSTALL, LINK_WOULD_REPLACE, LINK_WOULD_REMOVE)
    ]
    targets += [path for result in results for path in result.kept_links]
    targets += [path for result in results for path in result.release_targets]
    targets += [
        f"{result.skill} (shelf-{result.unshelved_from})"
        for result in results
        if result.unshelved_from
    ]
    return preview_fields(targets, [r.confirmation_item for r in results if r.confirmation_item])


def _preview_install(skill: Skill, opts: TargetOptions) -> SkillResult:
    """A `--dry-run` of a library skill: what it would cost, no scanner, no write."""
    preview = scan_preview(skill, opts, check=True)
    if preview.error:
        return SkillResult(skill.name, error=preview.error)
    target = vetted_path(preview.clone, skill.name) if preview.clone else None
    return SkillResult(
        skill.name, target=target, notes=[preview.dry_run_note()], confirmation_item=preview.item
    )


def _install_one(
    name: str,
    resolved: Skill | CliError,
    opts: TargetOptions,
    scope: InstallScope,
    dry_run: bool,
) -> SkillResult:
    if isinstance(resolved, CliError):
        return SkillResult(name, error=resolved)
    skill = resolved
    mutated = False
    confirmation_item = None
    if dry_run and skill.source == "library":
        gated = _preview_install(skill, opts)
        if gated.error:
            return gated
        target, notes = gated.target, gated.notes
        confirmation_item = gated.confirmation_item
    else:
        outcome = prepare_outcome(skill, opts)
        mutated = outcome.changed
        target, notes = outcome.target, list(outcome.notes)
        if outcome.error or target is None:
            return SkillResult(name, error=outcome.error, notes=notes, mutated=mutated)
    if target is None:
        return SkillResult(name, notes=notes)
    off = take_off_shelf(skill.name, target, dry_run) if scope.label == "global" else None
    if isinstance(off, CliError):  # R11d
        return SkillResult(name, error=off, notes=notes, mutated=mutated)
    links = install_into_folders(skill.name, target, scope.folders, dry_run=dry_run)
    return SkillResult(
        name,
        target=target,
        links=links,
        notes=notes,
        unshelved_from=off.topic if off else None,
        mutated=mutated,
        confirmation_item=confirmation_item,
    )


def _repeat_flags(*, project: bool, agent: str | None, eu: bool) -> tuple[str, ...]:
    """The flags of this run that the printed `--confirm --yes` command repeats."""
    flags: list[str] = []
    if project:
        flags.append("--project")
    if agent:
        flags.append(f"--agent={agent}")
    if eu:
        flags.append("--eu")
    return tuple(flags)


def _uninstall_one(name: str, scope: InstallScope, dry_run: bool) -> SkillResult:
    """Remove the links of one skill; an own skill that would be left with no link
    outside the sources folder is linked there first (R52)."""
    kept = keep_own_skill(name, [f / name for f in scope.folders], dry_run)
    if isinstance(kept, CliError):
        return SkillResult(name, error=kept)
    result = SkillResult(name, links=uninstall_from_folders(name, scope.folders, dry_run=dry_run))
    result.kept_links = [str(k.link) for k in kept]
    result.notes += [k.text(dry_run) for k in kept]
    if dry_run and not result.failure:
        removing = [link.path for link in result.links if link.status == LINK_WOULD_REMOVE]
        result.release_targets = release_vetted_targets(name, removing)
    return result


# --- Commands: add ---


def url_slug(url: str) -> str:
    """Library folder name for a downloaded skill: host and path, plus a short hash.

    Hash the URL without userinfo so rotating credentials keeps the same name.
    The hash keeps URLs that spell alike after cleanup (`/a/b.md`, `/a-b.md`) apart.
    """
    parsed = urlparse(url)
    text = re.sub(r"\.md$", "", f"{parsed.hostname or ''}{parsed.path}", flags=re.IGNORECASE)
    words = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60].strip("-")
    authority = parsed.netloc.rpartition("@")[2]
    key = f"{parsed.scheme}://{authority}{parsed.path}?{parsed.query}"
    return f"{words or 'skill'}-{hashlib.sha256(key.encode()).hexdigest()[:8]}"


def _replacement_problem(target: Path, force: bool, where: str) -> CliError | None:
    if not force:
        return CliError(
            KIND_CONFLICT,
            f"'{target.name}' already exists in {where}.",
            hint="Use --force to replace it.",
        )
    return None


def _trash_replacement(target: Path) -> CliError | None:
    is_link = _is_link(target)
    message = (
        f"Removing the existing link '{target.name}'..."
        if is_link
        else f"Moving the existing '{target.name}' to the trash..."
    )
    log.info(message)
    if is_link:
        try:
            append_action_log("remove", target.name, target.parent, _link_text(target))
        except OSError as err:
            reason = err.strerror or str(err)
            return CliError(
                KIND_OPERATION_FAILED,
                f"cannot write the action log before removing {home_short(target)}: {reason}",
            )
    if problem := trash_problem(target):
        return CliError(KIND_OPERATION_FAILED, problem)
    return None


def allowed_git_url(url: str) -> bool:
    """Only https and ssh remotes: `https://`, `ssh://` and `git@host:path` (F8)."""
    if re.search(r"[\x00-\x20\x7f]", url):
        return False
    if url.startswith(("https://", "ssh://")):
        try:
            host = urlparse(url).hostname
        except ValueError:
            return False
        return bool(host) and not host.startswith("-")
    return bool(_SCP_LIKE.match(url))


@dataclass(frozen=True)
class AddPlan:
    kind: str
    source: str
    entry: Path
    replacing: bool


def _git_entry_name(url: str) -> str:
    if not allowed_git_url(url):
        raise CliError(
            KIND_INVALID_INPUT,
            f"git URL not allowed: {redact_url_userinfo(url)}",
            hint="Use https://..., ssh://..., git@host:path or owner/repo.",
        )
    if "://" in url:
        try:
            _ = urlparse(url).port
        except ValueError as err:
            detail = redact_source_error(str(err), url)
            raise CliError(KIND_OPERATION_FAILED, f"git clone failed: {detail}") from err
    if problem := git_credentials_problem(url):
        raise CliError(KIND_OPERATION_FAILED, f"git clone failed: {problem}")
    name = repo_name_from_url(url)
    if not safe_folder_name(name):
        raise CliError(
            KIND_PRECONDITION_FAILED,
            f"Cannot make a library folder name from '{redact_url_userinfo(url)}'",
        )
    return name


def _plan_remote_entry(kind: str, url: str) -> Path:
    library = get_paths().library
    if kind == "git":
        return library / _git_entry_name(url)
    if problem := download_url_problem(url):
        shown = redact_url_userinfo(url)
        if problem == "only http and https URLs can be downloaded":
            raise CliError(
                KIND_PRECONDITION_FAILED, f"Only http and https URLs can be downloaded: {shown}"
            )
        if problem == _HTTP_CREDENTIALS_PROBLEM:
            raise CliError(KIND_PRECONDITION_FAILED, f"Download failed: {problem}")
        detail = redact_source_error(problem, url)
        raise CliError(KIND_OPERATION_FAILED, f"Download failed: {shown} ({detail})")
    if problem := download_proxy_problem(url):
        shown = redact_url_userinfo(url)
        raise CliError(KIND_OPERATION_FAILED, f"Download failed: {shown} ({problem})")
    return library / url_slug(url)


def plan_add(source: str, force: bool) -> AddPlan:
    kind, value = classify_source(source)
    if kind == "local":
        try:
            expanded = Path(source).expanduser()
        except RuntimeError as err:
            raise CliError(KIND_PRECONDITION_FAILED, f"'{source}' is not a directory") from err
        folder = _resolve_path(expanded)
        if not source or not folder.is_dir():
            raise CliError(KIND_PRECONDITION_FAILED, f"'{source}' is not a directory")
        link = plan_local_link(folder, force)
        if isinstance(link, CliError):
            if link.kind == KIND_INVALID_INPUT:
                raise CliError(KIND_PRECONDITION_FAILED, link.message)
            raise link
        return AddPlan(kind, str(folder), link, os.path.lexists(link))

    kind = "url" if kind == "url" else "git"
    entry = _plan_remote_entry(kind, value)
    paths = get_paths()
    replacing = os.path.lexists(entry) or os.path.lexists(paths.old_library / entry.name)
    if replacing and (problem := _replacement_problem(entry, force, "the library")):
        raise problem
    if kind == "git" and not find_tool("git"):
        raise CliError(KIND_PRECONDITION_FAILED, "git clone failed: git was not found in PATH")
    return AddPlan(kind, value, entry, replacing)


def _add_git(url: str, target: Path, completed: list[str]) -> list[str]:
    target.parent.mkdir(parents=True, exist_ok=True)
    log.info(f"Cloning {redact_url_userinfo(url)} -> library/{target.name}/")
    ok, error = fetch_git_clone(url, target)
    if not ok:
        detail = redact_source_error(error, url)
        raise CliError(KIND_OPERATION_FAILED, f"git clone failed: {detail}")
    completed.append(str(target))
    skills = [s.name for s in skills_in_folder(target)]
    if skills:
        log.info(f"Found {len(skills)} skill(s): {', '.join(skills)}")
    else:
        log.warning(f"No SKILL.md files found in {target.name}")
    return skills


def execute_add(plan: AddPlan, completed: list[str]) -> list[str]:
    if plan.replacing:
        if problem := _trash_replacement(plan.entry):
            raise problem
        completed.append(str(plan.entry))
    if plan.kind == "git":
        return _add_git(plan.source, plan.entry, completed)
    if plan.kind == "url":
        return _add_url(plan.source, plan.entry, completed)
    folder = Path(plan.source)
    plan.entry.parent.mkdir(parents=True, exist_ok=True)
    _create_link(plan.entry, folder)
    completed.append(str(plan.entry))
    log.info(f"Linked {plan.entry.name} -> {home_short(folder)}")
    return [skill.name for skill in skills_in_folder(plan.entry)]


def plan_local_link(source: Path, force: bool = False) -> CliError | Path:
    """What `add <folder>` checks (R4): the link it would make in the sources folder,
    or why it cannot. Changes nothing, so R52 can ask before it uninstalls."""
    name = source.name
    if not safe_folder_name(name):
        return CliError(KIND_INVALID_INPUT, f"Cannot make a sources folder name from '{source}'")
    sources = get_paths().sources
    link = sources / name
    if os.path.lexists(link):
        return _replacement_problem(link, force, home_short(sources)) or link
    return link


def link_local_folder(source: Path, force: bool = False) -> CliError | Path:
    """Link an own folder into sources, for R52."""
    link = plan_local_link(source, force)
    if isinstance(link, CliError):
        return link
    if os.path.lexists(link) and (problem := _trash_replacement(link)):
        return problem
    sources = get_paths().sources
    sources.mkdir(parents=True, exist_ok=True)
    _create_link(link, source)
    return link


def _skill_folder_name(url: str, content: str) -> str:
    """Folder for the downloaded SKILL.md: the frontmatter name when it is one safe
    component, else the URL's file name (F9)."""
    declared = unquote(parse_frontmatter(content).get("name", ""))
    # Slashes are flattened first, so a path-like name still gives one component.
    flattened = re.sub(r"[/\\]", "-", declared).strip(".-")
    if safe_folder_name(flattened):
        return flattened
    stem = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1].removesuffix(".md")
    reason = "unsafe" if declared else "missing"
    log.warning(f"The frontmatter name is {reason}, using '{stem}' from the URL")
    return stem


def _add_url(url: str, folder: Path, completed: list[str]) -> list[str]:
    """Download a single SKILL.md into the library; it counts as third-party (R4)."""
    library = folder.parent
    shown = redact_url_userinfo(url)
    log.info(f"Downloading {shown}")
    content, error = fetch_url_text(url)
    if content is None:
        detail = redact_source_error(error, url)
        message = f"Download failed: {shown}{f' ({detail})' if detail else ''}"
        raise CliError(KIND_OPERATION_FAILED, message)
    name = _skill_folder_name(url, content)
    if not safe_folder_name(name):
        raise CliError(
            KIND_OPERATION_FAILED, "Could not determine a valid skill name from URL or frontmatter"
        )
    target = folder / name
    if not target.resolve().is_relative_to(library.resolve()):
        raise CliError(KIND_PRECONDITION_FAILED, f"Refusing to write outside the library: {target}")

    target.mkdir(parents=True, exist_ok=True)
    (target / "SKILL.md").write_text(content, encoding="utf-8")
    completed.append(str(folder))
    skill = find_skill(target)
    if skill:
        log.info(
            f"Added third-party skill '{skill.name}': {skill.description or '(no description)'}"
        )
    else:
        log.info(f"Saved to {home_short(target)}/SKILL.md")
    return [skill.name] if skill else []


# --- Own skill kept in sources (R52) ---
# An own skill that is linked into an install folder from a folder skillm does not
# know would vanish from skillm with its last link. Before `uninstall`, `apply` to
# `library` or the dashboard's move to `library` removes that link, the folder is
# linked into the sources folder as `add <folder>` does.


@dataclass(frozen=True)
class KeptLink:
    """A link `skillm` added (or would add) in the sources folder for R52."""

    link: Path
    folder: Path

    def text(self, dry_run: bool = False) -> str:
        verb = "would link" if dry_run else "linked"
        return (
            f"{verb} {home_short(self.link)} to {home_short(self.folder)} so skillm keeps the skill"
        )


def _link_candidates(name: str, removing: Sequence[Path]) -> list[Path]:
    """The folders the links in `removing` lead to that are an own skill `name` and
    outside the skillm folder (library, vetted copies, rescued folder, shelf links)."""
    inside = Path(os.path.realpath(get_paths().skillm))
    found: dict[str, Path] = {}
    for entry in removing:
        if not _is_link(entry):
            continue
        folder = Path(os.path.realpath(entry))
        skill = find_skill(folder) if folder.is_dir() else None
        if skill is None or skill.name != name or skill.source == "library":
            continue
        if not folder.is_relative_to(inside):
            found[str(folder)] = folder
    return list(found.values())


def _still_linked(name: str, folder: Path, gone: set[str]) -> bool:
    """Whether a link to `folder` stays in an install folder or on the shelf."""
    paths = get_paths()
    for root in dict.fromkeys((paths.claude_skills, paths.shared_skills)):
        entry = root / name
        if os.path.abspath(entry) not in gone and _is_link(entry) and _same_folder(entry, folder):
            return True
    state = load_shelf_state()
    shelved = state.entries.get(name) if isinstance(state, ShelfState) else None
    entry = paths.shelf_links / name
    return (
        shelved is not None
        and os.path.abspath(entry) not in gone
        and _same_folder(shelved.folder, folder)
    )


def own_folders_to_keep(name: str, removing: Sequence[Path]) -> list[Path]:
    """R52: the own skill folders that removing the entries `removing` (install-folder
    links and the shelf link of `name`) would leave with no link and no place in the
    sources folder, the rescued folder or the library."""
    folders = _link_candidates(name, removing)
    if not folders:
        return []
    known = {os.path.realpath(s.path) for s in find_all_by_name(name)}
    gone = {os.path.abspath(p) for p in removing}
    return [f for f in folders if str(f) not in known and not _still_linked(name, f, gone)]


def keep_own_skill(
    name: str, removing: Sequence[Path], dry_run: bool = False
) -> list[KeptLink] | CliError:
    """R52: link every own folder the removal would orphan into the sources folder, as
    `add <folder>` does, before the caller removes anything. When any of those links
    cannot be made, nothing is changed and the error comes back."""
    folders = own_folders_to_keep(name, removing)
    plans: list[KeptLink] = []
    for folder in folders:
        link = plan_local_link(folder)
        if isinstance(link, CliError):
            return CliError(
                link.kind,
                f"'{name}' is linked from {home_short(folder)}, outside the sources "
                f"folder, and skillm cannot keep it there: {link.message} "
                "Nothing was changed.",
            )
        plans.append(KeptLink(link, folder))
    if dry_run:
        return plans
    for plan in plans:
        made = link_local_folder(plan.folder)
        if isinstance(made, CliError):
            return made
    return plans


def _is_link_entry(entry: Path) -> bool:
    """A symlink, or on Windows a junction."""
    return entry.is_symlink() or os.path.isjunction(entry)


def _link_target(entry: Path) -> Path:
    """Where a link points by its own text, from its folder; nothing is followed."""
    text = os.readlink(entry)
    base = os.path.realpath(entry.parent)
    return Path(os.path.normpath(os.path.join(base, text)))


def _normalized_roots(roots: Iterable[Path]) -> list[Path]:
    seen: dict[Path, None] = {}
    for root in roots:
        seen[Path(os.path.normpath(root))] = None
        seen[Path(os.path.realpath(root))] = None
    return list(seen)


def _removal_roots(entry: Path, vetted: Path | None) -> list[Path]:
    """The places a link must not point into when `entry` is removed: the clone or
    source, where a source link leads, and the clone's vetted copies."""
    roots = [entry]
    if entry.is_symlink():
        roots.append(_link_target(entry))
    if vetted is not None:
        roots.append(vetted)
    return _normalized_roots(roots)


def _state_strings(value: object) -> set[str]:
    """Every string, key or value, inside a parsed JSON document."""
    if isinstance(value, str):
        return {value}
    if isinstance(value, dict):
        found: set[str] = set()
        for key, item in value.items():
            found |= {str(key)} | _state_strings(item)
        return found
    if isinstance(value, list):
        return set().union(*(_state_strings(item) for item in value))
    return set()


def _shelf_state_strings() -> set[str] | None:
    """Strings of the shelf state file; empty without a file, None when unreadable."""
    state = get_paths().shelf_state
    if not state.is_file():
        return set()
    try:
        return _state_strings(json.loads(state.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


def _is_inside(target: Path, roots: list[Path]) -> bool:
    return any(target.is_relative_to(root) for root in roots)


def _entry_leads_into(entry: Path, roots: list[Path]) -> bool:
    """True when the link `entry` leads into `roots`: by its own target text (also
    when it dangles), or, when it resolves, by its real path (F14)."""
    if _is_inside(_link_target(entry), roots):
        return True
    return os.path.exists(entry) and _is_inside(Path(os.path.realpath(entry)), roots)


def _folder_blockers(folder: Path, roots: list[Path], kind: str, skills: set[str]) -> list[str]:
    """Links in `folder` that lead into `roots`; a folder that cannot be read blocks."""
    try:
        entries = sorted(folder.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as err:
        return [f"  cannot read {home_short(folder)}: {err.strerror}"]
    blockers: list[str] = []
    for entry in entries:
        try:
            leads_in = _is_link_entry(entry) and _entry_leads_into(entry, roots)
        except OSError as err:
            blockers.append(f"  cannot read the link {home_short(entry)}: {err.strerror}")
            continue
        if leads_in:
            skills.add(entry.name)
            name = escape_controls(entry.name)
            blockers.append(f"  '{name}' is {kind} ({home_short(folder)})")
    return blockers


def _in_use(name: str, roots: list[Path]) -> CliError | None:
    """Check link destinations and shelf state, including dangling links (R50, F3)."""
    shelf_strings = _shelf_state_strings()
    if shelf_strings is None:
        return CliError(
            KIND_PRECONDITION_FAILED, "remove: the shelf state cannot be read; nothing changed"
        )
    paths = get_paths()
    folders, blockers = _install_folders_to_check()
    skills: set[str] = set()
    for folder in (*folders, paths.old_shelf):
        kind = "shelved" if folder in (paths.shelf_links, paths.old_shelf) else "installed"
        blockers += _folder_blockers(folder, roots, kind, skills)
    for text in sorted(shelf_strings):
        if os.path.isabs(text) and _is_inside(Path(os.path.normpath(text)), roots):
            blockers.append(f"  {escape_controls(text)} is on a shelf (shelf state)")
            skill = find_skill(Path(text))
            skills.add(skill.name if skill else Path(text).name)
    if not blockers:
        return None
    return CliError(
        KIND_PRECONDITION_FAILED,
        f"Refusing to remove '{name}' while its skills are in use:",
        hint="\n".join(blockers),
        context={"skills_in_use": sorted(skills), "blockers": blockers},
    )


def skills_in_folder(folder: Path) -> list[Skill]:
    """The skills inside one top-level entry of a root: itself, or those below it (R1)."""
    if _is_git_name(folder.name) or (folder.is_symlink() and _in_library(folder)):
        return []
    own = find_skill(folder)
    return [own] if own else scan_tree(folder, max_depth=2)


def _find_removable(name: str) -> tuple[Path, Path, bool] | None:
    """(entry, root, is_clone) for a name in the sources folder, else the library."""
    paths = get_paths()
    for root, is_clone in (
        (paths.sources, False),
        (paths.library, True),
        (paths.old_library, True),
    ):
        entry = root / name
        if entry.exists() or _is_link(entry):
            return entry, root, is_clone
    return None


def _vetted_skills_of(clone: str) -> list[str]:
    """The skill folders under `vetted/<clone>`, listed without following a link."""
    vetted = _open_vetted_root(create=False)
    if vetted is None:
        return []
    with vetted:
        try:
            clone_dir = vetted.sub(clone)
        except FileNotFoundError:
            return []
        with clone_dir:
            return sorted(clone_dir.names())


def _clone_lock_keys(clone: str, lock: Lock) -> list[str]:
    _check_name(clone, "clone")
    return sorted(key for key in lock.skills if key.partition("/")[0] == clone)


def _drop_clone_extras(clone: str, completed: list[str]) -> tuple[list[str], list[str]]:
    """Drop the clone's vetted copies, then its lock entries, in one locked step (R50).

    The lock file is saved last, so a failure keeps every entry and its scan results;
    a crash between the two can leave entries for copies already gone, which a rerun
    of `remove` drops. Raises CopyError, LockFileError or OSError, leaving the lock file
    as it was.
    """
    vetted = get_paths().vetted / clone
    dropped: list[str] = []
    with locked_lock() as lock:
        keys = _clone_lock_keys(clone, lock)
        for skill in _vetted_skills_of(clone):
            if drop_vetted_copy(clone, skill):
                path = str(vetted / skill)
                dropped.append(path)
                completed.append(path)
        for key in keys:
            del lock.skills[key]
        with suppress(OSError):
            os.rmdir(vetted)
    completed.extend(keys)
    return dropped, keys
