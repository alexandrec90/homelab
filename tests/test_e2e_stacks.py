"""The stacks against real Docker: the tier `scripts/e2e.py --ci` runs and no other run does.

Everything else in `tests/` reads text, so nothing there can say Docker accepts what the
deploy tool produces, that a pin still names an image, or that the proxy loads the config
generated for it. These drive `python -m homelab` the way a host does.

They need a Docker daemon and the public registries and nothing of this workstation's, so
they are `ci_e2e`: the `E2E` job in `pr-gate.yml` runs them on `ubuntu-latest`. No real
host, NAS or LAN address is reached: the inventory is replaced with `10.0.0.x` machines.

Every test works in a copy of the checkout under `tmp_path`, so a real `.env`,
`.generated/` and `data/` are never touched. No stack runs as written, because the machine
running them is not a host and its ports may not be free: the only containers started are
the proxy's, Audiobookshelf's and Nextcloud's, with their published ports taken out.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest
from support import past_rate_limit

from homelab import envfile, stack
from homelab.deploy import PROJECT
from homelab.fleet import PROXY_STACK, load_fleet, load_stacks

pytestmark = [pytest.mark.ci_e2e, pytest.mark.usefixtures("docker")]

REPO = Path(__file__).resolve().parent.parent
PLACEHOLDER = "e2e-placeholder"
# Long enough for a first pull of the proxy image; a hung daemon must still end the night.
TIMEOUT_SECONDS = 600
EDGE = "edge"
PUBLISHED_PORTS = re.compile(r"^ +ports:\n(?: +- .*\n)+", re.MULTILINE)
# By address: from inside the image, `wget` to `localhost:2019` is refused.
CADDY_SERVERS = "http://127.0.0.1:2019/config/apps/http/servers"

MACHINES = [machine.name for machine in load_fleet(REPO).machines]
IMAGES = sorted(
    {
        str(service["image"])
        for one in load_stacks(REPO).values()
        for service in stack._services(one).values()
    }
)


def run(command: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=cwd,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT_SECONDS,
        check=False,
    )


def homelab(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """`python -m homelab` as a host runs it: `-S` leaves out every installed package."""
    return run([sys.executable, "-S", "-m", "homelab", *args], root)


def passed(done: subprocess.CompletedProcess[str]) -> subprocess.CompletedProcess[str]:
    assert done.returncode == 0, f"{done.args}\n{done.stdout}\n{done.stderr}"
    return done


def place(root: Path, machines: dict[str, list[str]]) -> None:
    """Replace the inventory, with room on each machine for whatever it is given."""
    lines = ['domain = "home.arpa"']
    for number, (name, stacks) in enumerate(machines.items(), start=1):
        lines.append(f'[machines.{name}]\naddress = "10.0.0.{number}"')
        lines.append(f"memory_mb = 1000000\nstacks = {json.dumps(stacks)}")
    (root / "inventory.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture(scope="module")
def docker() -> None:
    """A failure, not a skip: with no Docker the whole tier would skip, and that is red too."""
    if shutil.which("docker") is None:
        pytest.fail("no docker on PATH")
    if run(["docker", "info"]).returncode != 0:
        pytest.fail("the Docker daemon is not running")
    if run(["docker", "buildx", "version"]).returncode != 0:
        pytest.fail("no docker buildx plugin, which reads each pin")


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """What a host clones, set up by `init`, with every stack's variables filled in."""
    for name in ("homelab", "stacks"):
        ignore = shutil.ignore_patterns("__pycache__")
        shutil.copytree(REPO / name, tmp_path / name, ignore=ignore)
    for name in ("inventory.toml", ".env.example"):
        shutil.copy(REPO / name, tmp_path / name)
    passed(homelab(tmp_path, "init"))
    env = tmp_path / ".env"
    values = envfile.parse_env(env.read_text(encoding="utf-8"))
    text = "".join(f"{name}={value or PLACEHOLDER}\n" for name, value in values.items())
    env.write_text(text, encoding="utf-8", newline="\n")
    return tmp_path


