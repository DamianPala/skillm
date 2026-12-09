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
from typing import Any, ClassVar

import pytest

from conftest import HomeEnv, write_skill
from test_dashboard import Client, cli, running

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="no node to run it")

FAKE_DOM = (
    r"""
class Text { constructor(t) { this.isText = true; this.text = String(t); } }
class Node {
  constructor(tag) {
    this.tagName = tag.toUpperCase(); this.children = []; this.className = '';
    this.attrs = {}; this.dataset = {}; this.listeners = {}; this.parent = null;
    this.hidden = false; this.value = ''; this.id = ''; this.open = false;
    this.style = { setProperty() {} };
  }
  set textContent(v) { this.children = [new Text(v)]; }
"""
    "  get textContent() { return this.children.map((k) => "
    "(k.isText ? k.text : k.textContent)).join(''); }\n"
    r"""  append(...kids) {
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
  fire(type) { for (const fn of this.listeners[type] || []) fn({ target: this }); }
  // A shelf line is 30 characters wide; its content is as wide as its visible text.
  get clientWidth() { return this.className.split(' ').includes('skl-line') ? 30 : 0; }
  get scrollWidth() { return visibleLength(this); }
}
"""
    "function walk(n, out = []) { out.push(n); for (const k of n.children || []) "
    "if (!k.isText) walk(k, out); return out; }\n"
    "function byClass(n, cls) { return walk(n).filter((x) => x.className.split(' ').includes("
    "cls)); }\n"
    r"""function byTag(n, tag) { return walk(n).filter((x) => x.tagName === tag.toUpperCase()); }
function textOf(n) { return n.textContent; }
function visibleLength(n) {
  if (n.isText) return n.text.length;
  return n.hidden ? 0 : n.children.map(visibleLength).reduce((a, b) => a + b, 0);
}

const root = new Node('body');
const document = {
  createElement: (t) => new Node(t),
  createTextNode: (t) => new Text(t),
  documentElement: { style: { setProperty() {} } },
  getElementById: (id) => walk(root).find((x) => x.id === id) || null,
  querySelectorAll: (sel) => (sel === 'nav .tab' ? tabs : []),
  visibilityState: 'visible',
  listeners: {},
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
  fire(type) { return Promise.all((this.listeners[type] || []).map((fn) => fn({}))); },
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
"""
    "const tick = async () => { for (let i = 0; i < 30; i++) await new Promise((r) => "
    "setTimeout(r, 0)); };\n"
    "const tab = (name) => tabs.find((t) => t.dataset.tab === name);\n"
    r"""const app = () => document.getElementById('app');
"""
)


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
            const before = { text: textOf(row()), line: shown(), """
            "expanded: toggle().attrs['aria-expanded'],\n"
            "              tag: toggle().tagName, type: toggle().type };\n"
            """            toggle().click();
            const after = { text: textOf(row()), expanded: toggle().attrs['aria-expanded'] };
            toggle().click();
            const closed = { text: textOf(row()), expanded: toggle().attrs['aria-expanded'] };
            process.stdout.write(JSON.stringify({ before, after, closed }));
            """,
        )
        description = LONG
        before, after, closed = seen["before"], seen["after"], seen["closed"]
        assert before["tag"] == "BUTTON" and before["type"] == "button"  # keyboard reachable
        assert before["expanded"] == "false"
        assert before["line"].endswith("\u2026") and "wordy" not in before["line"]
        assert description not in before["text"] and str(folder) not in before["text"]
        assert after["expanded"] == "true"
        assert description.strip() in after["text"].replace("  ", " ")
        assert str(folder) in after["text"]
        assert closed["expanded"] == "false" and str(folder) not in closed["text"]

    @needs_node
    def test_the_cut_keeps_short_text_and_folds_line_breaks(self, served: Client) -> None:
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
    """The topic shelves are a table above the skill table on Review and Skills
    (R24b, R24h, R45a)."""

    def shelved(self, spec_home: HomeEnv) -> None:
        for name in ("tiny", "zed", "yak", "xenon", "wolf", "vole", "umber"):
            write_skill(spec_home.sources / "own" / name, name, f"The {name}.")
            cli(spec_home, "shelve", name, "--shelf", "web")
        cli(spec_home, "install", "gamma")

    @needs_node
    def test_the_shelves_table_is_always_open_above_the_skills_r45a(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        self.shelved(spec_home)
        fixture = fixture_of(served)
        topics = fixture["/api/data"]["topics"]
        assert topics[0]["names"] == sorted(topics[0]["names"]) and len(topics[0]["names"]) == 7
        dense = {
            "topic": "dense",
            "skills": 9,
            "names": ["n1"],
            "limit": 1024,
            "lengths": {"shared": 990, "claude": 100},
        }
        topics.append(dense)
        fixture["/api/skills"]["topics"].append(dense)
        seen = run_page(
            served,
            fixture,
            """
            const box = () => document.getElementById('shelves-box');
            const cells = (tr) => byTag(tr, 'th').concat(byTag(tr, 'td')).map(textOf);
            const grab = () => {
              const table = byTag(box(), 'table')[0];
              return { rows: byTag(table, 'tr').map(cells),
"""
            "                warn: byTag(table, 'td').filter((c) => "
            "c.className.includes('warnings'))"
            ".map(textOf),\n"
            "                before: walk(app()).indexOf(box()) < walk(app()).indexOf("
            "document.getElementById('table') || document.getElementById('skill-table')),\n"
            "                links: byTag(box(), 'a').length, "
            "header: byClass(hdr, 'shelves').length };\n"
            r"""            };
            const review = grab();
            tab('skills').click(); await tick();
            const skills = grab();
            process.stdout.write(JSON.stringify({ review, skills }));
            """,
        )
        for tab_seen in (seen["review"], seen["skills"]):
            rows = tab_seen["rows"]
            assert rows[0] == [
                "Shelf",
                "Skills",
                "Description, Claude Code",
                "Description, Codex and Antigravity",
            ]
            by_name = {r[0]: r for r in rows[1:]}
            assert by_name["shelf-dense"][2:] == ["100 of 1024", "990 of 1024"]
            assert by_name["shelf-web"][1].startswith("tiny, umber")
            assert tab_seen["warn"] == ["990 of 1024"]  # over 90 % of the limit (Codex form)
            assert tab_seen["before"] is True and tab_seen["header"] == 0

    @needs_node
    def test_a_shelf_is_one_line_with_n_more_that_opens_and_closes_r45a(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        self.shelved(spec_home)
        seen = run_page(
            served,
            fixture_of(served),
            """
            const cell = () => byClass(document.getElementById('shelves-box'), 'skl')[0];
            const more = () => byClass(cell(), 'shelf-more')[0];
"""
            "            const state = () => ({ text: textOf(cell()), more: textOf(more()), "
            "hidden: more().hidden,\n"
            "              expanded: more().attrs['aria-expanded'], "
            "label: more().attrs['aria-label'],\n"
            r"""              line: byClass(cell(), 'skl-line').length });
            const closed = state();
            more().click();
            const open = state();
            more().click();
            process.stdout.write(JSON.stringify({ closed, open, again: state() }));
            """,
        )
        closed = seen["closed"]
        assert closed["line"] == 1 and closed["hidden"] is False
        assert closed["expanded"] == "false" and closed["more"].startswith("+")
        assert closed["more"].endswith(" more \u25b8")
        shown = closed["text"].split(" +")[0].rstrip(",").split(", ")
        assert 0 < len(shown) < 7 and f"+{7 - len(shown)} more" in closed["more"]
        assert len(closed["text"]) <= 30 + len(closed["more"]) + 1
        assert closed["label"] == "show all skills of shelf-web"
        opened = seen["open"]
        assert opened["line"] == 0 and opened["expanded"] == "true"
        assert opened["more"] == "show fewer \u25b4"
        assert opened["text"].startswith("tiny, umber, vole, wolf, xenon, yak, zed")
        assert opened["label"] == "show fewer skills of shelf-web"
        assert seen["again"] == closed

    @needs_node
    def test_the_shelf_filter_sits_before_the_differs_checkbox_and_filters_r24b(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        self.shelved(spec_home)
        fixture = fixture_of(served)
        seen = run_page(
            served,
            fixture,
            """
            const names = () => byTag(document.getElementById('rows'), 'tr')
              .map((r) => textOf(byClass(r, 'name')[0].children[0]));
            const bar = byClass(app(), 'filters')[0];
