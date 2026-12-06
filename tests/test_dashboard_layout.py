"""Slice 16: the dashboard's layout (R45a, D107).

The page's own script runs in node against a small fake DOM, fed the JSON the real
server sends for a fake home, so what is checked is the tree the page builds: the cut
description and its expand control, the shelves table, the Health groups, the Skills
default order and the counters. No test opens a browser or reaches the network.
"""

import json
import shutil
import subprocess
from collections.abc import Iterator
from typing import Any

import pytest
from conftest import HomeEnv, write_skill
from test_dashboard import Client, cli, running

needs_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="no node to run it"
)

FAKE_DOM = r"""
class Text { constructor(t) { this.isText = true; this.text = String(t); } }
class Node {
  constructor(tag) {
    this.tagName = tag.toUpperCase(); this.children = []; this.className = '';
    this.attrs = {}; this.dataset = {}; this.listeners = {}; this.parent = null;
    this.hidden = false; this.value = ''; this.id = ''; this.open = false;
    this.style = { setProperty() {} };
  }
  set textContent(v) { this.children = [new Text(v)]; }
  get textContent() { return this.children.map((k) => (k.isText ? k.text : k.textContent)).join(''); }
  append(...kids) {
    for (const k of kids) {
      const n = typeof k === 'string' ? new Text(k) : k;
      if (!n.isText) n.parent = this;
      this.children.push(n);
    }
  }
  replaceChildren(...kids) { this.children = []; this.append(...kids); }
  replaceWith(n) {
    const at = this.parent.children.indexOf(this);
    n.parent = this.parent; this.parent.children[at] = n;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  removeAttribute(k) { delete this.attrs[k]; }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  click() { for (const fn of this.listeners.click || []) fn({ target: this }); }
  focus() {}
  get offsetHeight() { return 100; }
}
function walk(n, out = []) { out.push(n); for (const k of n.children || []) if (!k.isText) walk(k, out); return out; }
function byClass(n, cls) { return walk(n).filter((x) => x.className.split(' ').includes(cls)); }
function byTag(n, tag) { return walk(n).filter((x) => x.tagName === tag.toUpperCase()); }
function textOf(n) { return n.textContent; }

const root = new Node('body');
const document = {
  createElement: (t) => new Node(t),
  createTextNode: (t) => new Text(t),
  documentElement: { style: { setProperty() {} } },
  getElementById: (id) => walk(root).find((x) => x.id === id) || null,
  querySelectorAll: (sel) => (sel === 'nav .tab' ? tabs : []),
};
const tabs = [];
function staticNode(parent, tag, id, cls) {
  const n = new Node(tag); n.id = id || ''; n.className = cls || ''; parent.append(n); return n;
}
const hdr = staticNode(root, 'header', 'hdr');
staticNode(hdr, 'div', 'meta'); staticNode(hdr, 'button', 'done'); staticNode(hdr, 'div', 'strip');
const nav = staticNode(hdr, 'nav');
for (const name of ['review', 'skills', 'health']) {
  const t = staticNode(nav, 'button', '', 'tab'); t.dataset.tab = name; tabs.push(t);
  staticNode(t, 'span', 'c-' + name, 'count');
}
const panel = staticNode(hdr, 'div', 'shelves-panel'); panel.hidden = true;
staticNode(root, 'main', 'app');
const location = { search: '?token=t', pathname: '/' };
const history = { replaceState() {} };
const sessionStorage = { getItem: () => null, setItem() {}, removeItem() {} };
const FIXTURE = JSON.parse(process.env.SKILLM_FIXTURE);
async function fetch(path) {
  const key = path.split('?')[0];
  if (!(key in FIXTURE)) throw new Error('no fixture for ' + key);
  return { ok: true, status: 200, json: async () => FIXTURE[key] };
}
const tick = async () => { for (let i = 0; i < 30; i++) await new Promise((r) => setTimeout(r, 0)); };
const tab = (name) => tabs.find((t) => t.dataset.tab === name);
const app = () => document.getElementById('app');
"""


def page_script(client: Client) -> str:
    page = client.call("GET", "/")[2].decode()
    start = page.index("<script nonce=")
    start = page.index(">", start) + 1
    return page[start : page.index("</script>", start)]


