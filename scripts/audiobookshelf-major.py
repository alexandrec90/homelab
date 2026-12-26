"""Carry a machine's Audiobookshelf 2 data over to version 3, with a way back.

Version 3 keeps its data in a folder of its own, `audiobookshelf-3` under `DATA_ROOT`, and
its container refuses to start while version 2's folder holds a database that has not been
carried over (`stacks/audio/compose.yaml`). This is what carries it, on the machine that
runs the `audio` stack:

    python3 scripts/audiobookshelf-major.py

1. stops Audiobookshelf, and nothing else;
2. backs its data up beside it, the database through SQLite's own backup;
3. restores that backup into the new folder, so what version 3 opens is a tested restore;
4. starts version 3 and compares every table's row count with version 2's;
5. if any of that fails, starts version 2 again on its own folder, which nothing here
   writes to.

A machine with no version 2 data, or one already carried over, is left as it is. The old
folder and the backup are never deleted. Every run writes `logs/audiobookshelf-major.json`.
Standard library only: a host has no virtualenv.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from homelab import envfile, render  # noqa: E402 - the checkout is put on the path above
from homelab.deploy import (  # noqa: E402 - as above
    ENV_FILE,
    compose_command,
    host_ids,
    prepare,
    resolve_machine,
)
from homelab.fleet import FleetError  # noqa: E402 - as above

ARTIFACT = REPO / "logs" / "audiobookshelf-major.json"
SERVICE = "audiobookshelf"
TARGET_MAJOR = 3
OLD_IMAGE = "ghcr.io/advplyr/audiobookshelf:2.39.0"
OLD_CONTAINER = "audiobookshelf-2"
OLD_FOLDER = "audiobookshelf"
NEW_FOLDER = "audiobookshelf-3"
BACKUP_FOLDER = "audiobookshelf-2-backup"
DATABASE = Path("config") / "absdatabase.sqlite"
# Logins, which a server drops at startup once they expire.
EXPIRING = {"sessions"}
SPARE_BYTES = 100 * 1024 * 1024
COMMAND_SECONDS = 900
START_ATTEMPTS = 90

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


class MigrationError(Exception):
    """A step that did not do what the next one relies on."""


@dataclass(frozen=True)
class Host:
    """What this machine's deploy says about the service."""

    data_root: Path
    media_root: Path
    user: str
    timezone: str
    compose: tuple[str, ...]

    @property
    def old(self) -> Path:
        return self.data_root / OLD_FOLDER

    @property
    def new(self) -> Path:
        return self.data_root / NEW_FOLDER


def read_host(root: Path, machine_name: str | None) -> Host:
    ids = host_ids()
    selection, fleet = prepare(root, machine_name, ids)
    if "audio" not in selection.active:
        raise MigrationError("this machine does not run the audio stack")
    env = render.machine_env(fleet, resolve_machine(fleet, machine_name), root, ids)
    values = envfile.parse_env((root / ENV_FILE).read_text(encoding="utf-8"))
    return Host(
        data_root=Path(env["DATA_ROOT"]),
        media_root=Path(env["MEDIA_ROOT"]),
        user=f"{env['PUID']}:{env['PGID']}",
        timezone=values.get("TZ") or "Etc/UTC",
        compose=tuple(compose_command(selection.active, [])),
    )


def run_in(root: Path) -> Runner:
    def run(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command,
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=COMMAND_SECONDS,
            check=False,
        )

    return run


def must(done: subprocess.CompletedProcess[str], what: str) -> None:
    if done.returncode != 0:
        raise MigrationError(f"{what} failed: {(done.stderr or done.stdout).strip()[-2000:]}")


def row_counts(database: Path) -> dict[str, int]:
    """Rows in each of the application's tables, from a database that passes its own check."""
    with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as db:
        verdict = db.execute("PRAGMA quick_check").fetchone()[0]
        if verdict != "ok":
            raise MigrationError(f"{database} is damaged: {verdict}")
        tables = [
            name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ]
        return {
            name: db.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]  # noqa: S608 - names from the schema itself
            for name in sorted(tables)
            if not name.startswith("sqlite_")
        }


def lost_rows(before: dict[str, int], after: dict[str, int]) -> list[str]:
    return [
        f"{table} had {rows} rows and has {after.get(table, 0)}"
        for table, rows in before.items()
        if table not in EXPIRING and after.get(table, 0) < rows
    ]


def file_sizes(folder: Path) -> dict[str, int]:
    """Every file but the database, whose copy is compared by its rows."""
    return {
        path.relative_to(folder).as_posix(): path.stat().st_size
        for path in folder.rglob("*")
        if path.is_file() and not path.name.startswith(DATABASE.name)
    }


def copy_state(source: Path, target: Path) -> None:
    """Copy a whole data folder, the database last and whole or not at all.

    The container's guard reads the new database's presence as "carried over", so an
    interrupted copy must not leave one. SQLite's backup, not a file copy, because it
    includes what is still in a journal.
    """
    shutil.copytree(
        source, target, dirs_exist_ok=True, ignore=shutil.ignore_patterns(f"{DATABASE.name}*")
    )
    partial = target / DATABASE.with_name(DATABASE.name + ".partial")
    partial.unlink(missing_ok=True)
    origin = f"{(source / DATABASE).resolve().as_uri()}?mode=ro"
    with (
        closing(sqlite3.connect(origin, uri=True)) as live,
        closing(sqlite3.connect(partial)) as db,
    ):
        live.backup(db)
    copied = file_sizes(target)
    wrong = [name for name, size in file_sizes(source).items() if copied.get(name) != size]
    if wrong:
        raise MigrationError(f"{len(wrong)} files did not copy to {target}, {wrong[0]} first")
    if row_counts(partial) != row_counts(source / DATABASE):
        raise MigrationError(f"the database copied to {target} does not hold the same rows")
    os.replace(partial, target / DATABASE)


