"""The test-side seam (tests/seam.py): reads, writes, source text and the census.

Two throwaway modules stand in for the modules of a split package; they are
registered under `skillm.*` names for the length of one test only.
"""

import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest
import seam

# At run time `seam.skillm` is the seam object; pyright types it as the real module.
probe: Any = seam.skillm

SHARED = object()
SPLIT_A = object()
SPLIT_B = object()


def throwaway(name: str, **names: object) -> ModuleType:
    module = ModuleType(name)
    vars(module).update(names)
    return module


@pytest.fixture
def two_modules(monkeypatch: pytest.MonkeyPatch) -> tuple[ModuleType, ModuleType]:
    first = throwaway(
        "skillm._seam_a", shared=SHARED, split=SPLIT_A, only_a=1, number=1
    )
    second = throwaway("skillm._seam_b", shared=SHARED, split=SPLIT_B, number=1)
    monkeypatch.setitem(sys.modules, first.__name__, first)
    monkeypatch.setitem(sys.modules, second.__name__, second)
    return first, second


class TestRead:
    def test_a_name_bound_to_one_object_in_every_holder_is_read(self, two_modules):
        assert probe.shared is SHARED

    def test_a_name_in_one_module_only_is_read(self, two_modules):
        assert probe.only_a == 1

    def test_a_name_bound_to_different_objects_raises_naming_the_modules(
        self, two_modules
    ):
        with pytest.raises(AttributeError) as caught:
            probe.split
        message = str(caught.value)
        assert "'split'" in message
        assert "skillm._seam_a" in message and "skillm._seam_b" in message

    def test_a_missing_name_raises_naming_it(self, two_modules):
        with pytest.raises(AttributeError, match="'nowhere_to_be_found'"):
            probe.nowhere_to_be_found
        assert not hasattr(probe, "nowhere_to_be_found")

    def test_module_metadata_is_an_error_not_a_wrong_file(self):
        for name in ("__file__", "__name__", "__path__", "__spec__"):
            with pytest.raises(AttributeError, match=name):
                getattr(probe, name)

    def test_dir_lists_the_names_of_every_module(self, two_modules):
        names = dir(probe)
        assert "only_a" in names and "shared" in names and "main" in names

    def test_only_skillm_and_skillm_dot_names_are_modules_of_the_code(
        self, two_modules, monkeypatch
    ):
        for name in ("skillmx", "skillm_other", "other.skillm"):
            monkeypatch.setitem(sys.modules, name, throwaway(name, stray=1))
        assert not hasattr(probe, "stray")
        names = [module.__name__ for module in seam.modules()]
        assert "skillm._seam_a" in names and "skillm._seam_b" in names
        assert not {"skillmx", "skillm_other", "other.skillm"} & set(names)


