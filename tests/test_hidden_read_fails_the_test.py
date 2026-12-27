"""The guard in `conftest.py` fails a test file that hides a read, wherever it reads."""

from __future__ import annotations

import importlib.util
import sys
import tomllib
from pathlib import Path

import pytest
import reads

# run-tests: reads checks/hidden-read-fails-the-test.toml
REPO = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "hidden_read_fails_the_test", REPO / "checks" / "hidden_read_fails_the_test.py"
)
assert SPEC is not None
assert SPEC.loader is not None
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)

PYTEST = (sys.executable, "-m", "pytest")


def test_the_check_meets_its_own_bounds(monkeypatch, capsys):
    """Regression guard: a read at import or in a module's fixture passed unseen."""
    measured = check.measure(PYTEST)
    text = (REPO / "checks" / "hidden-read-fails-the-test.toml").read_text(encoding="utf-8")
    bounds = tomllib.loads(text)["measure"]
    assert measured.keys() == bounds.keys()
    for name, bound in bounds.items():
        assert bound.get("min", 0) <= measured[name] <= bound.get("max", 10**9), name

    monkeypatch.setattr(check, "measure", lambda: measured)
    assert check.main() == 0
    assert "hidden_reads_let_through = 0\n" in capsys.readouterr().out


def test_the_check_counts_what_a_missing_guard_lets_through(monkeypatch):
    def without_guard(root):
        write_suite(root)
        (root / "tests" / "conftest.py").unlink()

    write_suite = check.write_suite
    monkeypatch.setattr(check, "write_suite", without_guard)
    assert check.measure(PYTEST)["hidden_reads_let_through"] == len(check.HIDDEN)


def test_the_check_reads_the_summary_where_colour_is_forced(monkeypatch):
    """Regression: `PY_COLORS=1` coloured the summary, and every hidden read counted as passed."""
    monkeypatch.setenv("PY_COLORS", "1")
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert check.measure(PYTEST)["hidden_reads_let_through"] == 0


def test_the_check_is_an_error_when_its_tests_do_not_run():
    with pytest.raises(RuntimeError, match="did not run"):
        check.measure((sys.executable, "-c", "print('no tests')"))


def test_failed_files_reads_the_short_summary():
    said = "PASSED tests/test_a.py::test_it\nERROR tests/test_b.py::test_it - Failed: b\n"
    assert check.failed_files(said + "FAILED tests/test_c.py::test_it - x\n") == {"b", "c"}


def test_recorded_gives_what_the_block_opened_and_keeps_what_came_before(monkeypatch):
    monkeypatch.setattr(reads, "opened", {"before.toml"})
    with reads.recorded() as inside:
        reads.opened.add("inside.toml")
    assert inside == {"inside.toml"}
    assert reads.opened == {"before.toml", "inside.toml"}


def test_used_by_adds_the_reads_of_the_file_and_its_fixtures(monkeypatch):
    here, other = Path("test_a.py"), Path("test_b.py")
    monkeypatch.setattr(reads, "opened", {"body.toml"})
    monkeypatch.setattr(reads, "at_import", {here: {"import.toml"}, other: {"other.toml"}})
    monkeypatch.setattr(reads, "in_fixture", {"mine": {"fixture.toml"}, "unused": {"no.toml"}})
    assert reads.used_by(here, ["mine", "tmp_path"]) == {"body.toml", "import.toml", "fixture.toml"}