def require_space(source: Path, target: Path) -> None:
    """Room for two copies, since the backup and the new folder usually share a disk."""
    size = sum(path.stat().st_size for path in source.rglob("*") if path.is_file())
    needed = 2 * size + SPARE_BYTES
    free = shutil.disk_usage(target).free
    if free < needed:
        raise MigrationError(f"{target} has {free} bytes free and this needs {needed}")


def wait_until_running(
    host: Host, run: Runner, sleep: Callable[[float], None], attempts: int = START_ATTEMPTS
) -> str:
    """The version the started server reports, once it answers and is the new major."""
    ask = [*host.compose, "exec", "-T", SERVICE, "wget", "-qO-", "http://127.0.0.1/status"]
    for _ in range(attempts):
        done = run(ask)
        if done.returncode == 0:
            version = str(json.loads(done.stdout).get("serverVersion"))
            if version.split(".")[0] != str(TARGET_MAJOR):
                raise MigrationError(f"the server that started is {version}")
            return version
        sleep(2)
    raise MigrationError(f"the new version did not answer: {done.stderr.strip()[-2000:]}")


def old_version_command(host: Host) -> list[str]:
    """Version 2 on its own folder, outside Compose, whose file only describes version 3."""
    mounts = {
        host.old / "config": "/config",
        host.old / "metadata": "/metadata",
        host.media_root / "audiobooks": "/audiobooks",
        host.media_root / "podcasts": "/podcasts",
    }
    command = ["docker", "run", "--detach", "--name", OLD_CONTAINER, "--restart", "unless-stopped"]
    command += ["--user", host.user, "--env", f"TZ={host.timezone}", "--publish", "13378:80"]
    for source, target in mounts.items():
        command += ["--volume", f"{source.as_posix()}:{target}"]
    return [*command, OLD_IMAGE]


def put_back(host: Host, run: Runner, stamp: str) -> None:
    """Stop version 3, set its database aside so the guard holds, and start version 2."""
    must(run([*host.compose, "stop", SERVICE]), "stopping the new version")
    if (host.new / DATABASE).exists():
        failed = host.new / DATABASE.with_name(f"failed-{stamp}.sqlite")
        os.replace(host.new / DATABASE, failed)
    must(run(old_version_command(host)), "starting the old version")


def migrate(
    host: Host,
    run: Runner,
    backup_root: Path,
    stamp: str,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, object]:
    """Carry the data over and report what happened; `status` says which way it went."""
    if (host.new / DATABASE).exists():
        return {"status": "already carried over", "data": str(host.new)}
    if not (host.old / DATABASE).exists():
        return {"status": "no version 2 data here", "data": str(host.old)}
    backup = backup_root / stamp
    report: dict[str, object] = {"backup": str(backup), "old": str(host.old), "new": str(host.new)}
    # Left by an earlier run that failed. Absent, both fail, which is as good. Stopped first,
    # since `rm --force` kills it, perhaps in the middle of a write.
    run(["docker", "stop", OLD_CONTAINER])
    run(["docker", "rm", OLD_CONTAINER])
    # Everything that can fail is in here, the checks before the copy too: the rollout has
    # already replaced version 2, so a failure that only stopped would leave no server.
    try:
        must(run([*host.compose, "stop", SERVICE]), "stopping Audiobookshelf")
        backup_root.mkdir(parents=True, exist_ok=True)
        for disk in (backup_root, host.data_root):
            require_space(host.old, disk)
        before = row_counts(host.old / DATABASE)
        report["rows"] = before
        copy_state(host.old, backup)
        copy_state(backup, host.new)
        # `--no-deps`: this machine's other services are not this script's to start.
        must(run([*host.compose, "up", "--detach", "--no-deps", SERVICE]), "starting version 3")
        report["version"] = wait_until_running(host, run, sleep)
        lost = lost_rows(before, row_counts(host.new / DATABASE))
        if lost:
            raise MigrationError("version 3 lost rows: " + "; ".join(lost))
    except (
        MigrationError,
        OSError,
        sqlite3.Error,
        subprocess.SubprocessError,
        ValueError,
    ) as error:
        report |= {"status": "failed", "error": str(error)}
        try:
            put_back(host, run, stamp)
            report["running"] = OLD_IMAGE
        except (MigrationError, OSError, subprocess.SubprocessError) as second:
            report["running"] = f"nothing: {second}"
        return report
    return report | {"status": "carried over"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--machine", help="defaults to this computer's hostname")
    parser.add_argument("--backup-root", type=Path, help=f"defaults to DATA_ROOT/{BACKUP_FOLDER}")
    args = parser.parse_args(argv)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    try:
        host = read_host(REPO, args.machine)
        backup_root = args.backup_root or host.data_root / BACKUP_FOLDER
        report = migrate(host, run_in(REPO), backup_root, stamp)
    except (FleetError, MigrationError, OSError, subprocess.SubprocessError) as error:
        report = {"status": "failed", "error": str(error)}
    ARTIFACT.parent.mkdir(exist_ok=True)
    ARTIFACT.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"audiobookshelf-major: {report['status']}; see {ARTIFACT}")
    return 1 if report["status"] == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
