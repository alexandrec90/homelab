"""The helper that keeps a registry's rate limit from reading as a missing image."""

from __future__ import annotations

import subprocess

import pytest
from support import WAITS_SECONDS, past_rate_limit

# What ghcr.io said to the PR Gate on 2026-12-27.
BUSY = (
    "ERROR: httpReadSeeker: failed open: unexpected status from GET request to https://ghcr.io/v2/"
    "immich-app/immich-server/manifests/sha256:fc88: 429 Too Many Requests\n"
    "toomanyrequests: retry-after: 220.06µs, allowed: 44000/minute\n"
)
MISSING = "ERROR: ghcr.io/immich-app/immich-server:v0: not found\n"


def answer(stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["docker"], 1 if stderr else 0, "", stderr)


@pytest.mark.parametrize(
    ("answers", "waits"),
    [
        ([answer()], []),
        ([answer(BUSY), answer()], [1]),
        ([answer(BUSY), answer(BUSY), answer(MISSING)], [1, 3]),
        ([answer(MISSING)], []),
        ([answer(BUSY)] * (len(WAITS_SECONDS) + 1), list(WAITS_SECONDS)),
    ],
    ids=["served", "busy-once", "busy-then-missing", "missing", "busy-throughout"],
)
def test_only_a_rate_limit_is_asked_again(answers, waits):
    """Regression guard: one 429 from ghcr.io failed the E2E job for a pin that was there."""
    left, waited = iter(answers), []
    assert past_rate_limit(lambda: next(left), waited.append) is answers[-1]
    assert waited == waits
    assert list(left) == []
