"""Slice 18: the step a running dashboard change reports (R24e, D109).

The server half: a click on a third-party skill reports either "stored scan reused" or
"scanning with a model" (the stub `skilljudge` of tests/test_scan_gate.py is called only
in the second case), the step is served on `/api/progress?task=change` while the change
runs and listed in the result, and the result says when a stored scan was reused. The
page half (minimum display time, spinner and seconds) is in
tests/test_dashboard_working.py. No test reaches the network or the real home.
"""

import threading
from collections.abc import Iterator
from typing import Any

import pytest

from conftest import HomeEnv, write_skill
from seam import skillm
from skillm.backend.scan import gate as skillm_gate
from skillm.backend.scan import rule
from skillm.dashboard import app
from test_dashboard import Client, cli, running
from test_scan_gate import Gate, add_lib_skill, commit_lib


@pytest.fixture
def served(spec_home: HomeEnv) -> Iterator[Client]:
    with running() as client:
        yield client


@pytest.fixture
def gate(spec_home: HomeEnv, monkeypatch: pytest.MonkeyPatch) -> Gate:
    return Gate(spec_home, monkeypatch)


def stored_library_skill(env: HomeEnv, served: Client, name: str) -> None:
    """A library skill with a stored `pass` for its current files, now in the library."""
    add_lib_skill(env, name)
    cli(env, "install", name, "--yes")
    served.change(name, "library")


class TestStepsInTheResult:
    def test_a_stored_pass_is_reused_and_the_row_says_so_r24e(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        stored_library_skill(spec_home, served, "zeta")
        before = len(gate.scans("zeta"))
        result = served.change("zeta", "installed")
        assert result["status"] == "done", result
        assert result["steps"] == [skillm_gate.STEP_SCAN_REUSED]
        assert "nothing sent" in result["steps"][0] and "no cost" in result["steps"][0]
        assert result["message"].endswith("; stored scan reused, nothing sent")
        assert len(gate.scans("zeta")) == before  # no model call

    def test_a_shelve_reports_the_reuse_too_r24e(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        stored_library_skill(spec_home, served, "zeta")
        result = served.change("zeta", "shelved", topic="web")
        assert result["status"] == "done", result
        assert result["steps"] == [skillm_gate.STEP_SCAN_REUSED]
        assert result["message"].endswith("; stored scan reused, nothing sent")

    def test_no_stored_result_reports_the_scan_with_cost_and_endpoint_r24e(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        add_lib_skill(spec_home, "zeta")
        cli(spec_home, "install", "zeta", "--yes", "--force")
        served.change("zeta", "library")
        result = served.change("zeta", "installed")
        assert result["status"] == "done", result
        assert result["steps"] == [
            "scanning with a model, about 0,22 cent, sent to https://openrouter.ai"
        ]
        assert "reused" not in result["message"]
        assert len(gate.scans("zeta")) == 1

    def test_the_eu_page_names_the_eu_endpoint(self, spec_home: HomeEnv, gate: Gate) -> None:
        with running(app.DashboardApp(eu=True)) as client:
            add_lib_skill(spec_home, "zeta")
            cli(spec_home, "install", "zeta", "--yes", "--force")
            client.change("zeta", "library")
            result = client.change("zeta", "installed")
        assert result["steps"][0].endswith("sent to https://eu.openrouter.ai")

    def test_a_changed_skill_is_scanned_again_not_reused(
        self, served: Client, spec_home: HomeEnv, gate: Gate
    ) -> None:
        folder = add_lib_skill(spec_home, "zeta")
        cli(spec_home, "install", "zeta", "--yes")
        served.change("zeta", "library")
        (folder / "extra.md").write_text("more text\n", encoding="utf-8")
        commit_lib(spec_home, "change zeta")
        result = served.change("zeta", "installed")
        assert result["status"] == "done", result
        assert result["steps"][0].startswith("scanning with a model")

    def test_an_own_skill_reports_no_step(self, served: Client, spec_home: HomeEnv) -> None:
        write_skill(spec_home.sources / "own" / "mine", "mine", "My own skill.")
        cli(spec_home, "install", "mine")
        served.change("mine", "library")
        result = served.change("mine", "installed")
        assert result["status"] == "done", result
        assert result["steps"] == [] and "reused" not in result["message"]

    def test_a_command_line_run_reports_nothing_and_does_not_fail(self) -> None:
        skillm_gate.report_step("scanning with a model")  # no dashboard change on this thread


class TestProgressEndpoint:
    def test_it_needs_the_token_like_the_other_endpoints(self, served: Client) -> None:
        path = "/api/progress?task=change"
        assert served.call("GET", path, token=None)[0] == 403
        assert served.call("GET", path, token="x" * 43)[0] == 403
        assert served.call("GET", path)[0] == 200

    def test_it_is_idle_before_any_change(self, served: Client) -> None:
        document = served.get("/api/progress?task=change")
        assert document["running"] is False and document["text"] == ""

    def test_the_step_is_served_while_the_change_runs_and_gone_after(
        self,
        served: Client,
        spec_home: HomeEnv,
        gate: Gate,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        add_lib_skill(spec_home, "zeta")
        cli(spec_home, "install", "zeta", "--yes", "--force")
        served.change("zeta", "library")
        inside = threading.Event()
        release = threading.Event()
        real = rule.run_model_scan

        def slow(*args: Any, **kwargs: Any) -> Any:
            inside.set()
            assert release.wait(30)
            return real(*args, **kwargs)

        monkeypatch.setattr(skillm, "run_model_scan", slow)
        done: list[dict[str, Any]] = []
        worker = threading.Thread(target=lambda: done.append(served.change("zeta", "installed")))
        worker.start()
        try:
            assert inside.wait(30)
            running_now = served.get("/api/progress?task=change")
        finally:
            release.set()
            worker.join(timeout=30)
        assert running_now["running"] is True
        assert running_now["text"].startswith("scanning with a model, about 0,22 cent")
        assert done and done[0]["status"] == "done", done
        after = served.get("/api/progress?task=change")
        assert after["running"] is False and after["text"] == ""