"""
            "            const kids = bar.children.map((k) => k.tagName + ':' + "
            "(k.attrs['aria-label'] || textOf(k).slice(0, 20)));\n"
            "            const select = byTag(bar, 'select').find((s) => "
            "s.attrs['aria-label'] === 'shelf');\n"
            "            const options = byTag(select, 'option').map((o) => "
            "[o.value, textOf(o)]);\n"
            r"""            const all = names().length;
            select.value = 'web'; select.fire('change');
            const web = names();
            select.value = '__none'; select.fire('change');
            const none = names();
            const selected = byClass(document.getElementById('shelves-box'), 'sel').length;
            select.value = ''; select.fire('change');
"""
            "            process.stdout.write(JSON.stringify({ kids, options, all, web, none, "
            "selected, back: names().length }));"
            """
            """,
        )
        order = [k for k in seen["kids"] if k.startswith(("SELECT:shelf", "LABEL"))]
        assert order[0] == "SELECT:shelf" and "differs" in order[1]
        assert seen["options"] == [
            ["", "Any shelf"],
            ["web", "shelf-web"],
            ["__none", "not on a shelf"],
        ]
        assert sorted(seen["web"]) == sorted(
            ["tiny", "zed", "yak", "xenon", "wolf", "vole", "umber"]
        )
        assert seen["none"] == ["gamma"]
        assert seen["selected"] == 0 and seen["back"] == seen["all"]

    @needs_node
    def test_the_skills_tab_filters_by_shelf_too_r24b(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        self.shelved(spec_home)
        seen = run_page(
            served,
            fixture_of(served),
            """
            tab('skills').click(); await tick();
            const names = () => byTag(document.getElementById('skill-rows'), 'tr')
              .map((r) => textOf(byClass(r, 'name')[0].children[0]));
            const bar = byClass(app(), 'filters')[0];
            const select = byTag(bar, 'select').find((s) => s.attrs['aria-label'] === 'shelf');
            const total = names().length;
            select.value = 'web'; select.fire('change');
            const web = names();
            select.value = '__none'; select.fire('change');
            process.stdout.write(JSON.stringify({ total, web, none: names() }));
            """,
        )
        assert sorted(seen["web"]) == sorted(
            ["tiny", "zed", "yak", "xenon", "wolf", "vole", "umber"]
        )
        assert "gamma" in seen["none"] and not set(seen["web"]) & set(seen["none"])
        assert len(seen["web"]) + len(seen["none"]) == seen["total"]


def listing_line(harness: str, name: str, **extra: Any) -> dict[str, Any]:
    line: dict[str, Any] = {
        "harness": harness,
        "name": name,
        "state": "ok",
        "message": None,
        "session": "sess",
        "time": "2026-12-06T10:00:00+00:00",
        "entries": 10,
        "chars": 4000,
        "tokens": 1000,
        "installed": {"entries": 2, "tokens": 300},
        "shelves": {"entries": 1, "tokens": 100},
        "other": {"entries": 7, "tokens": 600},
    }
    line.update(extra)
    return line


class TestListingLines:
    """One line per harness in the header, from the logs' newest sessions (R24c)."""

    LINES: ClassVar[list[dict[str, Any]]] = [
        listing_line(
            "claude",
            "Claude Code",
            chars=28000,
            tokens=7000,
            budget_tokens=7500,
            budget_percent=1,
            near_budget=True,
            over_budget=False,
        ),
        listing_line("codex", "Codex"),
        {
            "harness": "antigravity",
            "name": "Antigravity",
            "state": "none",
            "message": "no session yet; open it once, then refresh",
        },
    ]

    @needs_node
    def test_three_lines_with_bar_split_budget_and_a_missing_log_r24c(self, served: Client) -> None:
        fixture = fixture_of(served)
        fixture["/api/data"]["listing"] = {"lines": self.LINES, "note": None}
        seen = run_page(
            served,
            fixture,
            """
            const rows = byClass(document.getElementById('listing'), 'lrow');
            const part = (r, c) => textOf(byClass(r, c)[0]);
            process.stdout.write(JSON.stringify(rows.map((r) => ({
              name: part(r, 'lname'), fig: byClass(r, 'lfig').map(textOf)[0],
              det: part(r, 'ldet'), sub: byClass(r, 'lsub').map(textOf)[0] || null,
              figClass: byClass(r, 'lfig')[0].className,
              bar: byClass(r, 'bar')[0].children.length,
              segs: byClass(r, 'bar')[0].children.map((c) => c.className) }))));
            """,
        )
        claude, codex, agy = seen
        assert claude["name"] == "Claude Code" and claude["bar"] == 4  # three parts + marker
        assert claude["fig"] == "~7\u00a0000 / ~7\u00a0500 \u00b7 93 %"
        assert "warnings" in claude["figClass"]
        assert "installed 2 skills ~300" in claude["det"]
        assert "shelves 1 skill ~100" in claude["det"]
        assert "not managed by skillm 7 skills ~600" in claude["det"]
        assert "entries past it get cut" in claude["sub"]
        assert "Refresh" in claude["sub"] and "10 entries" in claude["sub"]
        assert codex["fig"] == "~1\u00a0000" and codex["bar"] == 3  # same parts, no marker
        assert "installed 2 skills ~300" in codex["det"]
        assert "shelves 1 skill ~100" in codex["det"]
        assert "yours" not in codex["det"]
        assert codex["segs"] == ["s1", "s2", "s3"]  # the colours of Claude Code's bar
        assert claude["segs"][:3] == ["s1", "s2", "s3"]
        assert "not managed by skillm 7 skills ~600" in codex["det"]
        assert "no known budget" in codex["det"] and codex["sub"] is None
        assert agy["name"] == "Antigravity" and agy["fig"] == "" and agy["bar"] == 0
        assert agy["det"] == "no session yet; open it once, then refresh"

    @needs_node
    def test_refresh_reads_again_and_says_whether_anything_is_newer_r24c(
        self, served: Client
    ) -> None:
        fixture = fixture_of(served)
        fixture["/api/data"]["listing"] = {"lines": self.LINES, "note": None}
        newer = [dict(line) for line in self.LINES]
        newer[1] = listing_line("codex", "Codex", session="newer", tokens=2000)
        fixture["/api/listing"] = {"lines": newer, "note": None}
        seen = run_page(
            served,
            fixture,
            """
            const say = () => textOf(document.getElementById('refresh-msg'));
            const click = async () => { document.getElementById('refresh').click(); await tick(); };
            await click();
            const first = say();
            FIXTURE['/api/listing'] = { lines: FIXTURE['/api/listing'].lines, note: null };
            await click();
            const codex = byClass(document.getElementById('listing'), 'lfig').map(textOf)[1];
            await click();
            process.stdout.write(JSON.stringify({ first, second: say(), codex }));
            """,
        )
        assert seen["first"] == "read again: newer sessions read"
        assert seen["second"] == "read again: no newer session than the ones above"
        assert seen["codex"] == "~2\u00a0000"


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
        assert links["head"].startswith("problemLinks") and "7 problems" in links["head"]
        assert links["items"] == 5 and links["more"] == ["show all 7"]
        assert vetted["items"] == 3 and vetted["more"] == []
        assert seen["open"][0]["items"] == 7 and seen["open"][0]["more"] == ["show fewer"]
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
"""
            "            const counter = () => textOf(byTag(app(), 'span').find((s) => "
            "/ of \\d+$/.test(textOf(s))));\n"
            """            const heads = byTag(app(), 'th').map(textOf);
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
            n for n, t in zip(first["names"], first["tiers"], strict=True) if t == "installed"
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
        assert len({r["active_tokens"] for r in by_active}) > 1  # the order is not a tie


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
        before["/api/health"]["controls"] = [{"kind": "uninstall", "name": "s0", "folder": "/h/0"}]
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


