"""Carry Nextcloud's database over from MariaDB 11 to 12, with a way back.

MariaDB 12 keeps its files in a folder of its own, `nextcloud/db-12` under `DATA_ROOT`, and
its container refuses to start while MariaDB 11's folder holds a database that has not been
carried over (`stacks/cloud/compose.yaml`). This is what carries it, on the machine that
runs the `cloud` stack, before the rollout or after it:

    python3 scripts/nextcloud-db-major.py

1. stops Nextcloud and its database, and nothing else;
2. starts MariaDB 11 alone, records every table's rows and checksum, and dumps every
   database and login to `nextcloud/db-11-backup`;
3. restores that dump into a new MariaDB 12, so what Nextcloud opens is a tested restore;
4. compares every table with what was recorded, then starts Nextcloud on version 12 and
   has it write a setting and read it back;
5. if any of that fails, sets the new folder aside and starts Nextcloud on MariaDB 11 again.

A machine with no MariaDB 11 data, or one already carried over, is left as it is. The old
folder and the backup are never deleted. Every run writes `logs/nextcloud-db-major.json`.
Standard library only: a host has no virtualenv.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from homelab import render  # noqa: E402 - the checkout is put on the path above
from homelab.deploy import (  # noqa: E402 - as above
    compose_command,
    host_ids,
    prepare,
    resolve_machine,
)
from homelab.fleet import FleetError  # noqa: E402 - as above

ARTIFACT = REPO / "logs" / "nextcloud-db-major.json"
DATABASE = "nextcloud-db"
APP = "nextcloud"
# Everything that talks to the database. Redis does not, and stays up.
CLIENTS = (APP, "nextcloud-cron", "nextcloud-db-dump")
OLD_SERIES = "11.8"
OLD_IMAGE = "mariadb:11.8.10"
OLD_FOLDER = "db"
NEW_FOLDER = "db-12"
BACKUP_FOLDER = "db-11-backup"
MARKER = "carried-over-from-11"
SYSTEM_SCHEMAS = "'information_schema', 'performance_schema', 'mysql', 'sys'"
# Made by the image itself, each with a password that belongs to one data folder.
IMAGE_USERS = "'root', 'mariadb.sys', 'healthcheck', 'PUBLIC', ''"
SPARE_BYTES = 500 * 1024 * 1024
COMMAND_SECONDS = 3600
WAIT_SECONDS = 600

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


class MigrationError(Exception):
    """A step that did not do what the next one relies on."""


@dataclass(frozen=True)
class Host:
    """What this machine's deploy says about the service."""

    data: Path
    generated: Path
    compose: tuple[str, ...]

    @property
    def old(self) -> Path:
        return self.data / OLD_FOLDER

    @property
    def new(self) -> Path:
        return self.data / NEW_FOLDER

    def with_database(self, name: str, spec: dict[str, object], dump: str = "") -> list[str]:
        """The compose command, with the database service changed as `spec` says.

        Its guard is taken out, since both uses of this are the script's own.
        """
        services: dict[str, object] = {
            DATABASE: {"entrypoint": ["docker-entrypoint.sh"], **spec},
        }
        if dump:
            services["nextcloud-db-dump"] = {"image": dump}
        path = self.generated / f"nextcloud-{name}.json"
        path.write_text(json.dumps({"services": services}, indent=2) + "\n", encoding="utf-8")
        return [*self.compose, "--file", str(path)]


@dataclass(frozen=True)
class Found:
    """What the two data folders hold, read through a container: a host user may not."""

    old_version: str
    old_bytes: int
    carried_over: bool
    new_started: bool

    @property
    def old_image(self) -> str:
        """The server to read the old folder with: never one that would convert it."""
        if not self.old_version or self.old_version.startswith(f"{OLD_SERIES}."):
            return OLD_IMAGE
        return f"mariadb:{self.old_version}"


