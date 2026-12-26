"""`checks/version_2_comes_back.py`: what the acceptance check measures, with Docker replaced."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "version_2_comes_back", REPO / "checks" / "version_2_comes_back.py"
)
assert SPEC is not None
assert SPEC.loader is not None
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)


class Docker:
    """One container, up from `docker run` until `docker rm`."""

    def __init__(self, answers=True):
        self.commands, self.up, self.answers = [], False, answers

    def __call__(self, command):
        self.commands.append(list(command))
        verb = command[1]
        if verb == "run":
            self.up = True
        if verb == "rm":
            self.up = False
        if verb == "exec" and not (self.up and self.answers):
            why = "starting" if self.up else "Error: No such container: it"
            return subprocess.CompletedProcess(command, 1, "", why)
        return subprocess.CompletedProcess(command, 0, json.dumps({"serverVersion": "2.39.0"}), "")


@pytest.fixture
def major():
    return check.load_script(REPO / "scripts" / "audiobookshelf-major.py")


@pytest.fixture
def host(major, tmp_path):
    made = check.make_host(major, tmp_path)
    (made.old / major.DATABASE).write_bytes(b"")
    return made


def test_load_script_uses_names_no_real_server_has(major):
    assert (major.OLD_CONTAINER, major.SPARE_BYTES) == (check.CONTAINER, check.NO_DISK_HAS)


def test_unpublished_drops_every_port_and_nothing_else():
    command = ["docker", "run", "--publish", "1:1", "--name", "x", "--publish", "2:2", "image"]
    assert check.unpublished(command) == ["docker", "run", "--name", "x", "image"]
    assert check.unpublished(["docker", "ps"]) == ["docker", "ps"]


def test_make_host_has_a_project_and_folders_of_its_own(host, tmp_path):
    assert host.old.is_relative_to(tmp_path.resolve())
    assert (host.old / "config").is_dir()
    assert host.compose[host.compose.index("--project-name") + 1] == check.PROJECT


def test_measure_sees_version_2_come_back(major, host):
    docker = Docker()
    assert check.measure(major, host, docker, sleep=lambda _: None) == {
        "out_of_space": 1,
        "version_2_answers": 1,
    }
    assert docker.up


def test_measure_sees_version_2_stay_down(major, host, monkeypatch):
    def left_down(*_):
        raise major.MigrationError("1 bytes free and this needs 2")

    monkeypatch.setattr(major, "migrate", left_down)
    measured = check.measure(major, host, Docker(), sleep=lambda _: None)
    assert measured == {"out_of_space": 1, "version_2_answers": 0}


def test_measure_refuses_to_judge_without_a_version_2(major, host):
    with pytest.raises(major.MigrationError, match="nothing was measured"):
        check.measure(major, host, Docker(answers=False), sleep=lambda _: None)


def test_version_answering_gives_up():
    docker = Docker(answers=False)
    docker.up = True
    assert check.version_answering(docker, lambda _: None, attempts=3) == ""
    assert len(docker.commands) == 3


def test_main_cleans_up_after_itself(monkeypatch, tmp_path, capsys):
    docker = Docker()
    real_load = check.load_script

    def load(path):
        module = real_load(path)
        module.run_in = lambda _: docker
        return module

    monkeypatch.setattr(check, "load_script", load)
    monkeypatch.setattr(check, "measure", lambda *_: {"version_2_answers": 1})
    assert check.main(["--work", str(tmp_path / "work")]) == 0
    assert "version_2_answers = 1" in capsys.readouterr().out
    assert docker.commands[-1] == ["docker", "rm", "--force", check.CONTAINER]
