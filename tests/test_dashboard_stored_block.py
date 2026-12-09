"""Slice 13: a stored `block` shows on the Skills tab from the first load (R24e, R43).

The page's own functions run in node with a stub for the DOM helpers, on the row the
server sends after a real blocked click. Without node the data half still runs: the
server sends the verdict and the findings the page draws from.
"""

import json
import shutil
import subprocess
from collections.abc import Iterator
from typing import Any

import pytest

from conftest import HomeEnv
from test_dashboard import Client, running
from test_dashboard_tabs import click, row_of
from test_scan_gate import Gate, add_lib_skill


@pytest.fixture
def served(spec_home: HomeEnv) -> Iterator[Client]:
    with running() as client:
        yield client


@pytest.fixture
def gate(spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch) -> Gate:
    return Gate(spec_home, monkeypatch)


STUBS = """
const TIERS = ['installed', 'shelved', 'library'];
let panelBusy = false;
function el(tag, cls, text) {
  return { tag, cls, text, kids: [], append(...k) { this.kids.push(...k); } };
}
function add(parent, ...k) { parent.append(...k); return parent; }
function button(label) { return { button: label }; }
const states = new Map();
function skillState(row) {
  if (!states.has(row.name)) states.set(row.name, {});
  return states.get(row.name);
}
function skillRedraw() { return () => {}; }
function closeOutcome() {}
function showOutcomeText() {}
function outcome(st) {
  const box = el('div');
  if (st.prompt) box.append(scanBlock(el('div', 'panel'), st, () => {}));
  return box;
}
function flatten(node, out) {
  if (node === null || typeof node !== 'object') return out;
  if (node.button !== undefined) out.buttons.push(node.button);
  if (typeof node.text === 'string') out.texts.push(node.text);
  if (node.cls === 'tiers') out.tierBox = true;
  for (const kid of node.kids || []) flatten(kid, out);
  return out;
}
function render(row, st) {
  if (st) states.set(row.name, st);
  const cell = skillTierCell(row);
  return flatten(cell, { buttons: [], texts: [], tierBox: false });
}
"""


def page_source(served: Client) -> str:
    return served.call("GET", "/")[2].decode()


def functions(page: str) -> str:
    """The page's stored-block helpers, its tier cell and its scan panel."""
    head = page.index("function skillStoredBlock")
    tail = page.index("function skillShelvePanel")
    panel = page.index("function scanBlock(")
    panel_end = page.index("async function showOutcomeText")
    return page[panel:panel_end] + page[head:tail]


def run_node(page: str, body: str) -> Any:
    script = STUBS + functions(page) + body
    out = subprocess.run(
        [shutil.which("node") or "node", "-e", script],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return json.loads(out)


def blocked_row(served: Client, spec_home: HomeEnv, gate: Gate) -> dict[str, Any]:
    add_lib_skill(spec_home, "omega")
    gate.judge("omega", verdict="block")
    assert click(served, "omega", "installed")["status"] == "blocked"
    row = row_of(served, "omega")
    assert row["scan"]["verdict"] == "block" and row["scan"]["findings"]
    return row


class TestStoredBlockOnTheSkillsTab:
    def test_the_data_carries_the_verdict_and_findings_r43(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        row = blocked_row(served, spec_home, gate)
        assert "stub finding" in row["scan"]["findings"][0]
        assert row["tier"] == "library"

    @pytest.mark.skipif(shutil.which("node") is None, reason="no node to run it")
    def test_a_stored_block_loads_as_blocked_r24e(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        row = blocked_row(served, spec_home, gate)
        body = (
            f"const row = {json.dumps(row)};"
            "const first = render(row);"  # the first load: no state, no click
            "const reload = render(row, {});"  # a reload: a fresh state
            "process.stdout.write(JSON.stringify({first, reload}));"
        )
        seen = run_node(page_source(served), body)
        for shown in (seen["first"], seen["reload"]):
            assert shown["tierBox"] is False
            assert not set(shown["buttons"]) & {"installed", "shelved", "library"}
            assert "Show SKILL.md" in shown["buttons"]
            assert any("stub finding" in t for t in shown["texts"])
            assert "Close" not in shown["buttons"]

    @pytest.mark.skipif(shutil.which("node") is None, reason="no node to run it")
    def test_a_row_without_a_block_keeps_its_tier_buttons(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        row = blocked_row(served, spec_home, gate)
        clean = {**row, "scan": {**row["scan"], "verdict": "pass"}}
        none = {**row, "scan": None}
        installed = {**row, "tier": "installed"}  # a blocked update keeps the old copy
        body = (
            f"process.stdout.write(JSON.stringify([render({json.dumps(clean)}), "
            f"render({json.dumps(none)}, {{}}), render({json.dumps(installed)}, {{}})]));"
        )
        for shown in run_node(page_source(served), body):
            assert shown["tierBox"] is True
            assert {"installed", "shelved", "library"} <= set(shown["buttons"])

    @pytest.mark.skipif(shutil.which("node") is None, reason="no node to run it")
    def test_a_stale_stored_prompt_goes_when_the_block_does(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        row = blocked_row(served, spec_home, gate)
        clean = {**row, "scan": None}
        body = (
            f"const blocked = render({json.dumps(row)});"
            f"const after = render({json.dumps(clean)});"
            "process.stdout.write(JSON.stringify({blocked, after}));"
        )
        seen = run_node(page_source(served), body)
        assert seen["blocked"]["tierBox"] is False
        assert seen["after"]["tierBox"] is True
