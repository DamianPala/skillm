from skillm.backend.apply import DECISION_TIERS
from skillm.backend.reports import CLONE_LINK
from skillm.backend.review import TIER_INSTALLED, TIER_LIBRARY, TIER_SHELVED
from skillm.core.errors import TEXT_FORMAT_DEFAULTS, CommandMeta, register_command_meta

# --- CLI standard layer: command table ---
_CHANGED = {"type": "boolean"}
_PREVIEW = {
    "targets": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Present only with --dry-run.",
    },
    "requires_confirmation": {
        "type": "boolean",
        "description": "Present only with --dry-run.",
    },
}

_ENTRY = {
    "type": "object",
    "required": ["name", "path"],
    "properties": {"name": {"type": "string"}, "path": {"type": "string"}},
}
_STRING_LIST = {"type": "array", "items": {"type": "string"}}

register_command_meta(
    "add",
    CommandMeta(
        effects="non_idempotent",
        output={
            "type": "object",
            "required": ["changed", "dry_run", "source", "kind", "entry"],
            "properties": {
                **_PREVIEW,
                "changed": _CHANGED,
                "dry_run": {"type": "boolean"},
                "source": {"type": "string"},
                "kind": {"type": "string", "enum": ["git", "local", "url"]},
                "entry": _ENTRY,
                "replaced": _ENTRY,
                "skills": _STRING_LIST,
            },
        },
        output_description=(
            "Entry is the local source link or the top-level library folder. Replaced is "
            "present on replacement. Skills lists names found after execution."
        ),
    ),
)

register_command_meta(
    "remove",
    CommandMeta(
        effects="non_idempotent",
        output={
            "type": "object",
            "required": ["changed", "dry_run", "entry", "trashed", "vetted_copies", "lock_entries"],
            "properties": {
                **_PREVIEW,
                "changed": _CHANGED,
                "dry_run": {"type": "boolean"},
                "entry": _ENTRY,
                "trashed": _STRING_LIST,
                "vetted_copies": _STRING_LIST,
                "lock_entries": _STRING_LIST,
            },
        },
        output_description=(
            "Reports the entry sent to trash, the vetted copy paths removed and the dropped "
            "lock keys. With --dry-run these fields describe planned changes."
        ),
    ),
)

_LINK_RESULT_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["folder", "path", "status"],
    "properties": {
        "folder": {"type": "string"},
        "path": {"type": "string"},
        "status": {"type": "string"},
        "message": {"type": "string"},
    },
}
_LINK_CALL_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["changed", "scope", "dry_run", "skills", "failed"],
    "properties": {
        **_PREVIEW,
        "scope": {"type": "string", "enum": ["global", "project"]},
        "dry_run": {"type": "boolean"},
        "failed": {"type": "integer"},
        "changed": _CHANGED,
        "skills": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["skill", "ok", "links"],
                "properties": {
                    "skill": {"type": "string"},
                    "ok": {"type": "boolean"},
                    "target": {"type": "string"},
                    "unshelved_from": {"type": "string"},
                    "notes": {"type": "array", "items": {"type": "string"}},
                    "kept_links": {"type": "array", "items": {"type": "string"}},
                    "links": {"type": "array", "items": _LINK_RESULT_SCHEMA},
                    "error": {
                        "type": "object",
                        "required": ["kind", "message"],
                        "properties": {
                            "kind": {"type": "string"},
                            "message": {"type": "string"},
                            "hint": {"type": "string"},
                        },
                    },
                },
            },
        },
    },
}

