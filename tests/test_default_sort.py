"""Slice 19: the default sort of the Review tab (R45a, D111).

The page's own script runs in node against the fake DOM of tests/test_dashboard_layout.py.
No test opens a browser, reaches the network or touches the real home.
"""

from collections.abc import Iterator

import pytest

from conftest import HomeEnv, write_skill
from test_dashboard import Client, cli, running
from test_dashboard_layout import fixture_of, needs_node, run_page


@pytest.fixture
def served(spec_home: HomeEnv) -> Iterator[Client]:
    with running() as client:
        yield client


# --- R45a, D111: the default sort ---

NAMES = (
    "\nconst names = () => byTag(app(), 'tr').filter((r) => "
    "byClass(r, 'namecol').some((c) => c.tagName === 'TD'))\n"
    "  .map((r) => textOf(byClass(r, 'name')[0]));\n"
)


class TestDefaultSort:
    def mixed(self, spec_home: HomeEnv) -> None:
        big = "A long description that costs tokens. " * 40
        write_skill(spec_home.sources / "own" / "Bravo", "Bravo", big)  # costs the most
        write_skill(spec_home.sources / "own" / "zulu", "zulu", "Short")
        write_skill(spec_home.sources / "own" / "Yak", "Yak", big)
        for name in ("alpha", "gamma", "Bravo"):
            cli(spec_home, "install", name)
        for name in ("zulu", "Yak"):
            cli(spec_home, "shelve", name, "--shelf", "web")

    @needs_node
    def test_review_opens_installed_then_shelved_then_by_name_r45a(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        self.mixed(spec_home)
        fixture = fixture_of(served)
        tokens = {r["name"]: r["tokens"] for r in fixture["/api/data"]["rows"]}
        assert tokens["Bravo"] > tokens["alpha"]  # the old default put Bravo first
        seen = run_page(
            served,
            fixture,
            NAMES + "process.stdout.write(JSON.stringify(names()));",
        )
        tier = {r["name"]: r["tier"] for r in fixture["/api/data"]["rows"]}
        assert seen == ["alpha", "Bravo", "gamma", "Yak", "zulu"]
        assert [tier[n] for n in seen] == ["installed"] * 3 + ["shelved"] * 2

    @needs_node
    def test_a_header_click_still_sorts_by_that_column_r45a(
        self, served: Client, spec_home: HomeEnv
    ) -> None:
        self.mixed(spec_home)
        fixture = fixture_of(served)
        seen = run_page(
            served,
            fixture,
            NAMES
            + """
            byTag(app(), 'th').find((h) => textOf(h).startsWith('Tokens')).children[0].click();
            process.stdout.write(JSON.stringify(names()));
            """,
        )
        by_tokens = sorted(
            fixture["/api/data"]["rows"],
            key=lambda r: (-(r["tokens"] or -1), r["name"].lower()),
        )
        assert seen == [r["name"] for r in by_tokens]
        assert seen[0] == "Bravo"

    @needs_node
    def test_ties_break_by_name_without_regard_to_case_d111(self, served: Client) -> None:
        seen = run_page(
            served,
            fixture_of(served),
            """
            const mk = (name, tier) => ({ name, tier, tokens: 5, uses: { total: 1 },
              last_used: null, state: 'active', suggestion: null, installed_at: null, note: null });
            rows = ['Beta', 'alpha', 'Alpha2', 'alpha1'].map((n) => mk(n, 'installed'));
            const out = {};
            for (const key of ['tier', 'tokens', 'uses', 'state']) {
              sortKey = key;
              out[key] = sortedRows().map((r) => r.name);
            }
            process.stdout.write(JSON.stringify(out));
            """,
        )
        for order in seen.values():
            assert order == ["alpha", "alpha1", "Alpha2", "Beta"]
