"""The production compose file keeps its safety rules: only Caddy is reachable, the
app trusts forwarded addresses only from the compose network, and the example env
file starts a worker that can run under its spend cap."""

import re
from pathlib import Path
from typing import Any

import yaml

from invoiceflow.llm.prices import load_prices

ROOT = Path(__file__).resolve().parents[2]
APP_SERVICES = {"api", "worker", "migrate", "storage-init", "seed-demo"}


def compose() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load((ROOT / "docker-compose.prod.yml").read_text())
    return loaded


def env_example() -> dict[str, str]:
    values = {}
    for line in (ROOT / ".env.prod.example").read_text().splitlines():
        match = re.match(r"^([A-Z_0-9]+)=([^ #]*)", line)
        if match:
            values[match[1]] = match[2]
    return values


def test_only_caddy_publishes_ports() -> None:
    services = compose()["services"]

    assert {name for name, service in services.items() if "ports" in service} == {"caddy"}
    assert "adminer" not in services


def test_app_services_share_one_hardened_image() -> None:
    services = compose()["services"]

    assert set(services) >= APP_SERVICES
    for name in APP_SERVICES:
        service = services[name]
        assert service["image"] == "${IMAGE:-invoiceflow:prod}", name
        assert service["read_only"] is True, name
        assert service["cap_drop"] == ["ALL"], name
        assert service["environment"]["SESSION_COOKIE_SECURE"] == "true", name


def test_forwarded_addresses_are_trusted_from_the_compose_network_only() -> None:
    config = compose()
    [network] = config["networks"]["default"]["ipam"]["config"]

    for name in APP_SERVICES:
        trusted = config["services"][name]["environment"]["FORWARDED_ALLOW_IPS"]
        assert trusted == network["subnet"] != "*", name


def test_bundled_parts_are_profiles_that_the_example_turns_on() -> None:
    services = compose()["services"]

    assert services["db"]["profiles"] == ["db"]
    assert services["minio"]["profiles"] == services["storage-init"]["profiles"] == ["minio"]
    assert services["seed-demo"]["profiles"] == ["demo"]
    assert env_example()["COMPOSE_PROFILES"].split(",") == ["db", "minio", "demo"]


def test_caddy_proxies_to_services_that_exist() -> None:
    caddyfile = (ROOT / "deploy" / "Caddyfile").read_text()
    services = compose()["services"]

    upstreams = re.findall(r"reverse_proxy (\S+):\d+", caddyfile)
    assert upstreams == ["api", "minio"]
    assert set(upstreams) <= set(services)


def test_the_example_model_is_priced_so_the_capped_worker_starts() -> None:
    env = env_example()

    assert env["LLM_DAILY_SPEND_CAP_USD"] == "1.00"
    assert env["LLM_MODEL"] in load_prices()