register_command_meta(
    "install",
    CommandMeta(
        effects="idempotent",
        confirm=True,
        output=_LINK_CALL_SCHEMA,
        output_description=(
            "One entry per named skill, each with one link result per install "
            "folder (`status`: installed, copied, already_installed, would_install, "
            "replaced, would_replace, not_a_link, failed; `not_a_link` is a "
            "warning, not a failure); also written when a skill failed."
        ),
        exit_codes={
            "1": "failure: at least one named skill failed (R10a), or a library "
            "skill was named without --yes (R46)"
        },
    ),
)
register_command_meta(
    "confirm",
    CommandMeta(
        effects="idempotent",
        confirm=True,
        output={
            "type": "object",
            "required": ["skill", "verdict", "changed", "dry_run"],
            "properties": {
                **_PREVIEW,
                "skill": {"type": "string"},
                "verdict": {
                    "type": "string",
                    "enum": ["pass", "warn", "block", "incomplete"],
                },
                "confirmed_at": {"type": ["string", "null"]},
                "changed": {"type": "boolean"},
                "dry_run": {"type": "boolean"},
            },
        },
        output_description=(
            "The confirmation of the skill's last stored warn or incomplete scan "
            "result; `changed` is false when it was already confirmed or under "
            "--dry-run."
        ),
        exit_codes={"1": "failure: no stored result to confirm, a pass or a block, or no --yes"},
    ),
)
register_command_meta(
    "uninstall",
    CommandMeta(
        effects="idempotent",
        output=_LINK_CALL_SCHEMA,
        output_description=(
            "One entry per named skill, each with one link result per install "
            "folder (`status`: removed, would_remove, absent, not_a_link, failed)."
        ),
        exit_codes={"1": "failure: the scope has no install folder, or a removal failed"},
    ),
)

_SHELF_CHANGE_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": [
        "changed",
        "dry_run",
        "skill",
        "action",
        "topic",
        "folder",
        "uninstalled",
        "shelves",
    ],
    "properties": {
        **_PREVIEW,
        "dry_run": {"type": "boolean"},
        "changed": _CHANGED,
        "skill": {"type": "string"},
        "action": {
            "type": "string",
            "enum": ["shelved", "moved", "updated", "already_shelved", "unshelved"],
        },
        "topic": {"type": "string"},
        "previous_topic": {"type": "string"},
        "folder": {"type": "string"},
        "notes": {"type": "array", "items": {"type": "string"}},
        "shelf_link": _LINK_RESULT_SCHEMA,
        "uninstalled": {"type": "array", "items": _LINK_RESULT_SCHEMA},
        "shelves": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["topic", "form", "path", "description_length", "status"],
                "properties": {
                    "topic": {"type": "string"},
                    "form": {"type": "string", "enum": ["shared", "claude"]},
                    "path": {"type": "string"},
                    "description_length": {"type": "integer"},
                    "status": {"type": "string", "enum": ["written", "removed"]},
                },
            },
        },
    },
}

register_command_meta(
    "shelve",
    CommandMeta(
        effects="idempotent",
        confirm=True,
        output=_SHELF_CHANGE_SCHEMA,
        output_description=(
            "The skill, its topic and what happened (`action`), the shelf link, the "
            "global install links removed, and each shelf file written or removed "
            "with its description length."
        ),
        exit_codes={
            "1": "failure: name clash, a shelf over 1024 characters, a skill from "
            "another folder, or a write that stopped (run it again)"
        },
    ),
)
register_command_meta(
    "unshelve",
    CommandMeta(
        effects="idempotent",
        output=_SHELF_CHANGE_SCHEMA,
        output_description="As `shelve`, with `action` unshelved.",
        exit_codes={"1": "failure: the skill is not on a shelf, or a write stopped"},
    ),
)

_UPDATE_ERROR_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["kind", "message"],
    "properties": {"kind": {"type": "string"}, "message": {"type": "string"}},
}
register_command_meta(
    "update",
    CommandMeta(
        effects="idempotent",
        confirm=True,
        output={
            "type": "object",
            "required": ["changed", "dry_run", "clones"],
            "properties": {
                **_PREVIEW,
                "dry_run": {"type": "boolean"},
                "changed": _CHANGED,
                "clones": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["clone", "status", "from", "to", "skills"],
                        "properties": {
                            "clone": {"type": "string"},
                            "status": {
                                "type": "string",
                                "enum": ["up_to_date", "moved", "would_move", "failed"],
                            },
                            "from": {"type": "string"},
                            "to": {"type": "string"},
                            "error": _UPDATE_ERROR_SCHEMA,
                            "skills": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "required": ["skill", "status", "changed_files"],
                                    "properties": {
                                        "skill": {"type": "string"},
                                        "status": {
                                            "type": "string",
                                            "enum": [
                                                "unchanged",
                                                "changed",
                                                "unknown",
                                                "replaced",
                                                "kept",
                                                "gone",
                                                "failed",
                                            ],
                                        },
                                        "changed_files": {
                                            "type": "array",
                                            "items": {"type": "string"},
                                        },
                                        "notes": {
                                            "type": "array",
                                            "items": {"type": "string"},
                                        },
                                        "error": _UPDATE_ERROR_SCHEMA,
                                    },
                                },
                            },
                        },
                    },
                },
            },
        },
        output_description=(
            "One entry per library clone: where it was and where it went, and per "
            "installed or shelved skill whether its files changed (`changed_files`), "
            "were taken in (`replaced`) or stayed on the old vetted copy (`kept`)."
        ),
        exit_codes={
            "1": "failure: a fetch failed, a changed skill did not pass the scans, "
            "or the scans need the owner's yes (R46)"
        },
    ),
)

