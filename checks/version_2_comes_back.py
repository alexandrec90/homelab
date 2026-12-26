"""Measure whether version 2 of Audiobookshelf runs after a carry-over that has no disk space.

`audiobookshelf-2-comes-back.toml` runs this. It drives the real
`scripts/audiobookshelf-major.py` with the real version 2 image, in a work folder:

1. version 2 starts on empty folders and makes its database, then is removed, as a rollout
   removes it;
2. the carry-over runs, asking for more spare space than any disk has;
3. version 2 is asked for its status.

It cannot meet a real Audiobookshelf on this machine: the container and the Compose project
have names of their own, and no port is published. Standard library only.
"""

from __future__ import annotations

import argparse
import dataclasses
import importlib.util
import json
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from types import ModuleType

REPO = Path(__file__).resolve().parents[1]
CONTAINER = "homelab-check-audiobookshelf-2"
PROJECT = "homelab-check"
MACHINE = "check"
INVENTORY = f"""domain = "home.arpa"
[machines.{MACHINE}]
address = "10.0.0.1"
memory_mb = 1000000
stacks = ["audio"]
[machines.other]
address = "10.0.0.2"
memory_mb = 1000000
stacks = ["proxy"]
"""
# More than any disk has free, so the script's own space check is what fails.
NO_DISK_HAS = 10**18
ANSWER_ATTEMPTS = 60

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


def load_script(path: Path) -> ModuleType:
    """The carry-over script, told to use a container name and a space limit of this check's."""
    spec = importlib.util.spec_from_file_location("audiobookshelf_major_check", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"{path} is not a Python file")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses reads its module's annotations here
    spec.loader.exec_module(module)
    module.OLD_CONTAINER = CONTAINER
    module.SPARE_BYTES = NO_DISK_HAS
    return module


def unpublished(command: Sequence[str]) -> list[str]:
    """`command` without its `--publish`, so this never takes a port a real server uses."""
    kept = list(command)
    while "--publish" in kept:
        at = kept.index("--publish")
        del kept[at : at + 2]
    return kept


def make_host(major: ModuleType, work: Path) -> object:
    """A host with the audio stack in `work`, under a Compose project of this check's."""
    for name in ("homelab", "stacks"):
        ignore = shutil.ignore_patterns("__pycache__")
        shutil.copytree(REPO / name, work / name, ignore=ignore)
    (work / "inventory.toml").write_text(INVENTORY, encoding="utf-8")
    (work / ".env").write_text("TZ=Etc/UTC\n", encoding="utf-8")
    host = major.read_host(work, MACHINE)
    for name in ("config", "metadata"):
        (host.old / name).mkdir(parents=True, exist_ok=True)
    compose = list(host.compose)
    compose[compose.index("--project-name") + 1] = PROJECT
    return dataclasses.replace(host, compose=tuple(compose))


def version_answering(run: Runner, sleep: Callable[[float], None], attempts: int) -> str:
    """The version the container reports, or nothing if it never answers."""
    ask = ["docker", "exec", CONTAINER, "wget", "-qO-", "http://127.0.0.1/status"]
    for _ in range(attempts):
        done = run(ask)
        if done.returncode == 0:
            return str(json.loads(done.stdout).get("serverVersion"))
        if "No such container" in done.stderr:
            return ""
        sleep(1)
    return ""


def measure(
    major: ModuleType, host: object, run: Runner, sleep: Callable[[float], None] = time.sleep
) -> dict[str, int]:
    """Raises when version 2 could not be set up, since that says nothing about the script."""
    major.must(run(major.old_version_command(host)), "starting version 2")
    if not version_answering(run, sleep, ANSWER_ATTEMPTS):
        raise major.MigrationError("version 2 never answered, so nothing was measured")
    major.must(run(["docker", "stop", CONTAINER]), "stopping version 2")
    major.must(run(["docker", "rm", CONTAINER]), "removing version 2")
    try:
        report = major.migrate(host, run, host.data_root / major.BACKUP_FOLDER, "check", sleep)
    except major.MigrationError as error:
        report = {"status": "failed", "error": str(error)}
    print(json.dumps(report))
    version = version_answering(run, sleep, ANSWER_ATTEMPTS)
    return {
        "out_of_space": int("bytes free" in str(report.get("error"))),
        "version_2_answers": int(version.startswith("2.")),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--work", type=Path, required=True, help="an empty folder to use")
    work = parser.parse_args(argv).work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    major = load_script(REPO / "scripts" / "audiobookshelf-major.py")
    real = major.run_in(work)

    def run(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return real(unpublished(command))

    run(["docker", "rm", "--force", CONTAINER])
    try:
        for name, value in measure(major, make_host(major, work), run).items():
            print(f"{name} = {value}")
    finally:
        run(["docker", "rm", "--force", CONTAINER])
    return 0


if __name__ == "__main__":
    sys.exit(main())
