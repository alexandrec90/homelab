"""Fails a test that reads a data file of the repository its own file does not name."""

from __future__ import annotations

import sys

import pytest
import reads

opened: set[str] = set()


def record(event: str, args: tuple[object, ...]) -> None:
    if event == "open":
        path = reads.data_file(args[0], args[1])
        if path is not None:
            opened.add(path)


sys.addaudithook(record)


@pytest.fixture(autouse=True)
def names_what_it_reads(request):
    opened.clear()
    yield
    # `run-tests.py` never runs these two, so a line in their file would select nothing.
    if request.node.get_closest_marker("ci_e2e") or request.node.get_closest_marker("local"):
        return
    missing = reads.undeclared(set(opened), request.node.path)
    if missing:
        named = ", ".join(missing[:3]) + (f" and {len(missing) - 3} more" if missing[3:] else "")
        pytest.fail(
            f"{request.node.path.name} reads {named}: name it, or its folder ending in a slash, on"
            " the line `# run-tests: reads <path> ...` of that test file, or a change to it alone"
            " will not run this test"
        )
