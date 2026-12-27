"""`checks/version_2_comes_back.py`: what the acceptance check measures, with Docker replaced."""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tomllib
from contextlib import closing
from pathlib import Path

import pytest

# run-tests: reads checks/ stacks/audio/compose.yaml
REPO = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "version_2_comes_back", REPO / "checks" / "version_2_comes_back.py"
)
assert SPEC is not None
assert SPEC.loader is not None
check = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = check  # dataclasses reads its module's annotations here
SPEC.loader.exec_module(check)


class Machine:
    """Docker with version 2 and the Compose service, and the port whichever is up serves."""

    def __init__(self, work):
        self.work, self.commands = work, []
        self.two = self.three = False
        self.published = True  # whether version 2 is reachable from outside its container
        self.starts_two = True

    def compose_text(self):
        return (self.work / check.COMPOSE_FILE).read_text(encoding="utf-8")

    def refusing(self):
        data = self.work / "data"
        database = Path("config") / "absdatabase.sqlite"
        waiting = (data / "audiobookshelf" / database).exists()
        return waiting and not (data / "audiobookshelf-3" / database).exists()

    def serves_three(self):
        return (
            self.three
            and not self.refusing()
            and "exit 1\n        fi\n        exit 1" not in (self.compose_text())
        )

    def compose(self, command):
        if "up" in command:
            if "no-such-image" in self.compose_text():
                return 1, "No such image"
            self.three = True
        if {"stop", "rm", "down"} & set(command):
            self.three = False
        if "exec" in command:
            return (0, '{"serverVersion": "3.0.1"}') if self.serves_three() else (1, "restarting")
        return 0, ""

    def reply(self, command):
        if command[1] == "compose":
            return self.compose(command)
        if command[1] == "run":
            if not self.starts_two:
                return 1, "no"
            self.two = True
        if command[1] == "rm":
            self.two = False
        said = {"ps": "abc\n" if self.three else "", "inspect": "2\n", "logs": check.REFUSAL}
        return 0, said.get(command[1], "")

    def __call__(self, command):
        self.commands.append(list(command))
        code, text = self.reply(command)
        return subprocess.CompletedProcess(command, code, text, text if code else "")

    def ask(self, path, body=None):
        if self.two and self.published:
            return {"serverVersion": "2.39.0", "user": body}
        return {"serverVersion": "3.0.1"} if self.serves_three() else None


@pytest.fixture
def rig(tmp_path):
    major = check.load_script()
    machine = Machine(tmp_path)
    host = check.make_host(major, tmp_path)
    with closing(sqlite3.connect(host.old / major.DATABASE)) as db:
        db.execute("CREATE TABLE users (id INTEGER)")
        db.execute("INSERT INTO users VALUES (1)")
        db.commit()
    return check.Rig(major, host, tmp_path, machine, machine.ask, sleep=lambda _: None)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """Before any `load_script`, whose module takes `time.sleep` as a default."""
    monkeypatch.setattr(check.time, "sleep", lambda _: None)
    monkeypatch.setattr(check, "ANSWER_ATTEMPTS", 2)


def bounds():
    text = (REPO / "checks" / "audiobookshelf-2-comes-back.toml").read_text(encoding="utf-8")
    return tomllib.loads(text)["measure"]


def misses(measured):
    """The bounds of the real check file that `measured` does not meet."""
    return {
        name
        for name, bound in bounds().items()
        if not bound.get("min", 0) <= measured[name] <= bound.get("max", 10**9)
    }


def test_measure_passes_when_version_2_comes_back_every_time(rig):
    measured = check.measure(rig)
    assert misses(measured) == set()
    assert measured["failures_forced"] == len(check.FAILURES) == 7


def test_measure_sees_a_version_2_that_the_port_does_not_reach(rig):
    """Regression guard: asked from inside its own container, this one used to pass."""
    rig.run.two = True
    rig.run.published = False
    assert check.version_2_status(rig, attempts=2) == {}
    result = check.measure_failure(rig, "out_of_space")
    assert rig.run.two
    assert (result["failures_forced"], result["version_2_answers"]) == (1, 0)
    assert result["version_2_logs_in"] == 0


def test_measure_sees_the_reported_symptom(rig, monkeypatch):
    """The script stopping before it puts anything back: no version 2, version 3 restarting."""
    real_load = check.load_script

    def load(*args):
        module = real_load(*args)

        def give_up(*_):
            raise module.MigrationError("1 bytes free and this needs 2")

        module.migrate = give_up
        return module

    monkeypatch.setattr(check, "load_script", load)
    result = check.measure_failure(rig, "out_of_space")
    assert (result["failures_forced"], result["version_3_refused_first"]) == (1, 1)
    assert (result["version_2_answers"], result["version_3_still_up"]) == (0, 1)


