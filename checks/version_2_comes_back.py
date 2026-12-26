"""Measure whether version 2 of Audiobookshelf is back after each way a carry-over can fail.

`audiobookshelf-2-comes-back.toml` runs this. In a work folder, with the real images, it
starts version 2 and gives it a user. Then for every step of the real
`scripts/audiobookshelf-major.py`, one failure each (`FAILURES`):

1. version 2 is removed and version 3 started in its place, as a rollout does, until
   version 3 is seen refusing and restarting with nothing answering on the port;
2. the script runs from its own `main`, and that step fails;
3. version 2 is asked for its status and to log its user in, from outside the container, on
   the port people use;
4. version 2's folder, as it was when version 2 started again, is compared with how version
   2 had left it.

It cannot meet a real Audiobookshelf: the container and the Compose project have names of
their own, and it stops before starting anything when the port is taken. The port keeps its
number and is opened to this PC alone. Standard library only.
"""

from __future__ import annotations

import argparse
import dataclasses
import functools
import hashlib
import http.client
import importlib.util
import json
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path
from types import ModuleType
from typing import Any

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "audiobookshelf-major.py"
COMPOSE_FILE = Path("stacks") / "audio" / "compose.yaml"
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
PORT = 13378
PUBLISHED = f"{PORT}:80"
LOOPBACK = "127.0.0.1"
USER = {"username": "root", "password": "check-password"}  # pragma: allowlist secret
REFUSAL = "Version 2 data is waiting"
# More than any disk has free, so the script's own space check is what fails.
NO_DISK_HAS = 10**18
# A minute at the least, polled often: seven failures each wait three times.
ANSWER_ATTEMPTS = 240
POLL_SECONDS = 0.25
# Of the script's own two-second waits, for a version 3 that is known never to answer.
CRASH_ATTEMPTS = 2

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]
Ask = Callable[..., "dict[str, Any] | None"]
Sleep = Callable[[float], None]


@dataclasses.dataclass
class Rig:
    """The host being measured: the script as loaded, its folders, and the way to Docker."""

    major: ModuleType
    host: Any
    work: Path
    run: Runner
    ask: Ask
    sleep: Sleep = time.sleep


def load_script(path: Path = SCRIPT) -> ModuleType:
    """The carry-over script, told to use a container name of this check's."""
    spec = importlib.util.spec_from_file_location("audiobookshelf_major_check", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"{path} is not a Python file")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses reads its module's annotations here
    spec.loader.exec_module(module)
    replace_in(module, OLD_CONTAINER=CONTAINER)
    return module


def replace_in(module: ModuleType, **names: object) -> None:
    for name, value in names.items():
        setattr(module, name, value)


def on_loopback(command: Sequence[str]) -> list[str]:
    """`command` with what it publishes open to this PC alone, on the same port."""
    kept = list(command)
    for at, word in enumerate(kept[:-1]):
        if word == "--publish":
            kept[at + 1] = f"{LOOPBACK}:{kept[at + 1]}"
    return kept


def port_taken(port: int = PORT, timeout: float = 5) -> bool:
    try:
        with socket.create_connection((LOOPBACK, port), timeout=timeout):
            return True
    except OSError:
        return False