def place_alone(root: Path, name: str, published: int) -> None:
    """Put one stack on `EDGE`, publishing nothing, and the rest of the fleet elsewhere.

    A deploy always uses the project name `homelab` and removes that project's orphans, so
    on a machine already running one this would take the real services down. It refuses.
    """
    label = f"label=com.docker.compose.project={PROJECT}"
    existing = passed(run(["docker", "ps", "--all", "--quiet", "--filter", label])).stdout
    if existing.strip():
        pytest.fail(f"this machine already has a compose project named {PROJECT}")
    place(root, {EDGE: [name], "rest": sorted(set(load_stacks(root)) - {name})})
    compose = root / "stacks" / name / "compose.yaml"
    text, removed = PUBLISHED_PORTS.subn("", compose.read_text(encoding="utf-8"))
    assert removed == published, f"the {name} stack publishes its ports some other way now"
    compose.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def proxy_deploy(checkout: Path) -> Iterator[subprocess.CompletedProcess[str]]:
    """`deploy` of the real proxy, unpublished, with the rest of the fleet behind it."""
    place_alone(checkout, PROXY_STACK, published=1)
    try:
        yield homelab(checkout, "deploy", "--machine", EDGE)
    finally:
        homelab(checkout, "compose", "--machine", EDGE, "down", "--volumes")


@pytest.mark.parametrize("machine", MACHINES)
def test_compose_accepts_what_a_machine_deploys(checkout, machine):
    passed(homelab(checkout, "compose", "--machine", machine, "config", "--quiet"))


def test_compose_accepts_every_stack_on_one_machine(checkout):
    """Unplaced stacks included: the inventory may move any stack next to any other."""
    place(checkout, {"everything": sorted(load_stacks(checkout))})
    passed(homelab(checkout, "compose", "--machine", "everything", "config", "--quiet"))


@pytest.mark.parametrize("image", IMAGES)
def test_a_pinned_image_is_on_its_registry(image):
    """Regression guard for the pin a host's `docker compose pull` would stop on.

    Read with buildx, the resolver a pull uses, not `docker manifest inspect`: that
    client refused valkey's OCI index with "manifest verification failed for digest"
    although the registry served it under that digest and its bytes hash to it.
    """
    passed(past_rate_limit(lambda: run(["docker", "buildx", "imagetools", "inspect", image])))


def test_deploy_serves_the_whole_fleet_from_a_real_proxy(checkout, proxy_deploy):
    """Pull, up and Caddy's reload, then every route read back out of the running proxy."""
    passed(proxy_deploy)
    command = ("exec", "-T", "caddy", "wget", "-qO-", CADDY_SERVERS)
    served = passed(homelab(checkout, "compose", "--machine", EDGE, *command)).stdout
    sites = load_fleet(checkout).sites()
    assert sites, "the fleet has no routes, so this proves nothing"
    assert [site.host for site in sites if site.host not in served] == []


# A server the way a person leaves it: its first user, and a library. Then what the next
# version has to do with it: let that user in, list the library, and add another.
ABS_CALLS = """
const base = 'http://127.0.0.1/audiobookshelf'
const call = async (path, body, token) => {
  const headers = { 'content-type': 'application/json', authorization: 'Bearer ' + token }
  const method = body ? 'POST' : 'GET'
  const reply = await fetch(base + path, { method, headers, body: body && JSON.stringify(body) })
  if (!reply.ok) throw new Error(path + ' ' + reply.status + ' ' + (await reply.text()))
  return reply.headers.get('content-type')?.includes('json') ? reply.json() : reply.text()
}
const main = async (first, library) => {
  for (let tries = 60; ; tries--) {
    try { await call('/status'); break } catch (error) { if (!tries) throw error }
    await new Promise((resolve) => setTimeout(resolve, 1000))
  }
  const who = { username: 'root', password: 'e2e-password' } // pragma: allowlist secret
  if (first) await call('/init', { newRoot: who })
  const token = (await call('/login', who)).user.accessToken
  const folders = [{ fullPath: '/audiobooks' }]
  await call('/api/libraries', { name: library, folders, mediaType: 'book' }, token)
  const { libraries } = await call('/api/libraries', null, token)
  console.log(JSON.stringify(libraries.map((one) => one.name).sort()))
}
"""


