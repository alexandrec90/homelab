"""Which of the repository's data files a test opens, and whether its file says so.

`scripts/run-tests.py` runs a test for a changed data file only when the test file holds a
`# run-tests: reads <path>` line. `conftest.py` uses this to fail a test that opens one its
file does not name, so the lines cannot fall behind the tests.
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import subprocess
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from types import ModuleType

REPO = Path(__file__).resolve().parents[1]
# Python is left out because the runner finds a module's test by its name.
SOURCE = {".py", ".pyc", ".pyi"}
# Written by a run, or by the tools around it, and never committed.
UNTRACKED = {".git", ".venv", ".pytest_cache", ".ruff_cache", ".mypy_cache", "logs"}


def load_runner() -> ModuleType:
    spec = importlib.util.spec_from_file_location("run_tests", REPO / "scripts" / "run-tests.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["run_tests"] = module  # dataclasses reads its module's annotations here
    spec.loader.exec_module(module)
    return module


runner = load_runner()


def data_file(path: object, mode: object, root: Path = REPO) -> str | None:
    """`path` relative to `root` when opening it reads one of the repository's data files."""
    if not isinstance(path, str | bytes | os.PathLike):
        return None  # a file descriptor
    if isinstance(mode, str) and set(mode) & set("wax"):
        return None
    try:
        relative = Path(os.path.abspath(os.fsdecode(path))).relative_to(root)
    except ValueError:
        return None
    if not relative.parts or relative.parts[0] in UNTRACKED or relative.suffix in SOURCE:
        return None
    return relative.as_posix()


def read_by(event: str, args: tuple[object, ...], root: Path = REPO) -> str | None:
    """The data file of `root` that this audit event reads, if it reads one."""
    if event == "_winapi.CopyFile2":  # `shutil` on Windows, which opens nothing in Python
        return data_file(args[0], "r", root)
    if event != "open":
        return None
    path, mode, flags = args
    if mode is None and isinstance(flags, int) and flags & os.O_WRONLY:
        return None  # `os.open` gives no mode, and Python writes its `__pycache__` with it
    found = data_file(path, mode, root)
    # On Linux `shutil.rmtree` opens each folder by its bare name, relative to a `dir_fd` this
    # event leaves out, so a `scripts` deleted elsewhere looks like the repository's own.
    if mode is None and found is not None and not (root / found).is_file():
        return None
    return found


opened: set[str] = set()


def record(event: str, args: tuple[object, ...]) -> None:
    """The audit hook `conftest.py` installs."""
    path = read_by(event, args)
    if path is not None:
        opened.add(path)


# What pytest reads once and a test then uses: by test file, what importing it opened, and by
# fixture name, what setting it up opened.
at_import: dict[Path, set[str]] = {}
in_fixture: dict[str, set[str]] = {}


@contextlib.contextmanager
def recorded() -> Iterator[set[str]]:
    """The data files opened inside the block, filled in at its end and still in `opened`."""
    before = set(opened)
    opened.clear()
    inside: set[str] = set()
    try:
        yield inside
    finally:
        inside |= opened
        opened.update(before)


def used_by(test_file: Path, fixtures: Iterable[str]) -> set[str]:
    """What the running test opened, with what its file and its fixtures opened before it."""
    earlier = [at_import.get(test_file, set()), *(in_fixture.get(f, set()) for f in fixtures)]
    return opened.union(*earlier)


def undeclared(opened: set[str], test_file: Path) -> list[str]:
    """Each of `opened` that no `# run-tests: reads` line of `test_file` covers."""
    declared = runner.declared_reads(test_file.read_text(encoding="utf-8"))
    missing = sorted(path for path in opened if not runner.is_read(path, declared))
    unowned = ignored(missing) if missing else set()
    return [path for path in missing if path not in unowned]


def ignored(paths: list[str], root: Path = REPO) -> set[str]:
    """Those of `paths` that git ignores: no commit changes one, so no line need name it.

    Asked of git rather than listed in `UNTRACKED`, so a tool's new cache needs no edit here.
    None where git cannot say, which only makes the guard stricter.
    """
    try:
        answer = subprocess.run(
            ["git", "check-ignore", "--stdin", "-z"],  # noqa: S607 - git is wherever PATH has it
            cwd=root,
            input="\0".join(paths).encode(),
            capture_output=True,
            check=False,  # 1 is "none of them", 128 is "no repository here"
        )
    except OSError:
        return set()
    return {path for path in answer.stdout.decode().split("\0") if path}
