"""Fails a test that reads a data file of the repository its own file does not name.

It counts what the test opens, what its file opens when imported and what its fixtures open,
one set up for an earlier test included. It cannot see a child process, and a module that two
test files import is read once, so only the first of them is held to what that module opens.
"""

from __future__ import annotations

import sys

import pytest
import reads

sys.addaudithook(reads.record)


class Recorder:
    """A plugin of its own: pytest calls no hook of this file for a session's fixture."""

    @pytest.hookimpl(wrapper=True)
    def pytest_make_collect_report(self, collector):
        with reads.recorded() as inside:
            report = yield
        reads.at_import.setdefault(collector.path, set()).update(inside)
        return report

    @pytest.hookimpl(wrapper=True)
    def pytest_fixture_setup(self, fixturedef):
        with reads.recorded() as inside:
            value = yield
        reads.in_fixture[fixturedef.argname] = inside
        return value

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(self):
        reads.opened.clear()


def pytest_configure(config):
    config.pluginmanager.register(Recorder(), "names-what-it-reads")


@pytest.fixture(autouse=True)
def names_what_it_reads(request):
    yield
    # `run-tests.py` never runs these two, so a line in their file would select nothing.
    if request.node.get_closest_marker("ci_e2e") or request.node.get_closest_marker("local"):
        return
    used = reads.used_by(request.node.path, request.fixturenames)
    missing = reads.undeclared(used, request.node.path)
    if missing:
        named = ", ".join(missing[:3]) + (f" and {len(missing) - 3} more" if missing[3:] else "")
        pytest.fail(
            f"{request.node.path.name} reads {named}: name it, or its folder ending in a slash, on"
            " the line `# run-tests: reads <path> ...` of that test file, or a change to it alone"
            " will not run this test"
        )
