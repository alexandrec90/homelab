"""Measure whether the suite's guard fails a test file that hides a data file it reads.

`checks/hidden-read-fails-the-test.toml` runs this. The guard is this repository's own, copied
with the runner it asks; the test files it judges are written here, one per way of reading.
Standard library only: it runs with the machine's Python, and uv supplies pytest.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GUARD = ("tests/conftest.py", "tests/reads.py", "scripts/run-tests.py")
UV_PYTEST = ("uv", "run", "--no-project", "--with", "pytest", "python", "-m", "pytest")

HEAD = """
import shutil
from pathlib import Path
import pytest
DATA = Path(__file__).resolve().parents[1] / "data.toml"
"""
SHARED_FIXTURE = """
from pathlib import Path
import pytest

@pytest.fixture(scope="session")
def shared():
    return (Path(__file__).resolve().parent / "data.toml").read_text()
"""
READ_AT_IMPORT = "TEXT = DATA.read_text()\ndef test_it(): assert TEXT\n"

# Each reads `data.toml` and does not say so.
HIDDEN = {
    "body": "def test_it(): assert DATA.read_text()\n",
    "copy": "def test_it(tmp_path): shutil.copy(DATA, tmp_path / 'copy')\n",
    "import": READ_AT_IMPORT,
    "module_fixture": (
        "@pytest.fixture(scope='module')\ndef text(): return DATA.read_text()\n"
        "def test_it(text): assert text\n"
    ),
    "setup_module": "def setup_module(): DATA.read_text()\ndef test_it(): pass\n",
    # Set up once, for the first of the two: the second reads it as much.
    "session_fixture_1": "def test_it(shared): assert shared\n",
    "session_fixture_2": "def test_it(shared): assert shared\n",
}
HONEST = {
    "names_it": "# run-tests: reads data.toml\n" + READ_AT_IMPORT,
    "names_its_fixture": "# run-tests: reads data.toml\ndef test_it(shared): assert shared\n",
    "reads_nothing": "def test_it(): pass\n",
    # Linux opens the folder inside by its bare name, which is also a folder of the repository.
    "removes_a_folder": (
        "import tempfile\ndef test_it():\n"
        "    with tempfile.TemporaryDirectory() as folder: (Path(folder) / 'tests').mkdir()\n"
    ),
}


def write_suite(root: Path) -> None:
    for name in GUARD:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / name, root / name)
    (root / "data.toml").write_text("a = 1\n", encoding="utf-8")
    (root / "shared_fixture.py").write_text(SHARED_FIXTURE, encoding="utf-8")
    markers = "[pytest]\nmarkers =\n  ci_e2e: a tier\n  local: a tier\n"
    (root / "pytest.ini").write_text(markers, encoding="utf-8")
    for name, body in {**HIDDEN, **HONEST}.items():
        (root / "tests" / f"test_{name}.py").write_text(HEAD + body, encoding="utf-8")


def failed_files(output: str) -> set[str]:
    """The files pytest's short summary names as failed; the guard fails a test at teardown."""
    lines = [line.split() for line in output.splitlines()]
    named = [words[1] for words in lines if len(words) > 1 and words[0] in ("FAILED", "ERROR")]
    return {Path(name.split("::")[0]).stem.removeprefix("test_") for name in named}


def measure(pytest_command: Sequence[str] = UV_PYTEST) -> dict[str, int]:
    """The counts the check bounds, naming on stderr each file judged wrongly."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        root = Path(folder).resolve()
        write_suite(root)
        # The option, because pytest obeys a caller's `PY_COLORS` before `NO_COLOR`, and
        # `failed_files` finds no name in a coloured summary.
        command = [*pytest_command, "--color=no", "-p", "shared_fixture", "-rA", "tests"]
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
        done = subprocess.run(
            command, cwd=root, env=env, capture_output=True, encoding="utf-8", errors="replace"
        )
    if f"{len(HIDDEN) + len(HONEST)} passed" not in done.stdout:
        said = done.stdout[-3000:] + done.stderr[-3000:]
        raise RuntimeError(f"the test files did not run: {said}")
    failed = failed_files(done.stdout)
    let_through, wronged = HIDDEN.keys() - failed, HONEST.keys() & failed
    for name in sorted(let_through):
        print(f"a read hidden in {name} passed", file=sys.stderr)
    for name in sorted(wronged):
        print(f"{name} failed, and hides nothing", file=sys.stderr)
    return {
        "hidden_reads": len(HIDDEN),
        "hidden_reads_let_through": len(let_through),
        "honest_files_failed": len(wronged),
    }


def main() -> int:
    for name, value in measure().items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
