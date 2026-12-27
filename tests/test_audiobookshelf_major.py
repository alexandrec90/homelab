"""`scripts/audiobookshelf-major.py`: version 2's data carried to 3, or 2 put back.

Docker is replaced by a recorder here; `tests/test_e2e_stacks.py` runs the real images.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import ModuleType

import pytest
import yaml
from support import project

# run-tests: reads stacks/ inventory.toml
REPO = Path(__file__).resolve().parents[1]
STAMP = "20261226-120000"


def load_script() -> ModuleType:
    path = REPO / "scripts" / "audiobookshelf-major.py"
    spec = importlib.util.spec_from_file_location("audiobookshelf_major", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["audiobookshelf_major"] = module  # dataclasses reads annotations here
    spec.loader.exec_module(module)
    return module


am = load_script()


class Docker:
    """Answers as Docker would, failing the named verb; `on_up` is what version 3 does."""

    def __init__(self, fail="", version="3.0.1", on_up=lambda: None):
        self.commands, self.fail, self.version, self.on_up = [], fail, version, on_up

    def __call__(self, command):
        self.commands.append(list(command))
        if self.fail and self.fail in command:
            return subprocess.CompletedProcess(command, 1, "", "refused")
        if "up" in command:
            self.on_up()
        reply = {"serverVersion": self.version} if self.version else {}
        return subprocess.CompletedProcess(command, 0, json.dumps(reply))

    def ran(self, *words):
        return [c for c in self.commands if all(word in c for word in words)]


def write_database(path: Path, books: int, sessions: int = 1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        for table, rows in {"books": books, "sessions": sessions}.items():
            db.execute(f"DROP TABLE IF EXISTS {table}")
            db.execute(f"CREATE TABLE {table} (id INTEGER)")
            db.executemany(f"INSERT INTO {table} VALUES (?)", [(n,) for n in range(rows)])  # noqa: S608 - fixed names
        db.commit()


@pytest.fixture
def host(tmp_path):
    made = am.Host(tmp_path / "data", tmp_path / "media", "1000:1000", "Etc/UTC", ("compose",))
    write_database(made.old / am.DATABASE, books=3)
    cover = made.old / "metadata" / "items" / "cover.jpg"
    cover.parent.mkdir(parents=True)
    cover.write_bytes(b"cover")
    return made


def migrate(host, docker):
    backups = host.data_root / am.BACKUP_FOLDER
    return am.migrate(host, docker, backups, STAMP, sleep=lambda _: None)


def test_migrate_carries_everything_over_and_keeps_the_old_folder(host):
    docker = Docker()
    before = (host.old / am.DATABASE).read_bytes()
    report = migrate(host, docker)
    assert (report["status"], report["version"]) == ("carried over", "3.0.1")
    for folder in (host.new, host.data_root / am.BACKUP_FOLDER / STAMP):
        assert am.row_counts(folder / am.DATABASE) == {"books": 3, "sessions": 1}
        assert (folder / "metadata" / "items" / "cover.jpg").read_bytes() == b"cover"
    assert (host.old / am.DATABASE).read_bytes() == before
    assert not docker.ran("run")


def test_migrate_stops_the_writer_before_it_reads(host):
    report = migrate(host, Docker(fail="compose"))
    assert report["status"] == "failed"
    assert "stopping Audiobookshelf failed" in report["error"]
    assert report["running"].startswith("nothing: ")
    assert not host.new.exists()


@pytest.mark.parametrize("failure", ["no space", "no backup folder"])
def test_a_failure_before_the_copy_starts_the_old_version(host, monkeypatch, failure):
    """Regression guard for a full disk, which left a rolled-out machine with no server.

    The rollout has already replaced version 2's container with one that refuses to start.
    """
    backups = host.data_root / am.BACKUP_FOLDER
    if failure == "no space":
        monkeypatch.setattr(am, "SPARE_BYTES", 10**18)
    else:
        backups.write_text("a file where the folder goes", encoding="utf-8")
    docker = Docker()
    report = am.migrate(host, docker, backups, STAMP, sleep=lambda _: None)
    assert (report["status"], report["running"]) == ("failed", am.OLD_IMAGE)
    assert docker.commands[-1] == am.old_version_command(host)
    assert not host.new.exists()


@pytest.mark.parametrize("failure", ["start", "rows", "version", "no version"])
def test_a_failure_puts_the_old_version_back(host, failure):
    docker = {
        "start": Docker(fail="up"),
        "rows": Docker(on_up=lambda: write_database(host.new / am.DATABASE, books=2)),
        "version": Docker(version="2.39.0"),
        "no version": Docker(version=None),
    }[failure]
    report = migrate(host, docker)
    assert (report["status"], report["running"]) == ("failed", am.OLD_IMAGE)
    # Without this the container's guard would take the failed copy for a finished one.
    assert not (host.new / am.DATABASE).exists()
    assert docker.commands[-1] == am.old_version_command(host)


def test_a_failed_way_back_is_reported(host):
    docker = Docker(version="2.39.0", fail="run")
    assert migrate(host, docker)["running"] == "nothing: starting the old version failed: refused"


def test_put_back_stops_version_3_first(host):
    docker = Docker()
    am.put_back(host, docker, STAMP)
    assert docker.commands == [["compose", "stop", am.SERVICE], am.old_version_command(host)]


def test_migrate_can_run_again_after_a_failure(host):
    migrate(host, Docker(fail="up"))
    backups = host.data_root / am.BACKUP_FOLDER
    assert am.migrate(host, Docker(), backups, "later")["status"] == "carried over"


def test_migrate_leaves_a_finished_or_empty_machine_alone(host, tmp_path):
    migrate(host, Docker())
    docker = Docker()
    assert migrate(host, docker)["status"] == "already carried over"
    empty = am.Host(tmp_path / "none", tmp_path, "1:1", "Etc/UTC", ())
    assert migrate(empty, docker)["status"] == "no version 2 data here"
    assert docker.commands == []
    assert not empty.data_root.exists()


def test_copy_state_leaves_no_database_when_the_copy_is_short(host, monkeypatch):
    monkeypatch.setattr(am, "file_sizes", lambda folder: {} if folder == host.new else {"a": 1})
    with pytest.raises(am.MigrationError, match="did not copy"):
        am.copy_state(host.old, host.new)
    assert not (host.new / am.DATABASE).exists()


def test_file_sizes_leaves_the_database_out(host):
    assert am.file_sizes(host.old) == {"metadata/items/cover.jpg": 5}


def test_row_counts_refuses_a_damaged_database(tmp_path):
    path = tmp_path / "x.sqlite"
    path.write_bytes(b"not a database, and longer than nothing")
    with pytest.raises(sqlite3.DatabaseError):
        am.row_counts(path)


def test_lost_rows_ignores_growth_and_expired_logins():
    before = {"books": 3, "sessions": 2, "users": 1}
    assert am.lost_rows(before, {"books": 4, "sessions": 0, "users": 1}) == []
    assert am.lost_rows(before, {"books": 2}) == [
        "books had 3 rows and has 2",
        "users had 1 rows and has 0",
    ]


def test_require_space_refuses_a_full_disk(host, monkeypatch):
    am.require_space(host.old, host.data_root)
    monkeypatch.setattr(am, "SPARE_BYTES", 1 << 62)
    with pytest.raises(am.MigrationError, match="bytes free"):
        am.require_space(host.old, host.data_root)


def test_wait_until_running_gives_up(host):
    waits = []
    with pytest.raises(am.MigrationError, match="did not answer: refused"):
        am.wait_until_running(host, Docker(fail="exec"), waits.append, attempts=2)
    assert len(waits) == 2


def test_must_carries_the_error_text():
    am.must(subprocess.CompletedProcess([], 0, "", ""), "it")
    with pytest.raises(am.MigrationError, match="it failed: why"):
        am.must(subprocess.CompletedProcess([], 1, "", "why"), "it")


def test_old_version_command_mounts_version_2s_own_folder(host):
    command = am.old_version_command(host)
    assert f"{(host.old / 'config').as_posix()}:/config" in command
    assert am.NEW_FOLDER not in " ".join(command)


def test_run_in_captures_output(tmp_path):
    done = am.run_in(tmp_path)([sys.executable, "-c", "print('out'); raise SystemExit(3)"])
    assert (done.returncode, done.stdout.strip()) == (3, "out")


def test_read_host_takes_its_folders_from_the_inventory(tmp_path):
    root = project(tmp_path, stacks='["audio"]', env="TZ=Europe/Paris\n")
    (root / "stacks" / "web").rename(root / "stacks" / "audio")
    (root / "stacks" / "audio" / "compose.yaml").write_text("services: {audiobookshelf: {}}\n")
    host = am.read_host(root, "box")
    assert host.old == (root / "data" / "audiobookshelf").resolve()
    assert host.timezone == "Europe/Paris"
    assert "stacks/audio/compose.yaml" in host.compose


def test_read_host_refuses_a_machine_without_the_stack(tmp_path):
    with pytest.raises(am.MigrationError, match="audio stack"):
        am.read_host(project(tmp_path), "box")


def test_main_writes_what_happened(host, monkeypatch, tmp_path):
    artifact = tmp_path / "logs" / "report.json"
    monkeypatch.setattr(am, "ARTIFACT", artifact)
    monkeypatch.setattr(am, "read_host", lambda *_: host)
    monkeypatch.setattr(am, "run_in", lambda _: Docker())
    assert am.main([]) == 0
    assert json.loads(artifact.read_text(encoding="utf-8"))["status"] == "carried over"


def test_main_fails_on_a_machine_the_inventory_does_not_name(monkeypatch, tmp_path):
    monkeypatch.setattr(am, "ARTIFACT", tmp_path / "logs" / "report.json")
    assert am.main(["--machine", "nowhere"]) == 1


def test_the_stack_and_the_script_agree_on_the_folders():
    text = (REPO / "stacks" / "audio" / "compose.yaml").read_text(encoding="utf-8")
    service = yaml.safe_load(text)["services"][am.SERVICE]
    assert f"${{DATA_ROOT}}/{am.OLD_FOLDER}:/v2:ro" in service["volumes"]
    assert f"${{DATA_ROOT}}/{am.NEW_FOLDER}/config:/config" in service["volumes"]
    assert f"/v2/{am.DATABASE.as_posix()}" in service["command"][-1]
    assert f":{am.TARGET_MAJOR}." in service["image"]