register_command_meta(
    "apply",
    CommandMeta(
        effects="idempotent",
        confirm=True,
        output={
            "type": "object",
            "required": ["changed", "go", "dry_run", "plan", "results", "failed"],
            "properties": {
                **_PREVIEW,
                "go": {"type": "boolean"},
                "dry_run": {"type": "boolean"},
                "changed": _CHANGED,
                "failed": {"type": "integer"},
                "plan": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["skill", "decision", "changes", "notes"],
                        "properties": {
                            "skill": {"type": "string"},
                            "decision": {
                                "type": "string",
                                "enum": list(DECISION_TIERS),
                            },
                            "shelf": {"type": "string"},
                            "notes": {"type": "array", "items": {"type": "string"}},
                            "changes": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "required": ["action", "folder", "text"],
                                    "properties": {
                                        "action": {"type": "string"},
                                        "folder": {"type": "string"},
                                        "text": {"type": "string"},
                                    },
                                },
                            },
                        },
                    },
                },
                "results": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["skill", "ok", "links"],
                        "properties": {
                            "skill": {"type": "string"},
                            "ok": {"type": "boolean"},
                            "target": {"type": "string"},
                            "unshelved_from": {"type": "string"},
                            "notes": {"type": "array", "items": {"type": "string"}},
                            "kept_links": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "links": {"type": "array", "items": _LINK_RESULT_SCHEMA},
                            "error": {
                                "type": "object",
                                "required": ["kind", "message"],
                                "properties": {
                                    "kind": {"type": "string"},
                                    "message": {"type": "string"},
                                    "hint": {"type": "string"},
                                },
                            },
                        },
                    },
                },
            },
        },
        output_description=(
            "The plan, one entry per decision that has changes left (R27c), and with "
            "--go the result per skill as `install` gives it. Written also when a "
            "skill failed."
        ),
        exit_codes={
            "1": "failure: a change failed, no trash command, or a library skill "
            "needs the owner's yes (R46)",
            "2": "usage error: the decisions file or one of its entries is refused "
            "(R27d); nothing was changed",
        },
    ),
)

# Output schemas and metadata