@pytest.mark.parametrize("write", ["change", "add", "touch"])
def test_measure_sees_a_write_to_version_2s_folder(rig, monkeypatch, write):
    real_load = check.load_script
    cover = rig.host.old / "metadata" / "cover.jpg"
    cover.write_bytes(b"cover")

    def load(*args):
        module = real_load(*args)
        real = module.require_space

        def writing(source, target):
            if write == "add":
                (source / "new").write_bytes(b"")
            elif write == "change":
                cover.write_bytes(b"other")
            else:
                os.utime(cover, (1, 1))
            real(source, target)

        module.require_space = writing
        return module

    monkeypatch.setattr(check, "load_script", load)
    assert check.measure_failure(rig, "out_of_space")["folder_files_changed"] == 1


def test_measure_refuses_to_judge_without_a_version_2(rig):
    rig.run.published = False
    with pytest.raises(rig.major.MigrationError, match="nothing was measured"):
        check.measure(rig)


def test_measure_refuses_to_judge_without_a_user(rig):
    rig.ask = lambda path, _=None: {"serverVersion": "2.39.0"} if path == "/status" else None
    with pytest.raises(rig.major.MigrationError, match="took no user"):
        check.measure(rig)


def test_version_2_status_does_not_take_version_3_for_it(rig):
    rig.ask = lambda _: {"serverVersion": "3.0.1"}
    assert check.version_2_status(rig, attempts=2) == {}


def test_roll_out_needs_a_refusal_and_a_silent_port(rig):
    assert check.roll_out(rig)
    rig.ask = lambda _: {"serverVersion": "2.39.0"}
    assert not check.roll_out(rig)
    (rig.host.new / rig.major.DATABASE).parent.mkdir(parents=True, exist_ok=True)
    rig.run.reply = lambda command: (0, "")
    assert not check.roll_out(rig)


def test_load_script_uses_a_name_no_real_server_has():
    assert check.load_script().OLD_CONTAINER == check.CONTAINER


def test_on_loopback_keeps_the_port_and_hides_it_from_the_network():
    command = ["docker", "run", "--publish", "13378:80", "--name", "x", "image"]
    assert check.on_loopback(command)[3] == "127.0.0.1:13378:80"
    assert check.on_loopback(["docker", "ps"]) == ["docker", "ps"]


def test_make_host_has_a_project_and_folders_of_its_own(rig, tmp_path):
    assert rig.host.old.is_relative_to(tmp_path.resolve())
    compose = rig.host.compose
    assert compose[compose.index("--project-name") + 1] == check.PROJECT
    assert '- "127.0.0.1:13378:80"' in rig.run.compose_text()


def test_swap_refuses_a_stack_that_changed_shape():
    assert check.swap("a b", "a", "c") == "c b"
    with pytest.raises(ValueError, match="has 0 of"):
        check.swap("a b", "x", "c")


def test_port_taken_and_ask_port(monkeypatch):
    with socket.socket() as server:
        server.bind((check.LOOPBACK, 0))
        port = server.getsockname()[1]
        assert not check.port_taken(port, timeout=0.2)
        server.listen()
        assert check.port_taken(port)
    monkeypatch.setattr(check, "port_taken", lambda **_: False)
    assert check.ask_port("/status") is None


@pytest.mark.parametrize(
    ("body", "said"),
    [(b'{"a": 1}', {"a": 1}), (b"OK", {}), (b"{broken", None), (OSError("reset"), None)],
)
def test_ask_port_reads_a_reply(monkeypatch, body, said):
    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def read(self):
            if isinstance(body, OSError):
                raise body
            return body

    monkeypatch.setattr(check, "port_taken", lambda **_: True)
    monkeypatch.setattr(check.urllib.request, "urlopen", lambda *_, **__: Reply())
    assert check.ask_port("/login", check.USER) == said


@pytest.fixture
def started(monkeypatch, tmp_path):
    machine = Machine(tmp_path / "work")
    real_load = check.load_script

    def load(*args):
        module = real_load(*args)
        module.run_in = lambda _: machine
        return module

    monkeypatch.setattr(check, "load_script", load)
    monkeypatch.setattr(check, "measure", lambda _: {"version_2_answers": 7})
    return machine


def test_main_cleans_up_after_itself(started, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(check, "port_taken", lambda: False)
    assert check.main(["--work", str(tmp_path / "work")]) == 0
    assert "version_2_answers = 7" in capsys.readouterr().out
    assert started.commands[-2] == ["docker", "rm", "--force", check.CONTAINER]
    assert "down" in started.commands[-1]


def test_main_starts_nothing_when_the_port_is_a_real_servers(
    started, monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(check, "port_taken", lambda: True)
    assert check.main(["--work", str(tmp_path / "work")]) == 1
    assert "13378 is in use" in capsys.readouterr().out
    assert not [c for c in started.commands if "run" in c or "up" in c]


def test_a_report_is_printed_for_each_failure(rig, capsys):
    check.measure_failure(rig, "rows_lost")
    line = capsys.readouterr().out.splitlines()[-1]
    assert json.loads(line)["error"].startswith("version 3 lost rows: users had 1 rows")