class TestReadAgainOnReturn:
    """Back on the page from another window or tab, the open tab reads its data again,
    unless a row still shows something a reload would drop (R24a)."""

    def snapshots(self, served: Client, spec_home: HomeEnv) -> dict[str, Any]:
        cli(spec_home, "install", "alpha")
        before = fixture_of(served)
        cli(spec_home, "install", "gamma")
        before["after"] = fixture_of(served)["/api/data"]
        before["/api/change"] = {"status": "done", "message": "moved"}
        return before

    @needs_node
    def test_a_page_at_rest_reads_the_open_tab_again_r24a(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        fixture = self.snapshots(served, spec_home)
        seen = run_page(
            served,
            fixture,
            """
            const side = () => textOf(document.getElementById('side'));
            const first = side();
            FIXTURE['/api/data'] = FIXTURE.after;
            document.visibilityState = 'hidden'; await document.fire('visibilitychange');
            const hidden = side();
            document.visibilityState = 'visible'; await document.fire('visibilitychange');
            await tick();
            process.stdout.write(JSON.stringify({ first, hidden, then: side() }));
            """,
        )
        before = installed_count(fixture)
        assert f"{before} installed" in seen["first"]
        assert seen["hidden"] == seen["first"]
        assert f"{before + 1} installed" in seen["then"]

    @needs_node
    def test_a_row_showing_a_result_keeps_the_page_as_it_is_r24a(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        fixture = self.snapshots(served, spec_home)
        seen = run_page(
            served,
            fixture,
            """
            const row = () => byTag(document.getElementById('rows'), 'tr')
              .find((r) => textOf(byClass(r, 'name')[0]).startsWith('alpha'));
            byTag(row(), 'button').find((b) => textOf(b) === 'library').click();
            await tick();
            const msg = () => byClass(row(), 'msg').map(textOf).join(' ');
            const first = msg();
            await document.fire('visibilitychange'); await tick();
            process.stdout.write(JSON.stringify({ first, then: msg() }));
            """,
        )
        assert "moved" in seen["first"]
        assert seen["then"] == seen["first"]
