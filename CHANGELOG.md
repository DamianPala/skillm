# Changelog

## [0.2.0] - 2026-12-09

### Added

- `add` and `remove` return a JSON result under `--json` or when stdout is not a terminal, and `--dry-run` previews the folders, links and library entries they would change
- Commands that change state report in JSON whether anything changed, and a dry run lists its targets; `skillm schema` names each command's effects and whether it may need the owner's yes
- An error after a partial change says which steps already completed, so you know what is left to undo or retry
- Shell completion; the reference shows the Bash and Fish setup

### Changed

- **BREAKING:** `add` and `remove` print a JSON object instead of text when stdout is piped or redirected, as most commands already did. Migration: read the JSON result instead of the text lines
- **BREAKING:** Abbreviated options are rejected (`--inst` no longer means `--installed`). Migration: spell every option in full
- skillm is now a Python package with pinned dependencies (click, rich, Send2Trash) instead of a single file; the install command is unchanged
- Single-file URL downloads run inside skillm, so `curl` is no longer required
- Removed folders go to the system trash through Send2Trash (freedesktop trash, macOS Trash, Windows Recycle Bin), so `trash-put` is no longer required; links are unlinked rather than trashed
- The README leads with the dashboard, with screenshots and a quick start; the reference documents model scan costs and size limits

### Fixed

- A dry run fails on the local problems that would stop the real command, instead of previewing a change that cannot happen
- `remove` trashes the skill first and drops its vetted copies, lock entries and scan results only afterwards; running it again finishes an interrupted removal
- `apply` reports no-op and partial runs with accurate change and failure counts, and names a trash failure once
- An error is printed as a JSON object whenever stdout gets JSON
- A skill link that points at itself is reported as broken instead of breaking the check
- Single-file downloads check the host also behind a proxy, refuse unsupported proxies already in the preview, and cap error text at 200 characters
- The dashboard says whether a leftover link can come back on reinstall
- The root help keeps full command descriptions, and an invalid option value names its command

### Security

- `add` keeps credentials in a source URL out of saved names, Git arguments, the process list and error messages; HTTPS clones receive them through a one-shot credential helper
- `add` refuses credentials over plain http and credentials Git could not use

[0.2.0]: https://github.com/DamianPala/skillm/compare/v0.1.0...v0.2.0