class TestWrite:
    def test_a_write_reaches_every_holder(self, two_modules):
        first, second = two_modules
        probe.number = 7
        assert vars(first)["number"] == 7 and vars(second)["number"] == 7

    def test_a_write_skips_a_module_that_does_not_bind_the_name(self, two_modules):
        first, second = two_modules
        probe.only_a = 9
        assert vars(first)["only_a"] == 9 and "only_a" not in vars(second)

    def test_a_write_to_an_ambiguous_name_rebinds_both(self, two_modules):
        first, second = two_modules
        marker = object()
        probe.split = marker
        assert vars(first)["split"] is marker and vars(second)["split"] is marker
        assert probe.split is marker  # no longer ambiguous

    def test_a_write_of_a_missing_name_raises_and_creates_nothing(self, two_modules):
        first, second = two_modules
        with pytest.raises(AttributeError, match="'nowhere_to_be_found'"):
            probe.nowhere_to_be_found = 1
        assert "nowhere_to_be_found" not in vars(first) | vars(second)

    def test_monkeypatch_undo_restores_both_holders(self, two_modules):
        first, second = two_modules
        patch = pytest.MonkeyPatch()
        patch.setattr(probe, "shared", "patched")
        patch.setattr(probe, "number", 42)
        assert vars(first)["shared"] == vars(second)["shared"] == "patched"
        assert vars(first)["number"] == vars(second)["number"] == 42
        patch.undo()
        assert vars(first)["shared"] is SHARED and vars(second)["shared"] is SHARED
        assert vars(first)["number"] == 1 and vars(second)["number"] == 1

    def test_mock_patch_object_restores_both_holders(self, two_modules):
        first, second = two_modules
        with patch.object(probe, "shared", "patched"):
            assert vars(first)["shared"] == vars(second)["shared"] == "patched"
        assert vars(first)["shared"] is SHARED and vars(second)["shared"] is SHARED
        assert "shared" in vars(first) and "shared" in vars(second)

    def test_the_names_view_holds_readable_names_only(self, two_modules):
        names = probe.__dict__
        assert names["shared"] is SHARED and names["only_a"] == 1
        assert "split" not in names and "nowhere_to_be_found" not in names
        assert "main" in names and len(names) == len(dir(probe))

    def test_monkeypatch_of_an_ambiguous_name_raises(self, two_modules, monkeypatch):
        with pytest.raises(AttributeError, match="'split'"):
            monkeypatch.setattr(probe, "split", 1)

    def test_monkeypatch_of_a_missing_name_raises(self, two_modules, monkeypatch):
        with pytest.raises(AttributeError):
            monkeypatch.setattr(probe, "nowhere_to_be_found", 1)

    def test_deleting_a_name_is_not_supported(self, two_modules):
        with pytest.raises(AttributeError, match="does not delete"):
            del probe.shared
        assert probe.shared is SHARED


class TestCensus:
    def test_a_write_appends_test_name_and_holder_count(
        self, two_modules, monkeypatch, tmp_path
    ):
        census = tmp_path / "census.tsv"
        monkeypatch.setenv(seam.CENSUS_ENV, str(census))
        probe.shared = 1
        probe.only_a = 2
        test = os.environ["PYTEST_CURRENT_TEST"]
        assert census.read_text(encoding="utf-8").splitlines() == [
            f"{test}\tshared\t2",
            f"{test}\tonly_a\t1",
        ]

    def test_a_failed_write_is_not_recorded(self, two_modules, monkeypatch, tmp_path):
        census = tmp_path / "census.tsv"
        monkeypatch.setenv(seam.CENSUS_ENV, str(census))
        with pytest.raises(AttributeError):
            probe.nowhere_to_be_found = 1
        assert not census.exists()

    def test_nothing_is_written_without_the_variable(
        self, two_modules, monkeypatch, tmp_path
    ):
        monkeypatch.delenv(seam.CENSUS_ENV, raising=False)
        here = tmp_path / "here"
        here.mkdir()
        monkeypatch.chdir(here)
        probe.shared = 1
        assert list(here.iterdir()) == []


class TestSourceAndCli:
    def test_source_text_is_the_whole_code_not_a_stub(self):
        text = seam.source_text()
        assert "def main(" in text and "def emit_result(" in text
        assert len(text.splitlines()) > 10_000

    def test_source_text_reads_every_module_of_a_package(self, tmp_path, monkeypatch):
        package = tmp_path / "pkg"
        package.mkdir()
        (package / "__init__.py").write_text("FIRST = 1\n", encoding="utf-8")
        (package / "inner.py").write_text("SECOND = 2\n", encoding="utf-8")
        module = throwaway("skillm._seam_pkg")
        module.__file__ = str(package / "__init__.py")
        module.__path__ = [str(package)]
        monkeypatch.setitem(sys.modules, module.__name__, module)
        text = seam.source_text()
        assert "FIRST = 1" in text and "SECOND = 2" in text
        assert "def main(" in text  # the rest of the code is still there

    def test_cli_runs_the_code_under_test(self, spec_home):
        assert seam.CLI[0] == sys.executable and Path(seam.CLI[1]).is_file()
        result = spec_home.run("--version")
        assert result.returncode == 0 and result.stdout.startswith("skillm")