_NULL_STR: dict[str, object] = {"type": ["string", "null"]}
_VETTED_SCHEMA: dict[str, object] = {
    "type": ["object", "null"],
    "required": ["state", "commit", "folder"],
    "properties": {
        "state": {"type": "string", "enum": ["ok", "changed", "missing", "none"]},
        "commit": _NULL_STR,
        "folder": _NULL_STR,
    },
}
_SCAN_SCHEMA: dict[str, object] = {
    "type": ["object", "null"],
    "required": [
        "verdict",
        "time",
        "confirmed_at",
        "result_id",
        "commit",
        "findings",
        "notes",
        "incomplete_reason",
    ],
    "properties": {
        "verdict": {"type": "string"},
        "time": {"type": "string"},
        "confirmed_at": _NULL_STR,
        "result_id": {"type": "string"},
        "commit": _NULL_STR,
        "findings": {"type": "array", "items": {"type": "string"}},
        "notes": {"type": "array", "items": {"type": "string"}},
        "incomplete_reason": _NULL_STR,
    },
}
_RULE_SCAN_SCHEMA: dict[str, object] = {
    "type": ["object", "null"],
    "required": ["passed", "version", "time"],
    "properties": {
        "passed": {"type": "boolean"},
        "version": {"type": "string"},
        "time": {"type": "string"},
    },
}
# The fields every row has, of `list` and of `list --installed` alike (O4d).
_ROW_REQUIRED = [
    "name",
    "origin",
    "folder",
    "tier",
    "shelf",
    "install_folders",
    "link",
    "description",
    "idle_tokens",
    "active_tokens",
]
_SKILL_ROW_PROPERTIES: dict[str, object] = {
    "name": {"type": "string"},
    "origin": {"type": "string", "enum": ["own", "third-party", "project"]},
    "source": {"type": "string"},
    "folder": _NULL_STR,
    "tier": {
        "type": ["string", "null"],
        "enum": [TIER_INSTALLED, TIER_SHELVED, TIER_LIBRARY, None],
    },
    "shelf": _NULL_STR,
    "install_folders": {"type": "array", "items": {"type": "string"}},
    "description": _NULL_STR,
    "idle_tokens": {"type": "integer"},
    "listing_tokens": {"type": "integer"},
    "active_tokens": {"type": "integer"},
    "tokens_approximate": {"type": "boolean"},
    "shadowed": {"type": "boolean"},
    "link": {"type": ["string", "null"], "enum": [CLONE_LINK, None]},
    "clone": _NULL_STR,
    "vetted": _VETTED_SCHEMA,
    "scan": _SCAN_SCHEMA,
    "rule_scan": _RULE_SCAN_SCHEMA,
    "scope": {"type": "string", "enum": ["global", "project"]},
    "kind": {"type": "string", "enum": ["skill", "shelf"]},
    "real_folder": {"type": "boolean"},
    "broken": {"type": "boolean"},
}
_LIST_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["skills", "warnings"],
    "properties": {
        "project_root": _NULL_STR,
        "skills": {
            "type": "array",
            "items": {
                "type": "object",
                "required": _ROW_REQUIRED,
                "properties": _SKILL_ROW_PROPERTIES,
            },
        },
        "warnings": {"type": "array", "items": {"type": "string"}},
    },
}
_INFO_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["name", "skill", "also", "warnings"],
    "properties": {
        "name": {"type": "string"},
        "skill": {
            "type": "object",
            "required": _ROW_REQUIRED,
            "properties": {
                **_SKILL_ROW_PROPERTIES,
                "helpers": {"type": "array", "items": {"type": "string"}},
                "frontmatter": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["key", "value"],
                        "properties": {
                            "key": {"type": "string"},
                            "value": {"type": "string"},
                        },
                    },
                },
                "repo_url": _NULL_STR,
                "repo_origin": _NULL_STR,
            },
        },
        "also": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["from", "origin", "folder", "active_tokens", "shadowed"],
                "properties": {
                    "from": {"type": "string"},
                    "origin": {"type": "string"},
                    "folder": {"type": "string"},
                    "active_tokens": {"type": "integer"},
                    "shadowed": {"type": "boolean"},
                },
            },
        },
        "warnings": {"type": "array", "items": {"type": "string"}},
    },
}
_DOCTOR_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["checks", "problems", "notes"],
    "properties": {
        "checks": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["severity", "group", "code", "message"],
                "properties": {
                    "severity": {"type": "string", "enum": ["problem", "note"]},
                    "group": {"type": "string"},
                    "code": {"type": "string"},
                    "message": {"type": "string"},
                    "skill": _NULL_STR,
                    "folder": _NULL_STR,
                    "fix": {"type": ["array", "null"], "items": {"type": "string"}},
                },
            },
        },
        "problems": {"type": "integer"},
        "notes": {"type": "integer"},
    },
}
register_command_meta(
    "path",
    CommandMeta(
        effects="read_only",
        output={
            "type": "object",
            "required": ["name", "path", "origin"],
            "properties": {
                "name": {"type": "string"},
                "path": {"type": "string"},
                "origin": {"type": "string", "enum": ["own", "third-party", "project"]},
            },
        },
        output_description=(
            "The folder that holds the skill's SKILL.md. Its result is one line of text, "
            "so it prints that line also when stdout is not a terminal (O2c); --json "
            "prints this object instead. A "
            "failure writes the error object on stderr and nothing on stdout; its "
            "`kind` is not_found (unknown name), not_installed (a library skill with no "
            "vetted copy), scan_blocked, scan_flagged (a stored warn or incomplete "
            "result the owner has not confirmed), vetted_changed (the vetted copy fails "
            "its hash check), vetted_missing (the recorded vetted copy is gone) or "
            "operation_failed (the lock file cannot be read). It "
            "never runs a scan."
        ),
        exit_codes={"1": "failure: the error `kind` gives the cause"},
        format_defaults=TEXT_FORMAT_DEFAULTS,
    ),
)
register_command_meta(
    "list",
    CommandMeta(
        effects="read_only",
        output=_LIST_SCHEMA,
        output_description=(
            "Every skill with its tier, shelf, install folders, cost and, for a library "
            "skill, its clone, vetted copy state and last scan result with findings, "
            "notes and incomplete_reason; a shadowed skill is marked. With --installed "
            "the rows are the entries of the install folders per `scope`, the shelved "
            "skills and one row of kind `shelf` per shelf; a link whose target is "
            "missing has `broken` true and cost 0. idle_tokens is the idle cost of every "
            "row; with --installed `listing_tokens` is the cost at the current tier: "
            "the idle cost when installed, the name's cost when shelved."
        ),
    ),
)
register_command_meta(
    "info",
    CommandMeta(
        effects="read_only",
        output=_INFO_SCHEMA,
        output_description=(
            "The skill the shared-name rule picks, with the fields of a `list` row plus "
            "its helpers, extra frontmatter and repository; `also` lists the others of "
            "that name."
        ),
        exit_codes={"1": "failure: no skill of that name (or none in --from)"},
    ),
)
register_command_meta(
    "doctor",
    CommandMeta(
        effects="read_only",
        output=_DOCTOR_SCHEMA,
        output_description=(
            "Written also when problems are found: the call then exits 1 with the "
            "error kind issues_found. Notes do not change the exit code; `fix` is the "
            "command that repairs an item, when one exists."
        ),
        exit_codes={"1": "failure: at least one problem found"},
    ),
)

