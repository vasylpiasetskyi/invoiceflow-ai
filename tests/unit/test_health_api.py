import anyio
import pytest
from fastapi.testclient import TestClient

from invoiceflow.api.app import create_app
from invoiceflow.health.probes import Probe, ProbeError
from invoiceflow.settings import Settings


class FakeProbe:
    def __init__(self, name: str, error: Exception | None = None, delay: float = 0) -> None:
        self.name = name
        self._error = error
        self._delay = delay

    async def check(self) -> None:
        if self._delay:
            await anyio.sleep(self._delay)
        if self._error:
            raise self._error


def client_with(settings: Settings, *probes: Probe) -> TestClient:
    return TestClient(create_app(settings, probes=probes))


def test_health_is_ok_even_when_dependencies_fail(settings: Settings) -> None:
    with client_with(settings, FakeProbe("db", ProbeError("down"))) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_ready_is_ok_when_all_probes_pass(settings: Settings) -> None:
    probes = (FakeProbe("db"), FakeProbe("storage"), FakeProbe("llm"))
    with client_with(settings, *probes) as client:
        response = client.get("/ready")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert set(body["checks"]) == {"db", "storage", "llm"}
    assert all(check["ok"] and check["error"] is None for check in body["checks"].values())


def test_ready_is_503_with_reason_when_one_probe_fails(settings: Settings) -> None:
    probes = (FakeProbe("db"), FakeProbe("llm", ProbeError("model 'x' is not available")))
    with client_with(settings, *probes) as client:
        response = client.get("/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "fail"
    assert body["checks"]["db"]["ok"] is True
    assert body["checks"]["llm"] == {
        "ok": False,
        "duration_ms": body["checks"]["llm"]["duration_ms"],
        "error": "model 'x' is not available",
    }


def test_ready_reports_timeout(settings: Settings) -> None:
    slow = FakeProbe("llm", delay=5)  # far longer than the 0.5 s test timeout
    with client_with(settings, FakeProbe("db"), slow) as client:
        response = client.get("/ready")

    assert response.status_code == 503
    assert response.json()["checks"]["llm"]["error"] == "timed out after 0.5s"


def test_ready_hides_details_of_unexpected_errors(settings: Settings) -> None:
    leaky = FakeProbe("db", RuntimeError("connect to postgres://admin:hunter2@10.0.0.5 failed"))
    with client_with(settings, leaky) as client:
        response = client.get("/ready")

    assert response.status_code == 503
    assert response.json()["checks"]["db"]["error"] == "unexpected error (RuntimeError)"
    assert "hunter2" not in response.text


@pytest.mark.parametrize("path", ["/health", "/ready"])
def test_endpoints_are_documented_in_openapi(settings: Settings, path: str) -> None:
    with client_with(settings, FakeProbe("db")) as client:
        schema = client.get("/openapi.json").json()

    assert path in schema["paths"]