def ask_port(path: str, body: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """What the server on the published port replies, or None when it does not."""
    # Windows retries a refused connection for two seconds. One that will be accepted on
    # loopback is accepted in milliseconds.
    if not port_taken(timeout=0.5):
        return None
    request = urllib.request.Request(
        f"http://{LOOPBACK}:{PORT}{path}",
        data=None if body is None else json.dumps(body).encode(),
        headers={"content-type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as reply:
            text = reply.read().decode()
        said = json.loads(text) if text.startswith("{") else {}
    except (OSError, http.client.HTTPException, ValueError):
        return None
    return said


def swap(text: str, old: str, new: str) -> str:
    """`text` with its one `old` replaced; a stack that changed shape must not pass unseen."""
    if text.count(old) != 1:
        raise ValueError(f"the audio stack has {text.count(old)} of {old!r}, not one")
    return text.replace(old, new)


def write_compose(work: Path, old: str = "", new: str = "") -> None:
    """The real stack on this PC's loopback, with `old` in it broken into `new` if given."""
    text = (REPO / COMPOSE_FILE).read_text(encoding="utf-8")
    text = swap(text, f'"{PUBLISHED}"', f'"{LOOPBACK}:{PUBLISHED}"')
    if old:
        text = swap(text, old, new)
    (work / COMPOSE_FILE).write_text(text, encoding="utf-8", newline="\n")


def make_host(major: ModuleType, work: Path) -> Any:
    """A host with the audio stack in `work`, under a Compose project of this check's."""
    for name in ("homelab", "stacks"):
        ignore = shutil.ignore_patterns("__pycache__")
        shutil.copytree(REPO / name, work / name, ignore=ignore)
    write_compose(work)
    (work / "inventory.toml").write_text(INVENTORY, encoding="utf-8")
    (work / ".env").write_text("TZ=Etc/UTC\n", encoding="utf-8")
    host = major.read_host(work, MACHINE)
    for name in ("config", "metadata"):
        (host.old / name).mkdir(parents=True, exist_ok=True)
    compose = list(host.compose)
    compose[compose.index("--project-name") + 1] = PROJECT
    return dataclasses.replace(host, compose=tuple(compose))


def fingerprint(folder: Path) -> dict[str, tuple[int, str]]:
    """Every file's modification time and contents."""
    return {
        path.relative_to(folder).as_posix(): (
            path.stat().st_mtime_ns,
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        for path in folder.rglob("*")
        if path.is_file()
    }


# One failure for each step of `migrate`. Each breaks that step on the rig, and returns the
# runner the script then gets.


def stop_refused(_rig: Rig, run: Runner) -> Runner:
    """Docker fails to stop the service, once."""
    refused: list[Sequence[str]] = []

    def refusing(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if "compose" in command and "stop" in command and not refused:
            refused.append(command)
            return subprocess.CompletedProcess(command, 1, "", "refused by the check")
        return run(command)

    return refusing


def no_backup_folder(rig: Rig, run: Runner) -> Runner:
    backup_root(rig, "no_backup_folder").write_text("a file where the folder goes")
    return run


def out_of_space(rig: Rig, run: Runner) -> Runner:
    replace_in(rig.major, SPARE_BYTES=NO_DISK_HAS)
    return run


def copy_blocked(rig: Rig, run: Runner) -> Runner:
    """The backup is made, and the database cannot be written into version 3's folder."""
    partial_database(rig).mkdir(parents=True)
    return run


def version_3_missing(rig: Rig, run: Runner) -> Runner:
    """`docker compose up` fails, for an image that is not here and may not be pulled."""
    image = f"ghcr.io/advplyr/audiobookshelf:{rig.major.TARGET_MAJOR}."
    write_compose(rig.work, image, f"homelab-check/no-such-image:{rig.major.TARGET_MAJOR}.")
    text = (rig.work / COMPOSE_FILE).read_text(encoding="utf-8")
    text = swap(
        text, f"  {rig.major.SERVICE}:\n", f"  {rig.major.SERVICE}:\n    pull_policy: never\n"
    )
    (rig.work / COMPOSE_FILE).write_text(text, encoding="utf-8", newline="\n")
    return run


def version_3_crashes(rig: Rig, run: Runner) -> Runner:
    """Version 3 starts, exits and restarts for ever."""
    write_compose(rig.work, "exec node dist-server/index.js", "exit 1")
    waiting = functools.partial(rig.major.wait_until_running, attempts=CRASH_ATTEMPTS)
    replace_in(rig.major, wait_until_running=waiting)
    return run


def rows_lost(rig: Rig, run: Runner) -> Runner:
    """Version 3 runs and answers on the port, without a user version 2 had."""

    def losing(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
        done = run(command)
        if "exec" in command and done.returncode == 0:
            with closing(sqlite3.connect(rig.host.new / rig.major.DATABASE, timeout=30)) as db:
                db.execute("DELETE FROM users")
                db.commit()
        return done

    return losing


# By name: how the step is broken, and what the script's report then says went wrong.
FAILURES: dict[str, tuple[Callable[[Rig, Runner], Runner], str]] = {
    "stop_refused": (stop_refused, "stopping Audiobookshelf failed"),
    "no_backup_folder": (no_backup_folder, "backup-no_backup_folder"),
    "out_of_space": (out_of_space, "bytes free"),
    "copy_blocked": (copy_blocked, ".sqlite.partial"),
    "version_3_missing": (version_3_missing, "starting version 3 failed"),
    "version_3_crashes": (version_3_crashes, "the new version did not answer"),
    "rows_lost": (rows_lost, "version 3 lost rows"),
}


def backup_root(rig: Rig, name: str) -> Path:
    return rig.work / f"backup-{name}"


def partial_database(rig: Rig) -> Path:
    database = rig.host.new / rig.major.DATABASE
    return database.with_name(database.name + ".partial")


def version_2_status(rig: Rig, attempts: int = ANSWER_ATTEMPTS) -> dict[str, Any]:
    """What version 2 says on the port, or nothing if it never answers there."""
    for _ in range(attempts):
        said = rig.ask("/status")
        if said and str(said.get("serverVersion")).startswith("2."):
            return said
        rig.sleep(POLL_SECONDS)
    return {}


def version_3_containers(rig: Rig, *states: str) -> list[str]:
    """The ids of the Compose project's containers, in any of `states` or whatever theirs."""
    command = ["docker", "ps", "--all", "--quiet", "--filter"]
    command.append(f"label=com.docker.compose.project={PROJECT}")
    for state in states:
        command += ["--filter", f"status={state}"]
    done = rig.run(command)
    rig.major.must(done, "listing version 3's containers")
    return done.stdout.split()


def refused_and_restarted(rig: Rig) -> bool:
    """Whether version 3 has refused version 2's data and been restarted for it."""
    for container in version_3_containers(rig):
        count = rig.run(["docker", "inspect", "--format", "{{.RestartCount}}", container])
        logs = rig.run(["docker", "logs", container])
        if count.stdout.strip() not in ("", "0") and REFUSAL in logs.stdout + logs.stderr:
            return True
    return False


def roll_out(rig: Rig) -> bool:
    """Replace version 2 with version 3. Whether that left what the owner's symptom was:
    version 3 refusing again and again, and nothing on the port."""
    must, compose = rig.major.must, rig.host.compose
    must(rig.run([*compose, "rm", "--stop", "--force", rig.major.SERVICE]), "removing version 3")
    write_compose(rig.work)
    up = [*compose, "up", "--detach", "--no-deps", rig.major.SERVICE]
    must(rig.run(up), "rolling version 3 out")
    for _ in range(ANSWER_ATTEMPTS):
        if refused_and_restarted(rig):
            return rig.ask("/status") is None
        rig.sleep(POLL_SECONDS)
    return False


def carry_over(rig: Rig, name: str) -> tuple[dict[str, Any], dict[str, tuple[int, str]]]:
    """Run the script with step `name` broken: its report, and version 2's folder as it was
    when version 2 was started again (or, if it was not, when the script ended)."""
    rig.major = major = load_script()
    run = FAILURES[name][0](rig, rig.run)
    seen: list[dict[str, tuple[int, str]]] = []

    def watching(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
        if list(command[:2]) == ["docker", "run"]:
            seen.append(fingerprint(rig.host.old))
        return run(command)

    report = rig.work / f"report-{name}.json"
    replace_in(major, ARTIFACT=report, read_host=lambda *_: rig.host, run_in=lambda _: watching)
    try:
        major.main(["--backup-root", str(backup_root(rig, name))])
    finally:
        shutil.rmtree(partial_database(rig), ignore_errors=True)
    folder = seen[0] if seen else fingerprint(rig.host.old)
    return json.loads(report.read_text(encoding="utf-8")), folder


def remove_version_2(rig: Rig) -> None:
    """As a rollout does. Absent is as good: an earlier failure may have left none."""
    rig.run(["docker", "stop", CONTAINER])
    rig.run(["docker", "rm", "--force", CONTAINER])


def measure_failure(rig: Rig, name: str) -> dict[str, int]:
    """One failed carry-over, from version 2 running to whatever it leaves running."""
    remove_version_2(rig)
    before = fingerprint(rig.host.old)
    refused = roll_out(rig)
    report, after = carry_over(rig, name)
    status = version_2_status(rig)
    changed = [path for path in before | after if before.get(path) != after.get(path)]
    result = {
        "failures_forced": int(
            report["status"] == "failed" and FAILURES[name][1] in str(report.get("error"))
        ),
        "version_3_refused_first": int(refused),
        "version_2_answers": int(bool(status)),
        "version_2_logs_in": int(
            bool(status) and bool((rig.ask("/login", USER) or {}).get("user"))
        ),
        "version_3_still_up": len(version_3_containers(rig, "running", "restarting")),
        "folder_files_changed": len(changed),
        "folder_files_compared": len(before),
    }
    said = {"error": report.get("error"), "running": report.get("running"), "changed": changed}
    print(json.dumps({"failure": name, **result, **said}))
    return result


def measure(rig: Rig) -> dict[str, int]:
    """Raises when version 2 could not be set up, since that says nothing about the script."""
    rig.major.must(rig.run(rig.major.old_version_command(rig.host)), "starting version 2")
    if not version_2_status(rig):
        raise rig.major.MigrationError("version 2 never answered, so nothing was measured")
    rig.ask("/init", {"newRoot": USER})
    if not (rig.ask("/login", USER) or {}).get("user"):
        raise rig.major.MigrationError("version 2 took no user, so nothing was measured")
    results = {name: measure_failure(rig, name) for name in FAILURES}
    totals = {key: sum(one[key] for one in results.values()) for key in results["out_of_space"]}
    # The fewest, not the sum: one empty folder would otherwise hide behind the others.
    totals["folder_files_compared"] = min(one["folder_files_compared"] for one in results.values())
    return {"out_of_space": results["out_of_space"]["failures_forced"], **totals}


def clean_up(rig: Rig) -> None:
    rig.run(["docker", "rm", "--force", CONTAINER])
    rig.run([*rig.host.compose, "down", "--timeout", "5"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--work", type=Path, required=True, help="an empty folder to use")
    work = parser.parse_args(argv).work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    major = load_script()
    real = major.run_in(work)

    def run(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return real(on_loopback(command))

    rig = Rig(major, make_host(major, work), work, run, ask_port)
    clean_up(rig)  # what a run that was killed left
    if port_taken():
        print(f"port {PORT} is in use on this PC, so nothing was started or measured")
        return 1
    try:
        for name, value in measure(rig).items():
            print(f"{name} = {value}")
    finally:
        clean_up(rig)
    return 0


if __name__ == "__main__":
    sys.exit(main())
