# Preflight record

Record of the pre-publication gate run with the `preflight` skill, one section per run. Item ids point at the checklist items in the skill's `references/` (A = private, B = public, C = announce, D = contribute, other letters = modules); results are PASS, FINDINGS n resolved (n hits found and dispositioned), N/A <reason>, DEFERRED <reason, owner>, TOOL-ERROR <tool>, FAIL.

## 2026-12-07 · private · candidate de0f2bf · destination github:DamianPala/skillm (public)
Decisions: name skillm · licence MIT · history filter-repo · maturity experimental · disclosure: "Built with AI coding agents under my direction."

| Item | Result | Note |
|---|---|---|
| A01 | PASS |  |
| A02 | PASS |  |
| A03 | PASS |  |
| A04 | FINDINGS 1 resolved |  |
| A05 | N/A no committed credential |  |
| A06 | FINDINGS 38 resolved |  |
| A07 | PASS |  |
| A08 | PASS |  |
| A09 | FINDINGS 1 resolved |  |
| A10 | FINDINGS 1 resolved |  |
| A11 | N/A no binaries |  |
| A12 | FINDINGS 1 resolved |  |
| A13 | PASS |  |
| A14 | PASS |  |
| A15 | PASS |  |
| A16 | N/A (no remote) |  |
| A17 | N/A no workflows |  |

## 2026-12-07 · public · candidate be26547 · destination github:DamianPala/skillm (public)
Decisions: name skillm · licence MIT · history filter-repo · maturity experimental · disclosure: "Built with AI coding agents under my direction."

| Item | Result | Note |
|---|---|---|
| A01 | PASS |  |
| A02 | PASS |  |
| A03 | PASS |  |
| A04 | FINDINGS 1 resolved |  |
| A05 | N/A no committed credential |  |
| A06 | FINDINGS 60 resolved |  |
| A07 | PASS |  |
| A08 | PASS |  |
| A09 | FINDINGS 3 resolved |  |
| A10 | PASS |  |
| A11 | N/A no binaries |  |
| A12 | PASS |  |
| A13 | PASS |  |
| A14 | PASS |  |
| A15 | PASS |  |
| A16 | PASS |  |
| A17 | N/A no workflows |  |
| B01 | PASS |  |
| B02 | PASS |  |
| B03 | PASS |  |
| B04 | PASS |  |
| B05 | PASS |  |
| B06 | PASS |  |
| B07 | PASS |  |
| B08 | N/A no runtime dependencies |  |
| B09 | PASS |  |
| B10 | N/A no CI |  |
| B11 | PASS |  |
| B12 | PASS |  |
| B13 | PASS |  |
| B14 | PASS |  |
| B15 | PASS |  |
| B16 | PASS |  |
| L01 | PASS |  |
| L02 | PASS |  |
| L03 | PASS |  |
| L04 | PASS |  |
| L08 | FINDINGS 1 resolved |  |
| L09 | PASS |  |
| L10 | N/A no registry upload |  |
| L11 | N/A no publish job |  |
| L12 | PASS |  |
| L21 | FINDINGS 1 resolved |  |

## 2026-12-09 · public · candidate 7783767 · destination github:DamianPala/skillm (public)
Decisions: name skillm · licence MIT · history filter-repo · maturity experimental · disclosure: "Built with AI coding agents under my direction."

| Item | Result | Note |
|---|---|---|
| A01 | PASS | carried from be26547 |
| A02 | PASS | no item rewrites the tree; tag goes on the record commit |
| A03 | PASS | carried from be26547 |
| A04 | FINDINGS 4 resolved | declared TLS test key, 3 synthetic credential URIs in tests |
| A05 | N/A no committed credential | carried from be26547 |
| A06 | FINDINGS 13 resolved | owner's public name and account only |
| A07 | PASS | untracked 0; ignored residue (build/, egg-info) not in the artefact |
| A08 | PASS | one identity, no trailers |
| A09 | FINDINGS 74 resolved | skillm's own paths and synthetic homes |
| A10 | PASS | carried from be26547 |
| A11 | PASS | 4 dashboard PNGs, synthetic demo home, no metadata |
| A12 | FINDINGS 1 resolved | CLAUDE.md -> AGENTS.md inside the tree |
| A13 | PASS | carried from be26547 |
| A14 | PASS | carried from be26547 |
| A15 | PASS | carried from be26547 |
| A16 | PASS | carried from be26547 |
| A17 | N/A no workflows | carried from be26547 |
| B01 | PASS | carried from be26547 |
| B02 | PASS | carried from be26547 |
| B03 | PASS | carried from be26547 |
| B04 | PASS | clean-HOME install from the candidate, README quick start ran |
| B05 | PASS | carried from be26547 |
| B06 | PASS | 2403 tests, lint, types; deliberate break fails the golden suite |
| B07 | PASS | carried from be26547 |
| B08 | PASS | click, rich, Send2Trash and deps on PyPI; pip-audit clean |
| B09 | PASS | pyproject 0.2.0, --version 0.2.0, CHANGELOG entry; tag on the record commit |
| B10 | N/A no CI | carried from be26547 |
| B11 | PASS | wheel and sdist listed; LICENSE inside, no tests or notes |
| B12 | PASS | command table matches skillm schema |
| B13 | PASS | carried from be26547 |
| B14 | DEFERRED after the owner's upload (agent runs it after the tag push) |  |
| B15 | PASS | carried from be26547 |
| B16 | PASS | contributor checks in AGENTS.md ran green on the candidate |
| L01 | PASS | help on 14 commands exit 0; --bogus exit 2 with hint |
| L02 | PASS | stdin /dev/null names the missing argument; NO_COLOR no escapes |
| L03 | PASS | installed entry point from a path with spaces and Unicode |
| L04 | PASS | uv tool install git+file://… in a clean HOME |
| L08 | FINDINGS 1 resolved | carried from be26547 |
| L09 | PASS | carried from be26547 |
| L10 | N/A no registry upload | carried from be26547 |
| L11 | N/A no publish job | carried from be26547 |
| L12 | DEFERRED after the owner's upload (agent runs it after the tag push) |  |
| L21 | FINDINGS 1 resolved | git missing gives one clear message |
