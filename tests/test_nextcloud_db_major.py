"""`scripts/nextcloud-db-major.py`: MariaDB 11's data carried to 12, or 11 put back.

Docker is replaced by a recorder here; `tests/test_e2e_stacks.py` runs the real images.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml
from support import project

from homelab.fleet import load_stacks

# run-tests: reads stacks/cloud/ stacks/backup/ .github/dependabot.yml
REPO = Path(__file__).resolve().parents[1]
STAMP = "20261226-120000"


def load_script() -> ModuleType:
    path = REPO / "scripts" / "nextcloud-db-major.py"
    spec = importlib.util.spec_from_file_location("nextcloud_db_major", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["nextcloud_db_major"] = module  # dataclasses reads annotations here
    spec.loader.exec_module(module)
    return module


ndm = load_script()

ROWS = {"nextcloud.oc_users": [2, 111], "nextcloud.oc_filecache": [9, 222]}


class Docker:
    """Two servers and a Nextcloud, failing any command that holds the text `fail`."""

    def __init__(self, found="bytes=1\nversion=11.8.10-MariaDB\n", fail="", restored=None):
        self.commands, self.found, self.fail = [], found, fail
        self.restored = ROWS if restored is None else restored
        self.setting = ""

    def __call__(self, command):
        self.commands.append(list(command))
        text = " ".join(command)
        if self.fail and self.fail in text:
            return subprocess.CompletedProcess(command, 1, "", "refused")
        return subprocess.CompletedProcess(command, 0, self.answer(text, command))

    def answer(self, text, command):
        if "--entrypoint" in command:
            return self.found
        if "occ" in command:
            return self.occ(command)
        tables = self.restored if "db-12-write" in text else ROWS
        replies = {
            "SELECT schema_name": "nextcloud\n",
            "SELECT table_schema": "".join(t.replace(".", "\t") + "\n" for t in tables),
            "count(*)": "".join(f"{t}\t{rows}\n" for t, (rows, _) in tables.items()),
            "CHECKSUM TABLE": "".join(f"{t}\t{summed}\n" for t, (_, summed) in tables.items()),
            "SELECT VERSION()": "12.3.4-MariaDB\n",
            "FROM mysql.user": "'nextcloud'@'%'\n",
            "SHOW CREATE USER": "CREATE USER `nextcloud`@`%` IDENTIFIED BY PASSWORD '*1'\n",
            "SHOW GRANTS": "GRANT USAGE ON *.* TO x\nGRANT ALL PRIVILEGES ON `nextcloud`.* TO x\n",
        }
        return next((reply for sql, reply in replies.items() if sql in text), "")

    def occ(self, command):
        if "status" in command:
            status = {"installed": True, "needsDbUpgrade": False, "versionstring": "35.0.4"}
            return json.dumps(status)
        if "config:app:set" in command:
            self.setting = command[-1].partition("=")[2]
        return self.setting + "\n"

    def text(self):
        return [" ".join(command) for command in self.commands]


@pytest.fixture
def host(tmp_path):
    made = ndm.Host(tmp_path / "nextcloud", tmp_path / "generated", ("compose",))
    for folder in (made.old, made.new, made.generated):
        folder.mkdir(parents=True)
    return made


def test_migrate_restores_the_dump_into_12_and_starts_nextcloud_on_it(host):
    docker = Docker()
    report = ndm.migrate(host, docker, STAMP)
    assert report["status"] == "carried over"
    assert (report["database"], report["nextcloud"]) == ("12.3.4-MariaDB", "35.0.4")
    assert report["tables"] == {"nextcloud.oc_filecache": 9, "nextcloud.oc_users": 2}
    ran = docker.text()
    order = ["stop nextcloud", "mariadb-dump", "/backup/databases.sql", ndm.MARKER, "up --detach"]
    places = [max(i for i, line in enumerate(ran) if word in line) for word in order[1:]]
    assert places == sorted(places)
    assert ran[1] == "compose stop nextcloud nextcloud-cron nextcloud-db-dump nextcloud-db"
    # The last start is the stack as written, with its guard.
    started = [line for line in ran if " up " in line][-1]
    assert started.startswith("compose up --detach --wait ")


def test_the_two_servers_get_their_own_folder_and_no_guard(host):
    ndm.migrate(host, Docker(), STAMP)
    backup = f"{(host.data / ndm.BACKUP_FOLDER / STAMP).as_posix()}:/backup"
    read, write = (
        json.loads((host.generated / f"nextcloud-{name}.json").read_text(encoding="utf-8"))
        for name in ("db-11-read", "db-12-write")
    )
    assert read["services"][ndm.DATABASE] == {
        "entrypoint": ["docker-entrypoint.sh"],
        "image": ndm.OLD_IMAGE,
        "volumes": [f"{host.old.as_posix()}:/var/lib/mysql", backup],
    }
    # Compose adds these to the stack's own mounts, which name the new folder.
    assert write["services"][ndm.DATABASE]["volumes"] == [backup]
    assert "image" not in write["services"][ndm.DATABASE]


@pytest.mark.parametrize(
    "docker",
    [
        Docker(fail="db-11-read.json up"),
        Docker(fail="mariadb-dump"),
        Docker(fail="db-12-write.json up"),
        Docker(fail="< /backup/databases.sql"),
        Docker(fail=f"touch /var/lib/mysql/{ndm.MARKER}"),
        Docker(fail="compose up"),
        Docker(fail="config:app:set"),
        Docker(restored={"nextcloud.oc_users": [2, 111]}),
        Docker(restored={**ROWS, "nextcloud.oc_users": [2, 999]}),
    ],
    ids=["old", "dump", "new", "restore", "marker", "start", "write", "lost table", "changed"],
)
def test_a_failure_puts_version_11_back(host, docker):
    (host.new / "half-written").write_text("x", encoding="utf-8")
    report = ndm.migrate(host, docker, STAMP)
    assert (report["status"], report["running"]) == ("failed", ndm.OLD_IMAGE)
    # Without this the container's guard could take the failed folder for a finished one.
    assert list(host.new.iterdir()) == []
    assert (host.data / f"db-12-unfinished-{STAMP}" / "half-written").exists()
    assert "db-11.json up --detach --wait" in docker.text()[-1]
    override = json.loads((host.generated / "nextcloud-db-11.json").read_text(encoding="utf-8"))
    assert {s["image"] for s in override["services"].values()} == {ndm.OLD_IMAGE}


def test_too_little_space_puts_version_11_back(host, monkeypatch):
    monkeypatch.setattr(ndm, "SPARE_BYTES", 1 << 62)
    docker = Docker()
    report = ndm.migrate(host, docker, STAMP)
    assert "bytes free" in report["error"]
    assert report["running"] == ndm.OLD_IMAGE
    assert not any("mariadb-dump" in line for line in docker.text())


def test_an_empty_version_11_is_a_failure_not_a_success(host, monkeypatch):
    monkeypatch.setattr(ndm.Server, "tables", lambda self: {})
    assert "holds no tables" in ndm.migrate(host, Docker(), STAMP)["error"]


def test_a_failed_way_back_is_reported(host):
    report = ndm.migrate(host, Docker(fail="compose stop"), STAMP)
    assert report["running"] == "nothing: stopping Nextcloud failed: refused"


def test_what_an_interrupted_run_left_is_set_aside(host):
    (host.new / "partial").write_text("x", encoding="utf-8")
    docker = Docker(found="bytes=1\nversion=11.8.10-MariaDB\nstarted=yes\n")
    assert ndm.migrate(host, docker, STAMP)["status"] == "carried over"
    assert (host.data / f"db-12-unfinished-before-{STAMP}" / "partial").exists()


@pytest.mark.parametrize(
    ("found", "status"),
    [("", "no version 11 data here"), ("bytes=1\ncarried=yes\n", "already carried over")],
)
def test_migrate_leaves_a_finished_or_empty_machine_alone(host, found, status):
    docker = Docker(found=found)
    assert ndm.migrate(host, docker, STAMP)["status"] == status
    assert len(docker.commands) == 1


@pytest.mark.parametrize(
    ("version", "image"),
    [
        ("11.8.10-MariaDB", ndm.OLD_IMAGE),
        ("11.8.2-MariaDB", ndm.OLD_IMAGE),
        ("", ndm.OLD_IMAGE),
        ("11.4.13-MariaDB", "mariadb:11.4.13"),
    ],
)
def test_look_reads_older_data_with_the_server_that_wrote_it(host, version, image):
    """A newer server would convert the old folder, which is the way back."""
    found = ndm.look(host, Docker(found=f"bytes=3\nversion={version}\n"))
    assert (found.old_image, found.old_bytes) == (image, 3072)


def test_found_with_no_version_uses_the_last_pin():
    assert ndm.Found("", 1, carried_over=False, new_started=False).old_image == ndm.OLD_IMAGE


def test_carry_over_stops_the_writers_first_and_starts_nothing_if_it_cannot(host):
    docker, report = Docker(fail="compose stop"), {}
    found = ndm.Found("11.8.10", 1, carried_over=False, new_started=False)
    with pytest.raises(ndm.MigrationError, match="stopping Nextcloud failed: refused"):
        ndm.carry_over(host, docker, found, STAMP, report)
    assert len(docker.commands) == 1
    assert report == {}


def test_back_up_and_restore_name_the_same_files(host):
    docker = Docker()
    server = ndm.Server(["compose"], docker)
    ndm.back_up(server, host.data)
    assert (host.data / "logins.sql").read_text(encoding="utf-8") == server.logins()
    dump = docker.commands[-4]
    assert "mv /backup/databases.sql.partial /backup/databases.sql" in dump[-3]
    assert dump[-1] == "nextcloud"
    ndm.restore(server)
    assert ["databases.sql" in line for line in docker.text()[-2:]] == [True, False]
    assert "/backup/logins.sql" in docker.text()[-1]


def test_put_back_stops_version_12_before_it_starts_11(host):
    docker = Docker()
    ndm.put_back(host, docker, ndm.OLD_IMAGE, STAMP)
    ran = docker.text()
    assert len(ran) == 2
    assert ran[0].startswith("compose stop ")
    assert "nextcloud-db-11.json up" in ran[1]


def test_set_aside_keeps_what_was_there(host):
    (host.new / "ibdata1").write_text("x", encoding="utf-8")
    ndm.set_aside(host, STAMP)
    assert list(host.new.iterdir()) == []
    assert (host.data / f"db-12-unfinished-{STAMP}" / "ibdata1").read_text("utf-8") == "x"


def test_stop_and_start_nextcloud_leave_redis_alone(host):
    docker = Docker()
    ndm.stop(host, docker)
    ndm.start_nextcloud(host.compose, docker)
    assert not any("redis" in line for line in docker.text())


def test_old_spec_mounts_the_old_folder(host):
    assert ndm.old_spec(host, "mariadb:11.4.13") == {
        "image": "mariadb:11.4.13",
        "volumes": [f"{host.old.as_posix()}:/var/lib/mysql"],
    }


def test_must_says_what_failed():
    assert ndm.must(subprocess.CompletedProcess([], 0, "fine"), "it") == "fine"
    with pytest.raises(ndm.MigrationError, match="it failed: no"):
        ndm.must(subprocess.CompletedProcess([], 1, "no", ""), "it")


def test_require_space_wants_room_for_two_copies(host, monkeypatch):
    monkeypatch.setattr(ndm, "SPARE_BYTES", 0)
    ndm.require_space(host.data, 1)
    with pytest.raises(ndm.MigrationError, match="bytes free"):
        ndm.require_space(host.data, 1 << 61)


def test_logins_replace_what_the_image_made(host):
    assert ndm.Server(["compose"], Docker()).logins() == (
        "CREATE OR REPLACE USER `nextcloud`@`%` IDENTIFIED BY PASSWORD '*1';\n"
        "GRANT USAGE ON *.* TO x;\n"
        "GRANT ALL PRIVILEGES ON `nextcloud`.* TO x;\n"
    )


def test_differences_names_lost_changed_and_extra_tables():
    before = {"a": [1, 5], "b": [2, 6], "c": [3, 7]}
    assert ndm.differences(before, dict(before)) == []
    found = ndm.differences(before, {"a": [1, 5], "b": [2, 9], "d": [0, 0]})
    assert [line.split()[0] for line in found] == ["b", "c", "d"]


def test_check_nextcloud_refuses_one_that_is_not_ready(host):
    docker = Docker()
    docker.occ = lambda command: '{"installed": true, "needsDbUpgrade": true}'
    with pytest.raises(ndm.MigrationError, match="not ready"):
        ndm.check_nextcloud(host, docker, STAMP)


def test_check_nextcloud_refuses_a_write_that_did_not_last(host):
    docker = Docker()
    plain = docker.occ
    docker.occ = lambda command: "old\n" if "config:app:get" in command else plain(command)
    with pytest.raises(ndm.MigrationError, match="read back old"):
        ndm.check_nextcloud(host, docker, STAMP)


def test_read_host_refuses_a_machine_without_the_stack(tmp_path):
    with pytest.raises(ndm.MigrationError, match="does not run the cloud stack"):
        ndm.read_host(project(tmp_path, stacks='["web", "proxy"]'), "box")


def test_run_in_reports_what_a_command_said(tmp_path):
    done = ndm.run_in(tmp_path)([sys.executable, "-c", "print('hi')"])
    assert (done.returncode, done.stdout.strip()) == (0, "hi")


@pytest.mark.parametrize(("status", "code"), [("carried over", 0), ("failed", 1)])
def test_main_writes_the_report(tmp_path, monkeypatch, status, code):
    artifact = tmp_path / "logs" / "report.json"
    monkeypatch.setattr(ndm, "ARTIFACT", artifact)
    monkeypatch.setattr(ndm, "read_host", lambda root, machine: None)
    monkeypatch.setattr(ndm, "migrate", lambda *args: {"status": status})
    assert ndm.main([]) == code
    assert json.loads(artifact.read_text(encoding="utf-8")) == {"status": status}


def cloud_database():
    cloud = yaml.safe_load(load_stacks(REPO)["cloud"].compose_text)
    return cloud["services"][ndm.DATABASE]


def test_the_stack_and_the_script_agree():
    """The guard, the folders and the marker are spelled in both files."""
    database = cloud_database()
    assert database["volumes"] == [
        f"${{DATA_ROOT}}/nextcloud/{ndm.OLD_FOLDER}:/v11:ro",
        f"${{DATA_ROOT}}/nextcloud/{ndm.NEW_FOLDER}:/var/lib/mysql",
    ]
    guard = " ".join(database["entrypoint"])
    assert f"/var/lib/mysql/{ndm.MARKER} ]" in guard
    assert "scripts/nextcloud-db-major.py" in guard
    assert not database["image"].startswith("mariadb:11.")


def test_the_backup_skips_every_live_database_folder():
    """A copy of a running database is not consistent; the dumps are what is kept."""
    backup = yaml.safe_load(load_stacks(REPO)["backup"].compose_text)
    excluded = re.findall(
        r"--exclude (\S+)", backup["services"]["backup"]["environment"]["RESTIC_BACKUP_ARGS"]
    )
    assert f"/source/nextcloud/{ndm.OLD_FOLDER}" in excluded
    assert f"/source/nextcloud/{ndm.NEW_FOLDER}*" in excluded


def test_dependabot_leaves_the_next_major_of_the_database_alone():
    config = yaml.safe_load((REPO / ".github/dependabot.yml").read_text(encoding="utf-8"))
    entry = next(u for u in config["updates"] if u["package-ecosystem"] == "docker-compose")
    rules = [i for i in entry["ignore"] if i["dependency-name"] == "mariadb"]
    # Majors alone: a bare name would stop security patches too.
    assert [rule.get("update-types") for rule in rules] in (
        [],
        [["version-update:semver-major"]],
    )
