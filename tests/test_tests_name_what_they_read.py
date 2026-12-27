"""A change to a data file alone runs the tests that read it, and a test that hides one fails."""

from __future__ import annotations

import importlib.util
import os
import shutil
import tomllib
from pathlib import Path

import pytest
import reads

# run-tests: reads checks/tests-name-what-they-read.toml
REPO = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "tests_name_what_they_read", REPO / "checks" / "tests_name_what_they_read.py"
)
assert SPEC is not None
assert SPEC.loader is not None
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)


@pytest.mark.parametrize(
    ("path", "test"),
    [
        ("inventory.toml", "tests/test_fleet.py"),
        ("stacks/media/stack.toml", "tests/test_fleet.py"),
        ("stacks/photos/compose.yaml", "tests/test_immich_release.py"),
        (".devkit.toml", "tests/test_e2e.py"),
    ],
)
def test_a_change_to_one_data_file_runs_the_test_that_reads_it(path, test):
    """Regression guard: none of these ran, inventory.toml's change running nothing at all."""
    assert test in reads.runner.tests_for([path], REPO)[0]


def test_the_check_meets_its_own_bounds(capsys):
    assert check.main() == 0
    lines = capsys.readouterr().out.splitlines()
    measured = {name: int(value) for name, value in (line.split(" = ") for line in lines)}
    text = (REPO / "checks" / "tests-name-what-they-read.toml").read_text(encoding="utf-8")
    bounds = tomllib.loads(text)["measure"]
    assert measured.keys() == bounds.keys()
    for name, bound in bounds.items():
        assert bound.get("min", 0) <= measured[name] <= bound.get("max", 10**9), name


def test_the_check_counts_a_file_that_runs_nothing_and_a_missed_reader(capsys):
    files = ["inventory.toml", ".devkit.toml", "README.md"]
    run = {"inventory.toml": [], ".devkit.toml": ["tests/test_pins.py"]}
    assert check.measure(files, run.__getitem__) == {
        "files_checked": 2,
        "files_that_run_nothing": 1,
        "readers_missed": 3,
    }
    assert ".devkit.toml does not run tests/test_e2e.py\n" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("path", "mode", "expected"),
    [
        ("inventory.toml", "r", "inventory.toml"),
        ("stacks/audio/compose.yaml", "rb", "stacks/audio/compose.yaml"),
        ("stacks/../inventory.toml", None, "inventory.toml"),
        ("inventory.toml", "w", None),
        ("homelab/fleet.py", "r", None),
        ("logs/ship-intent.md", "r", None),
        ("../elsewhere.toml", "r", None),
    ],
)
def test_data_file_knows_a_read_of_the_repositorys_data(tmp_path, path, mode, expected):
    assert reads.data_file(tmp_path / path, mode, tmp_path) == expected


def test_data_file_ignores_a_file_descriptor():
    assert reads.data_file(3, "r") is None


@pytest.mark.parametrize("copy", [shutil.copy, shutil.copy2, shutil.copyfile])
def test_a_copy_is_recorded_as_a_read(tmp_path, copy):
    """Regression guard: Windows recorded no copy, so a line passed there and failed in CI."""
    path = "checks/tests-name-what-they-read.toml"
    reads.opened.clear()
    copy(REPO / path, tmp_path / "copy.toml")
    assert reads.opened == {path}


@pytest.mark.parametrize(
    ("event", "mode", "flags", "expected"),
    [
        ("open", "r", os.O_RDONLY, "inventory.toml"),
        ("open", None, os.O_RDONLY, "inventory.toml"),
        ("open", None, os.O_CREAT | os.O_EXCL | os.O_WRONLY, None),
        ("open", "w", os.O_CREAT | os.O_WRONLY, None),
        ("os.remove", "r", os.O_RDONLY, None),
    ],
)
def test_read_by_leaves_out_a_write(tmp_path, event, mode, flags, expected):
    """Regression guard: Python writing `__pycache__` in a fresh checkout failed a test."""
    (tmp_path / "inventory.toml").touch()
    args = (str(tmp_path / "inventory.toml"), mode, flags)
    assert reads.read_by(event, args, tmp_path) == expected


@pytest.mark.parametrize("name", ["scripts", "cache"])
def test_read_by_leaves_out_a_folder_opened_to_delete_it(tmp_path, monkeypatch, name):
    """Regression guard: on Linux, a test that deleted a folder named `scripts` failed."""
    (tmp_path / "scripts").mkdir()
    monkeypatch.chdir(tmp_path)
    assert reads.read_by("open", (name, None, os.O_RDONLY), tmp_path) is None


def test_deleting_a_folder_elsewhere_is_not_a_read(tmp_path, monkeypatch):
    monkeypatch.chdir(REPO)
    (tmp_path / "gone" / "scripts" / "cache").mkdir(parents=True)
    reads.opened.clear()
    shutil.rmtree(tmp_path / "gone")
    assert reads.opened == set()


def test_read_by_knows_the_event_of_a_windows_copy(tmp_path):
    args = (str(tmp_path / "inventory.toml"), str(tmp_path / "copy.toml"), 8)
    assert reads.read_by("_winapi.CopyFile2", args, tmp_path) == "inventory.toml"


def test_undeclared_lists_only_what_no_line_covers(tmp_path):
    test = tmp_path / "test_x.py"
    test.write_text("# run-tests: reads stacks/ .env.example\n", encoding="utf-8")
    opened = {"stacks/audio/compose.yaml", ".env.example", "inventory.toml"}
    assert reads.undeclared(opened, test) == ["inventory.toml"]


def test_undeclared_leaves_out_what_git_ignores(tmp_path):
    """Regression guard: Hypothesis's own cache, written by the run, failed `test_stack.py`."""
    test = tmp_path / "test_x.py"
    test.write_text("", encoding="utf-8")
    opened = {".hypothesis/unicode_data/16.0.0/charmap.json.gz", "inventory.toml"}
    assert reads.undeclared(opened, test) == ["inventory.toml"]


def test_ignored_is_nothing_where_there_is_no_repository(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert reads.ignored([".hypothesis/x"], tmp_path) == set()


def test_ignored_is_nothing_without_git(monkeypatch):
    def no_git(*_args, **_kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(reads.subprocess, "run", no_git)
    assert reads.ignored([".hypothesis/x"]) == set()