def load_major(checkout: Path, name: str) -> ModuleType:
    """A carry-over script, copied into the checkout and imported from there."""
    (checkout / "scripts").mkdir()
    script = shutil.copy(REPO / "scripts" / f"{name}.py", checkout / "scripts")
    spec = importlib.util.spec_from_file_location(f"{name.replace('-', '_')}_e2e", script)
    assert spec is not None
    assert spec.loader is not None
    major = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = major  # dataclasses reads its module's annotations here
    spec.loader.exec_module(major)
    return major


@pytest.fixture
def audiobookshelf_2(checkout: Path) -> Iterator[ModuleType]:
    """Version 2 running on a host's own folders, as `scripts/audiobookshelf-major.py` runs it."""
    major = load_major(checkout, "audiobookshelf-major")
    if run(["docker", "container", "inspect", major.OLD_CONTAINER]).returncode == 0:
        pytest.fail(f"this machine already has a container named {major.OLD_CONTAINER}")
    place_alone(checkout, "audio", published=2)
    host = major.read_host(checkout, EDGE)
    for name in ("config", "metadata"):
        (host.old / name).mkdir(parents=True)
    command = major.old_version_command(host)
    port = command.index("--publish")
    try:
        passed(run([*command[:port], *command[port + 2 :]]))
        yield major
    finally:
        run(["docker", "rm", "--force", major.OLD_CONTAINER])
        homelab(checkout, "compose", "--machine", EDGE, "down")


def test_audiobookshelf_2_data_is_carried_to_3(checkout, audiobookshelf_2):
    """The guard refuses version 2's data, and the script then carries every row over."""
    major = audiobookshelf_2
    seed = [major.OLD_CONTAINER, "node", "-e", ABS_CALLS + "main(true, 'Before')"]
    assert json.loads(passed(run(["docker", "exec", *seed])).stdout) == ["Before"]

    compose = ("compose", "--machine", EDGE)
    refused = homelab(checkout, *compose, "run", "--rm", "--no-deps", major.SERVICE)
    assert refused.returncode == 1
    assert "audiobookshelf-major.py" in refused.stdout + refused.stderr

    script = ["scripts/audiobookshelf-major.py", "--machine", EDGE]
    done = run([sys.executable, "-S", *script], checkout)
    report = (checkout / "logs" / "audiobookshelf-major.json").read_text(encoding="utf-8")
    assert done.returncode == 0, report
    assert json.loads(report)["status"] == "carried over"

    after = (major.SERVICE, "node", "-e", ABS_CALLS + "main(false, 'After')")
    served = passed(homelab(checkout, *compose, "exec", "-T", *after)).stdout
    assert json.loads(served) == ["After", "Before"]


# Something in every kind of table people fill: a login, a group, a setting whose text is
# not ASCII, and a file Nextcloud has indexed.
NEXTCLOUD_SEED = """
set -e
OC_PASS=e2e-Password-77 php occ user:add --password-from-env --display-name 'Zoë 🎈' zoe
php occ group:add family
php occ group:adduser family zoe
php occ config:app:set homelab e2e --value 'Zoë 🎈'
mkdir -p data/zoe/files
echo carried > data/zoe/files/note.txt
php occ files:scan zoe
"""


