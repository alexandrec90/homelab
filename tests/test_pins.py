"""The Python runtime is pinned in several files, and Dependabot reads none of them."""

import re
import tomllib
from pathlib import Path

import yaml

# run-tests: reads .github/ .devkit.toml
REPO = Path(__file__).resolve().parent.parent
GITHUB = REPO / ".github"


def pinned_python() -> str:
    config = tomllib.loads((REPO / ".devkit.toml").read_text(encoding="utf-8"))
    return config["python"]["version"]


def test_every_workflow_runs_the_pinned_python():
    pins = {
        (path.name, version)
        for path in (GITHUB / "workflows").glob("*.yml")
        for version in re.findall(
            r"""python-version:\s*["']?(\d[\d.]*)""", path.read_text(encoding="utf-8")
        )
    }
    assert {name for name, _ in pins} >= {"pr-gate.yml", "nightly.yml"}
    assert {version for _, version in pins} == {pinned_python()}


def test_the_setup_action_defaults_to_the_pinned_python():
    path = GITHUB / "actions/setup-python-env/action.yml"
    action = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert action["inputs"]["python-version"]["default"] == pinned_python()


def test_dependabot_moves_the_hooks_and_leaves_devkit_to_the_adoption():
    config = yaml.safe_load((GITHUB / "dependabot.yml").read_text(encoding="utf-8"))
    (entry,) = [u for u in config["updates"] if u["package-ecosystem"] == "pre-commit"]
    assert entry["ignore"] == [{"dependency-name": "*devkit*"}]
    # By pattern: Dependabot cannot place a `v` rev in a group by update type.
    assert list(entry["groups"].values()) == [{"patterns": ["*"]}]