def run_page(client: Client, fixture: dict[str, Any], driver: str) -> Any:
    """The page script against the fake DOM and `fixture` (path to JSON), then `driver`."""
    script = (
        FAKE_DOM
        + page_script(client)
        + "\n(async () => { await tick();\n"
        + driver
        + "\n})().catch((e) => { console.error(e); process.exit(1); });"
    )
    done = subprocess.run(
        [shutil.which("node") or "node", "-e", script],
        capture_output=True,
        text=True,
        check=False,
        env={"SKILLM_FIXTURE": json.dumps(fixture)},
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.fixture
def served(spec_home: HomeEnv) -> Iterator[Client]:
    with running() as client:
        yield client


def fixture_of(client: Client) -> dict[str, Any]:
    return {
        "/api/data": client.get("/api/data"),
        "/api/skills": client.get("/api/skills"),
        "/api/health": client.get("/api/health"),
    }


LONG = "Use this skill when the work touches the matching area. " * 8


class TestDescriptionCutAndExpand:
    @needs_node
    def test_a_description_is_one_cut_line_and_opens_on_the_expand_control_r45a(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        folder = write_skill(spec_home.sources / "own" / "wordy", "wordy", LONG)
        cli(spec_home, "install", "wordy")
        fixture = fixture_of(served)
        seen = run_page(
            served,
            fixture,
            """
            const row = () => byTag(app(), 'tr').find((r) => textOf(r).includes('wordy'));
            const toggle = () => byTag(row(), 'button').find((b) => b.attrs['aria-expanded']);
            const shown = () => byClass(row(), 'dline').map(textOf).join('|');
            const before = { text: textOf(row()), line: shown(), expanded: toggle().attrs['aria-expanded'],
              tag: toggle().tagName, type: toggle().type };
            toggle().click();
            const after = { text: textOf(row()), expanded: toggle().attrs['aria-expanded'] };
            toggle().click();
            const closed = { text: textOf(row()), expanded: toggle().attrs['aria-expanded'] };
            process.stdout.write(JSON.stringify({ before, after, closed }));
            """,
        )
        description = LONG
        before, after, closed = seen["before"], seen["after"], seen["closed"]
        assert (
            before["tag"] == "BUTTON" and before["type"] == "button"
        )  # keyboard reachable
        assert before["expanded"] == "false"
        assert before["line"].endswith("\u2026") and "wordy" not in before["line"]
        assert description not in before["text"] and str(folder) not in before["text"]
        assert after["expanded"] == "true"
        assert description.strip() in after["text"].replace("  ", " ")
        assert str(folder) in after["text"]
        assert closed["expanded"] == "false" and str(folder) not in closed["text"]

    @needs_node
    def test_the_cut_keeps_short_text_and_folds_line_breaks(
        self, served: Client
    ) -> None:
        seen = run_page(
            served,
            fixture_of(served),
            """
            process.stdout.write(JSON.stringify([cutLine('short one', 90),
              cutLine('a\\n  b\\tc', 90), cutLine('x'.repeat(200), 90),
              cutLine(null, 90), cutLine('y'.repeat(90), 90)]));
            """,
        )
        assert seen[0] == "short one" and seen[1] == "a b c" and seen[3] == ""
        assert len(seen[2]) == 90 and seen[2].endswith("\u2026")
        assert seen[4] == "y" * 90


class TestShelvesTable:
    @needs_node
    def test_the_shelves_are_a_table_behind_a_header_link_r24h(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        write_skill(spec_home.sources / "own" / "tiny", "tiny", "A tiny skill.")
        cli(spec_home, "shelve", "tiny", "--shelf", "web")
        fixture = fixture_of(served)
        assert [t["topic"] for t in fixture["/api/data"]["topics"]] == ["web"]
        fixture["/api/data"]["topics"].append(
            {
                "topic": "dense",
                "skills": 9,
                "limit": 1024,
                "lengths": {"shared": 990, "claude": 100},
            }
        )
        seen = run_page(
            served,
            fixture,
            """
            const panel = () => document.getElementById('shelves-panel');
            const link = () => byTag(hdr, 'button').find((b) => textOf(b).includes('shel'));
            const closed = { hidden: panel().hidden, link: textOf(link()), tables: byTag(panel(), 'table').length };
            link().click();
            const table = byTag(panel(), 'table')[0];
            const cells = (tr) => byTag(tr, 'th').concat(byTag(tr, 'td')).map(textOf);
            const open = { hidden: panel().hidden, link: textOf(link()),
              rows: byTag(table, 'tr').map(cells),
              warn: byTag(table, 'td').filter((c) => c.className.includes('warnings')).map(textOf) };
            link().click();
            process.stdout.write(JSON.stringify({ closed, open, again: panel().hidden }));
            """,
        )
        assert seen["closed"] == {
            "hidden": True,
            "link": "2 shelves \u25b8",
            "tables": 0,
        }
        rows = seen["open"]["rows"]
        assert (
            seen["open"]["hidden"] is False
            and seen["open"]["link"] == "2 shelves \u25be"
        )
        assert rows[0] == ["Shelf", "Skills", "Codex, Antigravity", "Claude Code"]
        by_name = {r[0]: r for r in rows[1:]}
        assert by_name["shelf-dense"][1:] == ["9", "990 of 1024", "100 of 1024"]
        assert by_name["shelf-web"][1] == "1"
        assert seen["open"]["warn"] == ["990 of 1024"]  # over 90 % of the limit
        assert seen["again"] is True


def health_fixture(links: int, vetted: int) -> dict[str, Any]:
    checks = [
        {
            "group": "links",
            "severity": "problem",
            "code": "broken_link",
            "message": f"broken link {i}",
            "folder": f"/h/{i}",
            "skill": f"s{i}",
        }
        for i in range(links)
    ] + [
        {
            "group": "vetted",
            "severity": "problem",
            "code": "other",
            "message": f"vetted {i}",
            "folder": None,
            "skill": None,
        }
        for i in range(vetted)
    ]
    groups = [
        {"group": "links", "problems": links, "notes": 0},
        {"group": "vetted", "problems": vetted, "notes": 0},
    ]
    return {
        "checks": checks,
        "groups": groups,
        "problems": links + vetted,
        "notes": 0,
        "controls": [None] * len(checks),
        "fix_texts": [None] * len(checks),
        "scan_endpoint": "x",
    }


class TestHealthGroups:
    @needs_node
    def test_a_long_group_shows_five_and_show_all_and_passing_checks_fold_r45a(
        self, served: Client
    ) -> None:
        fixture = fixture_of(served)
        fixture["/api/health"] = health_fixture(links=7, vetted=3)
        seen = run_page(
            served,
            fixture,
            """
            tab('health').click(); await tick();
            const groups = () => byClass(app(), 'group').filter((g) => g.tagName === 'DIV');
            const info = (g) => ({ head: textOf(byTag(g, 'h3')[0]), items: byTag(g, 'li').length,
              more: byClass(g, 'more-link').map(textOf) });
            const first = groups().map(info);
            byClass(groups()[0], 'more-link')[0].click();
            const open = groups().map(info);
            byClass(groups()[0], 'more-link')[0].click();
            const details = byTag(app(), 'details')[0];
            process.stdout.write(JSON.stringify({ first, open, again: groups().map(info),
              pass: { open: details.open, summary: textOf(byTag(details, 'summary')[0]) },
              count: textOf(document.getElementById('c-health')) }));
            """,
        )
        links, vetted = seen["first"]
        assert (
            links["head"].startswith("problemLinks") and "7 problems" in links["head"]
        )
        assert links["items"] == 5 and links["more"] == ["show all 7"]
        assert vetted["items"] == 3 and vetted["more"] == []
        assert seen["open"][0]["items"] == 7 and seen["open"][0]["more"] == [
            "show fewer"
        ]
        assert seen["again"][0]["items"] == 5
        assert seen["pass"] == {"open": False, "summary": "Passing checks (6)"}
        assert seen["count"] == "10 problems"


class TestSkillsTab:
    @needs_node
    def test_the_skills_tab_is_ordered_installed_shelved_library_then_name_r45a(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        cli(spec_home, "install", "gamma")
        cli(spec_home, "install", "alpha")
        write_skill(spec_home.sources / "own" / "aardvark", "aardvark", "Shelved.")
        cli(spec_home, "shelve", "aardvark", "--shelf", "web")
        fixture = fixture_of(served)
        seen = run_page(
            served,
            fixture,
            """
            tab('skills').click(); await tick();
            const names = () => byTag(document.getElementById('skill-rows'), 'tr')
              .map((r) => textOf(byClass(r, 'name')[0].children[0]));
            const tiers = () => byTag(document.getElementById('skill-rows'), 'tr')
              .map((r) => byClass(r, 'tiers')[0] ? byTag(byClass(r, 'tiers')[0], 'button')
                .filter((b) => b.attrs['aria-pressed'] === 'true').map(textOf)[0] : 'blocked');
            const counter = () => textOf(byTag(app(), 'span').find((s) => / of \\d+$/.test(textOf(s))));
            const heads = byTag(app(), 'th').map(textOf);
            const first = { names: names(), tiers: tiers(), counter: counter(), heads,
              count: textOf(document.getElementById('c-skills')) };
            byTag(app(), 'th').find((h) => textOf(h).startsWith('Tokens')).children[0].click();
            const byTokens = names();
            process.stdout.write(JSON.stringify({ first, byTokens }));
            """,
        )
        first = seen["first"]
        order = [t for t in first["tiers"] if t != "blocked"]
        assert order == sorted(order, key=["installed", "shelved", "library"].index)
        assert first["tiers"][0] == "installed" and "shelved" in first["tiers"]
        installed = [
            n for n, t in zip(first["names"], first["tiers"]) if t == "installed"
        ]
        assert installed == sorted(installed)
        assert first["counter"] == f"{len(first['names'])} of {len(first['names'])}"
        assert first["count"] == str(len(first["names"]))
        assert "Tokens idle / active" in first["heads"]
        assert "Idle" not in first["heads"] and "Active" not in first["heads"]
        by_active = sorted(
            fixture["/api/skills"]["skills"],
            key=lambda r: (-r["active_tokens"], r["name"].lower()),
        )
        assert seen["byTokens"] == [r["name"] for r in by_active]
        assert (
            len({r["active_tokens"] for r in by_active}) > 1
        )  # the order is not a tie


class TestTabCounts:
    @needs_node
    def test_every_tab_carries_a_count_from_the_start_r45a(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        cli(spec_home, "install", "alpha")
        fixture = fixture_of(served)
        seen = run_page(
            served,
            fixture,
            """
            process.stdout.write(JSON.stringify(['review', 'skills', 'health']
              .map((n) => textOf(document.getElementById('c-' + n)))));
            """,
        )
        assert seen[0] == str(len(fixture["/api/data"]["rows"]))
        assert seen[1] == str(len(fixture["/api/skills"]["skills"]))
        problems = fixture["/api/health"]["problems"]
        assert seen[2] == (
            f"{problems} problem" + ("" if problems == 1 else "s") if problems else "ok"
        )


def installed_count(fixture: dict[str, Any]) -> int:
    return sum(1 for r in fixture["/api/data"]["rows"] if r["tier"] == "installed")


class TestHeaderAfterAChangeElsewhere:
    """The header shows on every tab; a change on Skills or Health redraws it from
    fresh data, not from the rows of the last Review load (R24c, R45a)."""

    def snapshots(
        self, served: Client, spec_home: HomeEnv
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        cli(spec_home, "install", "alpha")
        before = fixture_of(served)
        cli(spec_home, "install", "gamma")
        after = fixture_of(served)
        assert installed_count(after) == installed_count(before) + 1
        before["after"] = after["/api/data"]
        before["/api/change"] = {"status": "done", "message": "moved"}
        before["/api/uninstall"] = {"status": "done", "message": "removed"}
        return before, after

    @needs_node
    def test_a_change_on_the_skills_tab_redraws_the_header_r45a(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        before, after = self.snapshots(served, spec_home)
        seen = run_page(
            served,
            before,
            """
            const side = () => textOf(document.getElementById('side'));
            const first = side();
            tab('skills').click(); await tick();
            FIXTURE['/api/data'] = FIXTURE.after;
            const row = byTag(document.getElementById('skill-rows'), 'tr')
              .find((r) => textOf(byClass(r, 'name')[0].children[0]) === 'alpha');
            byTag(row, 'button').find((b) => textOf(b) === 'library').click();
            await tick();
            const review = textOf(document.getElementById('c-review'));
            process.stdout.write(JSON.stringify({ first, then: side(), review }));
            """,
        )
        assert f"{installed_count(before)} installed" in seen["first"]
        assert f"{installed_count(after)} installed" in seen["then"]
        assert len(after["/api/data"]["rows"]) != len(before["/api/data"]["rows"])
        assert seen["review"] == str(len(after["/api/data"]["rows"]))

    @needs_node
    def test_a_change_on_the_health_tab_redraws_the_header_r45a(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        before, after = self.snapshots(served, spec_home)
        before["/api/health"] = health_fixture(links=1, vetted=0)
        before["/api/health"]["controls"] = [
            {"kind": "uninstall", "name": "s0", "folder": "/h/0"}
        ]
        seen = run_page(
            served,
            before,
            """
            tab('health').click(); await tick();
            FIXTURE['/api/data'] = FIXTURE.after;
            byTag(app(), 'button').find((b) => textOf(b) === 'Uninstall').click();
            await tick();
            process.stdout.write(JSON.stringify(textOf(document.getElementById('side'))));
            """,
        )
        assert f"{installed_count(after)} installed" in seen


class TestHealthSummaryPlural:
    @needs_node
    def test_one_note_is_not_notes(self, served: Client) -> None:
        fixture = fixture_of(served)
        fixture["/api/health"] = health_fixture(links=1, vetted=0)
        fixture["/api/health"]["notes"] = 1
        seen = run_page(
            served,
            fixture,
            """
            tab('health').click(); await tick();
            process.stdout.write(JSON.stringify(textOf(document.getElementById('health-counts'))));
            """,
        )
        assert seen.startswith("1 problem, 1 note.")