_ROW_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["name", "tier", "state", "uses", "tokens", "installer", "note"],
    "properties": {
        "name": {"type": "string"},
        "tier": {
            "type": "string",
            "enum": ["installed", "shelved", "library", "leftover"],
        },
        "shelf": {"type": ["string", "null"]},
        "leftover": {"type": "boolean"},
        "origin": {"type": "string", "enum": ["own", "third-party", "project"]},
        "description": {"type": ["string", "null"]},
        "folder": {"type": "string"},
        "real_folder": {"type": "boolean"},
        "broken": {"type": "boolean"},
        "shared_with": {"type": "array", "items": {"type": "string"}},
        "conflict": {"type": ["string", "null"]},
        "suggestion": {"type": ["string", "null"]},
        "uses": {
            "type": "object",
            "required": ["claude", "codex", "total"],
            "properties": {
                "claude": {"type": "integer"},
                "codex": {"type": "integer"},
                "total": {"type": "integer"},
            },
        },
        "last_used": {"type": ["string", "null"]},
        "state": {"type": "string", "enum": ["new", "active", "dormant", "unused"]},
        "tokens": {"type": ["integer", "null"]},
        "idle_tokens": {"type": ["integer", "null"]},
        "installer": {
            "type": "object",
            "required": ["name", "evidence"],
            "properties": {
                "name": {"type": "string"},
                "evidence": {"type": ["string", "null"]},
            },
        },
        "installed_at": {"type": ["string", "null"]},
        "install_folders": {"type": "array", "items": {"type": "string"}},
        "leftover_folders": {"type": "array", "items": {"type": "string"}},
        "note": {"type": ["string", "null"]},
    },
}

register_command_meta(
    "dashboard",
    CommandMeta(
        effects="read_only",
        output={
            "type": "object",
            "required": ["generated_at", "usage", "rows", "warnings"],
            "properties": {
                "generated_at": {"type": "string"},
                "usage": {"type": "object"},
                "rows": {"type": "array", "items": _ROW_SCHEMA},
                "warnings": {"type": "array", "items": {"type": "string"}},
            },
        },
        output_description=(
            "With --json: the Review tab's rows (R24) and the page header's usage "
            "figures (R25b), as one document; nothing is served. Without --json the "
            "command serves the page on 127.0.0.1 at a free port, prints its address "
            "with a secret token as one line, and runs until the page's Done control "
            "or Ctrl+C, then exits 0; the tier changes the owner clicks are made and "
            "logged by the page, not by this call. --eu sends the model scans the "
            "page starts to OpenRouter's EU endpoint (R10e). Every value from a skill "
            "or a log is plain text."
        ),
        exit_codes={
            "1": "failure: the skillm folder or the library is a link, or Ctrl+C was "
            "pressed three times after 30 s of waiting for a change that is running"
        },
        # The served page is not a document: its address line stays text in a pipe
        # (O2c); only `--json` prints the rows.
        format_defaults=TEXT_FORMAT_DEFAULTS,
    ),
)