def read_host(root: Path, machine_name: str | None) -> Host:
    ids = host_ids()
    selection, fleet = prepare(root, machine_name, ids)
    if "cloud" not in selection.active:
        raise MigrationError("this machine does not run the cloud stack")
    env = render.machine_env(fleet, resolve_machine(fleet, machine_name), root, ids)
    return Host(
        data=Path(env["DATA_ROOT"]) / "nextcloud",
        generated=root / render.GENERATED_DIR,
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


def must(done: subprocess.CompletedProcess[str], what: str) -> str:
    if done.returncode != 0:
        raise MigrationError(f"{what} failed: {(done.stderr or done.stdout).strip()[-2000:]}")
    return done.stdout


PROBE = f"""
if [ -d /data/{OLD_FOLDER}/mysql ]; then
  echo "bytes=$(du -sk /data/{OLD_FOLDER} | cut -f1)"
  echo "version=$(cat /data/{OLD_FOLDER}/mariadb_upgrade_info 2>/dev/null)"
fi
[ ! -f /data/{NEW_FOLDER}/{MARKER} ] || echo carried=yes
[ -z "$(ls -A /data/{NEW_FOLDER} 2>/dev/null)" ] || echo started=yes
"""


def look(host: Host, run: Runner) -> Found | None:
    """What is on this machine, or None when MariaDB 11 left nothing here."""
    command = ["docker", "run", "--rm", "--volume", f"{host.data.as_posix()}:/data:ro"]
    command += ["--entrypoint", "sh", OLD_IMAGE, "-c", PROBE]
    said = dict(re.findall(r"^(\w+)=(.*)$", must(run(command), "reading the data"), re.MULTILINE))
    if "bytes" not in said:
        return None
    version = re.match(r"\d+(?:\.\d+)+", said.get("version", ""))
    return Found(
        old_version=version[0] if version else "",
        old_bytes=int(said["bytes"]) * 1024,
        carried_over="carried" in said,
        new_started="started" in said,
    )


class Server:
    """One MariaDB, asked from inside its own container, where its root password is."""

    def __init__(self, compose: Sequence[str], run: Runner) -> None:
        self.compose, self.run = compose, run

    def start(self) -> None:
        up = ["up", "--detach", "--no-deps", "--wait", "--wait-timeout", str(WAIT_SECONDS)]
        must(self.run([*self.compose, *up, DATABASE]), "starting the database")

    def shell(self, what: str, script: str, *args: str) -> str:
        script = 'export MYSQL_PWD="$MARIADB_ROOT_PASSWORD"; ' + script
        inside = ["exec", "-T", DATABASE, "sh", "-c", script, "sh", *args]
        return must(self.run([*self.compose, *inside]), what)

    def query(self, sql: str) -> list[list[str]]:
        client = 'mariadb --user=root --batch --raw --skip-column-names --execute="$1"'
        return [line.split("\t") for line in self.shell("a query", client, sql).splitlines()]

    def databases(self) -> list[str]:
        found = self.query(
            "SELECT schema_name FROM information_schema.schemata "  # noqa: S608 - a constant list
            f"WHERE schema_name NOT IN ({SYSTEM_SCHEMAS}) ORDER BY 1"
        )
        return [name for (name,) in found]

    def tables(self) -> dict[str, list[int]]:
        """Each table's rows and the checksum of what is in them."""
        names = self.query(
            "SELECT table_schema, table_name FROM information_schema.tables "  # noqa: S608 - a constant list
            f"WHERE table_type = 'BASE TABLE' AND table_schema NOT IN ({SYSTEM_SCHEMAS})"
        )
        if not names:
            return {}
        quoted = {f"{schema}.{table}": f"`{schema}`.`{table}`" for schema, table in names}
        counts = " UNION ALL ".join(
            f"SELECT '{name}', count(*) FROM {table}"  # noqa: S608 - names from the schema itself
            for name, table in quoted.items()
        )
        rows = dict(self.query(counts))
        sums = dict(self.query(f"CHECKSUM TABLE {', '.join(quoted.values())} EXTENDED"))
        return {name: [int(rows[name]), int(sums[name])] for name in sorted(quoted)}

    def logins(self) -> str:
        """The statements that make each login again, with its password and its grants."""
        users = self.query(
            "SELECT CONCAT(QUOTE(user), '@', QUOTE(host)) FROM mysql.user "  # noqa: S608 - a constant list
            f"WHERE user NOT IN ({IMAGE_USERS})"
        )
        lines: list[str] = []
        for (user,) in users:
            for (made,) in self.query(f"SHOW CREATE USER {user}"):
                lines.append(made.replace("CREATE USER", "CREATE OR REPLACE USER", 1))
            lines += [grant for (grant,) in self.query(f"SHOW GRANTS FOR {user}")]
        return "".join(f"{line};\n" for line in lines)


def differences(before: dict[str, list[int]], after: dict[str, list[int]]) -> list[str]:
    return [
        f"{name} had {before.get(name)} and has {after.get(name)} (rows, checksum)"
        for name in sorted(before.keys() | after.keys())
        if before.get(name) != after.get(name)
    ]


def require_space(folder: Path, size: int) -> None:
    """Room for the dump and the new folder, which share a disk with the old one."""
    needed = 2 * size + SPARE_BYTES
    free = shutil.disk_usage(folder).free
    if free < needed:
        raise MigrationError(f"{folder} has {free} bytes free and this needs {needed}")


def set_aside(host: Host, stamp: str) -> None:
    """Move an unfinished new folder out of the way: it is evidence, and never served."""
    if host.new.exists():
        os.replace(host.new, host.new.with_name(f"{NEW_FOLDER}-unfinished-{stamp}"))
    host.new.mkdir()


def back_up(server: Server, folder: Path) -> None:
    dump = (
        'mariadb-dump --user=root --single-transaction --routines --events --databases "$@" '
        "> /backup/databases.sql.partial && mv /backup/databases.sql.partial /backup/databases.sql"
    )
    (folder / "logins.sql").write_text(server.logins(), encoding="utf-8")
    server.shell("the backup", dump, *server.databases())


def restore(server: Server) -> None:
    client = "mariadb --user=root"
    server.shell("the restore", f"{client} < /backup/databases.sql")
    server.shell("restoring the logins", f"{client} < /backup/logins.sql")


def start_nextcloud(compose: Sequence[str], run: Runner) -> None:
    up = ["up", "--detach", "--wait", "--wait-timeout", str(WAIT_SECONDS), *CLIENTS]
    must(run([*compose, *up]), "starting Nextcloud")


def check_nextcloud(host: Host, run: Runner, stamp: str) -> str:
    """Nextcloud's own version, once it has written to the database and read it back."""

    def occ(*args: str) -> str:
        inside = ["exec", "-T", "--user", "www-data", APP, "php", "occ", *args]
        return must(run([*host.compose, *inside]), f"occ {args[0]}")

    status = json.loads(occ("status", "--output=json"))
    if not status.get("installed") or status.get("needsDbUpgrade"):
        raise MigrationError(f"Nextcloud is not ready: {status}")
    setting = ("homelab", "database-carried-over")
    occ("config:app:set", *setting, f"--value={stamp}")
    read = occ("config:app:get", *setting).strip()
    if read != stamp:
        raise MigrationError(f"Nextcloud wrote {stamp} and read back {read}")
    occ("config:app:delete", *setting)
    return str(status.get("versionstring"))


def stop(host: Host, run: Runner) -> None:
    must(run([*host.compose, "stop", *CLIENTS, DATABASE]), "stopping Nextcloud")


def old_spec(host: Host, image: str) -> dict[str, object]:
    return {"image": image, "volumes": [f"{host.old.as_posix()}:/var/lib/mysql"]}


def put_back(host: Host, run: Runner, image: str, stamp: str) -> None:
    """Stop MariaDB 12, set its folder aside so the guard holds, and start on 11 again."""
    stop(host, run)
    set_aside(host, stamp)
    start_nextcloud(host.with_database("db-11", old_spec(host, image), dump=image), run)


def carry_over(
    host: Host, run: Runner, found: Found, stamp: str, report: dict[str, object]
) -> None:
    """Every step that can fail; the caller undoes them."""
    stop(host, run)
    require_space(host.data, found.old_bytes)
    if found.new_started:
        set_aside(host, f"before-{stamp}")
    backup = host.data / BACKUP_FOLDER / stamp
    backup.mkdir(parents=True)
    report["backup"] = str(backup)
    mount = f"{backup.as_posix()}:/backup"

    spec = old_spec(host, found.old_image)
    spec["volumes"] = [f"{host.old.as_posix()}:/var/lib/mysql", mount]
    old = Server(host.with_database("db-11-read", spec), run)
    old.start()
    before = old.tables()
    if not before:
        raise MigrationError("MariaDB 11 answers and holds no tables")
    report["tables"] = {name: rows for name, (rows, _) in before.items()}
    back_up(old, backup)
    stop(host, run)

    new = Server(host.with_database("db-12-write", {"volumes": [mount]}), run)
    new.start()
    restore(new)
    wrong = differences(before, new.tables())
    if wrong:
        raise MigrationError(f"{len(wrong)} tables differ: " + "; ".join(wrong[:10]))
    report["database"] = new.query("SELECT VERSION()")[0][0]
    # Last: the container's guard takes this file as proof that the folder is complete.
    new.shell("marking the folder complete", f"touch /var/lib/mysql/{MARKER}")
    stop(host, run)

    start_nextcloud(host.compose, run)
    report["nextcloud"] = check_nextcloud(host, run, stamp)


def migrate(host: Host, run: Runner, stamp: str) -> dict[str, object]:
    """Carry the data over and report what happened; `status` says which way it went."""
    found = look(host, run)
    if found is None:
        return {"status": "no version 11 data here", "data": str(host.old)}
    if found.carried_over:
        return {"status": "already carried over", "data": str(host.new)}
    report: dict[str, object] = {"old": str(host.old), "new": str(host.new)}
    try:
        carry_over(host, run, found, stamp, report)
    except (
        MigrationError,
        OSError,
        subprocess.SubprocessError,
        LookupError,
        ValueError,
    ) as error:
        report |= {"status": "failed", "error": str(error)}
        try:
            put_back(host, run, found.old_image, stamp)
            report["running"] = found.old_image
        except (MigrationError, OSError, subprocess.SubprocessError) as second:
            report["running"] = f"nothing: {second}"
        return report
    return report | {"status": "carried over"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--machine", help="defaults to this computer's hostname")
    args = parser.parse_args(argv)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    try:
        report = migrate(read_host(REPO, args.machine), run_in(REPO), stamp)
    except (FleetError, MigrationError, OSError, subprocess.SubprocessError) as error:
        report = {"status": "failed", "error": str(error)}
    ARTIFACT.parent.mkdir(exist_ok=True)
    ARTIFACT.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"nextcloud-db-major: {report['status']}; see {ARTIFACT}")
    return 1 if report["status"] == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
