"""Measure whether a change to one data file alone runs every test that reads it.

`checks/tests-name-what-they-read.toml` runs this. `READERS` is written from what each test
opens, not from the `# run-tests: reads` lines, which are what is being measured.
`tests/conftest.py` keeps the lines complete as tests are added.
Standard library only: it runs with the machine's Python.
"""

from __future__ import annotations

import fnmatch
import importlib.util
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

REPO = Path(__file__).resolve().parents[1]

# Each pattern of data files, and the tests that open what it matches. `*` crosses folders.
READERS: dict[str, tuple[str, ...]] = {
    "inventory.toml": ("test_audiobookshelf_major", "test_fleet"),
    "stacks/*": (
        "test_audiobookshelf_major",
        "test_fleet",
        "test_nextcloud_db_major",
        "test_stack",
    ),
    "stacks/audio/compose.yaml": ("test_version_2_comes_back",),
    "stacks/photos/compose.yaml": ("test_immich_release",),
    ".env.example": ("test_stack",),
    ".devkit.toml": ("test_e2e", "test_pins"),
    ".github/dependabot.yml": (
        "test_immich_release",
        "test_nextcloud_db_major",
        "test_pins",
        "test_stack",
    ),
    ".github/workflows/*.yml": ("test_pins",),
    ".github/workflows/immich-release.yml": ("test_immich_release",),
    "checks/audiobookshelf-2-comes-back.toml": ("test_version_2_comes_back",),
}


def load_runner(root: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("run_tests", root / "scripts" / "run-tests.py")
    if spec is None or spec.loader is None:
        raise ImportError(f"no scripts/run-tests.py under {root}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["run_tests"] = module  # dataclasses reads its module's annotations here
    spec.loader.exec_module(module)
    return module


def readers_of(path: str) -> set[str]:
    return {
        f"tests/{name}.py"
        for pattern, names in READERS.items()
        if fnmatch.fnmatchcase(path, pattern)
        for name in names
    }


def measure(files: list[str], tests_run_for: Callable[[str], list[str]]) -> dict[str, int]:
    """The counts the check bounds, naming on stderr each file that falls short."""
    checked = nothing = missed = 0
    for path in files:
        expected = readers_of(path)
        if not expected:
            continue
        checked += 1
        run = set(tests_run_for(path))
        nothing += not run
        missed += len(expected - run)
        if expected - run:
            print(f"{path} does not run {', '.join(sorted(expected - run))}", file=sys.stderr)
    return {"files_checked": checked, "files_that_run_nothing": nothing, "readers_missed": missed}


def main() -> int:
    runner = load_runner(REPO)
    tracked = subprocess.run(
        ["git", "ls-files"], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    for name, value in measure(tracked, lambda path: runner.tests_for([path], REPO)[0]).items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
