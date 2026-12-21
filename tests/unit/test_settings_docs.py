"""Every setting is documented: in .env.example, and in the reference of docs/deploy.md,
together with every variable the compose files read. A new setting without docs fails."""

import re
from pathlib import Path

import pytest

from invoiceflow.settings import Settings

ROOT = Path(__file__).resolve().parents[2]
SETTINGS = sorted(name.upper() for name in Settings.model_fields)


def reference() -> str:
    deploy = (ROOT / "docs" / "deploy.md").read_text()
    return deploy.split("## Settings reference", 1)[1]


def compose_variables(file: str) -> set[str]:
    return set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)", (ROOT / file).read_text()))


@pytest.mark.parametrize("name", SETTINGS)
def test_setting_is_in_env_example(name: str) -> None:
    env = (ROOT / ".env.example").read_text()

    assert re.search(rf"^(# )?{name}=", env, re.MULTILINE), f"{name} is not in .env.example"


@pytest.mark.parametrize("name", SETTINGS)
def test_setting_is_in_the_deploy_reference(name: str) -> None:
    assert f"`{name}`" in reference(), f"{name} is not in the docs/deploy.md reference"


@pytest.mark.parametrize("file", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_compose_variables_are_in_the_deploy_reference(file: str) -> None:
    missing = {name for name in compose_variables(file) if f"`{name}`" not in reference()}

    assert not missing, f"{file} reads undocumented variables: {sorted(missing)}"