@pytest.fixture
def nextcloud_on_11(checkout: Path) -> Iterator[ModuleType]:
    """Nextcloud installed and used on MariaDB 11, as a machine that ran the old pin has it."""
    major = load_major(checkout, "nextcloud-db-major")
    place_alone(checkout, "cloud", published=1)
    host = major.read_host(checkout, EDGE)
    image = major.OLD_IMAGE
    compose = host.with_database("db-11", major.old_spec(host, image), dump=image)
    try:
        major.start_nextcloud(compose, major.run_in(checkout))
        inside = ["exec", "-T", "--user", "www-data", major.APP, "sh", "-c", NEXTCLOUD_SEED]
        passed(run([*compose, *inside], checkout))
        yield major
    finally:
        homelab(checkout, "compose", "--machine", EDGE, "down")
        # The containers' own users own what they wrote, and pytest could not remove it.
        clean = ["docker", "run", "--rm", "--volume", f"{host.data.parent.as_posix()}:/data"]
        run([*clean, "--entrypoint", "rm", image, "-rf", "/data/nextcloud"])


def test_nextcloud_is_carried_from_mariadb_11_to_12(checkout, nextcloud_on_11, monkeypatch):
    """Refused before the script, back on 11 when tables differ, and whole on 12 after it."""
    major = nextcloud_on_11
    compose = ("compose", "--machine", EDGE)

    def occ(*args: str) -> str:
        inside = ("exec", "-T", "--user", "www-data", major.APP, "php", "occ", *args)
        return passed(homelab(checkout, *compose, *inside)).stdout

    def server() -> str:
        inside = ("exec", "-T", major.DATABASE, "mariadbd", "--version")
        return passed(homelab(checkout, *compose, *inside)).stdout

    def seeded() -> list[object]:
        zoe = json.loads(occ("user:info", "zoe", "--output=json"))
        setting = occ("config:app:get", "homelab", "e2e").strip()
        note = occ("files:get", "/zoe/files/note.txt").strip()
        return [zoe["display_name"], zoe["groups"], setting, note]

    def database_checks() -> dict[str, str]:
        """What Nextcloud says of its database. It exits 1 over any advice, e-mail's too."""
        inside = ("exec", "-T", "--user", "www-data", major.APP, "php", "occ", "setupchecks")
        said = json.loads(homelab(checkout, *compose, *inside, "--output=json").stdout)
        return {name.rpartition("\\")[2]: c["severity"] for name, c in said["database"].items()}

    on_11 = database_checks()
    assert seeded() == ["Zoë 🎈", ["family"], "Zoë 🎈", "carried"]

    refused = homelab(checkout, *compose, "run", "--rm", "--no-deps", major.DATABASE)
    assert refused.returncode == 1
    assert "nextcloud-db-major.py" in refused.stdout + refused.stderr

    host = major.read_host(checkout, EDGE)
    with monkeypatch.context() as patch:
        patch.setattr(major, "differences", lambda before, after: ["forced"])
        report = major.migrate(host, major.run_in(checkout), "forced")
    assert (report["status"], report["running"]) == ("failed", major.OLD_IMAGE), report
    assert "forced" in report["error"]
    assert "11.8" in server()

    script = ["scripts/nextcloud-db-major.py", "--machine", EDGE]
    done = run([sys.executable, "-S", *script], checkout)
    text = (checkout / "logs" / "nextcloud-db-major.json").read_text(encoding="utf-8")
    assert done.returncode == 0, text
    assert json.loads(text)["status"] == "carried over"
    assert json.loads(text)["tables"]["nextcloud.oc_users"] == 2
    assert "12.3" in server()
    on_12 = database_checks()
    assert on_12["SupportedDatabase"] == "success"
    assert on_12 == on_11
    assert seeded() == ["Zoë 🎈", ["family"], "Zoë 🎈", "carried"]
    # What was there on 11 is untouched beside it, and so is the dump.
    assert Path(json.loads(text)["backup"], "databases.sql").stat().st_size > 0
