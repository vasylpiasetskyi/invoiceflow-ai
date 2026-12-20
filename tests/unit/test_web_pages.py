"""The web skeleton: landing page, error pages, static files, theme switch, headers."""

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import APIRouter, HTTPException
from fastapi.testclient import TestClient

from invoiceflow.api.app import create_app
from invoiceflow.settings import Settings
from invoiceflow.storage.memory import MemoryStorage
from invoiceflow.web import landing
from invoiceflow.web.errors import is_api_path
from invoiceflow.web.rendering import STATIC_DIR, TEMPLATES_DIR, static_url

ROOT = Path(__file__).resolve().parents[2]
PAGE = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    app = create_app(settings, probes=[], storage=MemoryStorage())
    broken = APIRouter()

    @broken.get("/app/broken")
    async def broken_page() -> None:
        raise RuntimeError("boom")

    @broken.get("/documents/missing/test")
    async def missing_document() -> None:
        raise HTTPException(404, detail="document not found")

    app.include_router(broken)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


# Landing page -----------------------------------------------------------------------------


def test_the_landing_page_shows_the_demo_and_sign_in(client: TestClient) -> None:
    response = client.get("/", headers=PAGE)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert '<form method="post" action="/demo">' in response.text
    assert 'href="/login"' in response.text
    assert landing.REPORT_URL in response.text


def test_the_landing_page_shows_every_figure(client: TestClient) -> None:
    text = client.get("/").text

    for figure in landing.FIGURES:
        assert figure.label in text
        assert f"{figure.successes} of {figure.total}" in text
        assert figure.percent in text


def _metric(metrics: dict[str, object], path: str) -> dict[str, object]:
    value: object = metrics
    for key in path.split("."):
        assert isinstance(value, dict)
        value = value[key]
    assert isinstance(value, dict)
    return value


def test_the_landing_figures_are_the_reports() -> None:
    report = json.loads((ROOT / landing.REPORT).read_text())
    [run] = [run for run in report["runs"] if run["model"] == landing.MODEL]

    for figure in landing.FIGURES:
        metric = _metric(run["metrics"], figure.metric)
        assert (metric["successes"], metric["total"]) == (figure.successes, figure.total)
    lower = _metric(run["metrics"], "routing.wrong_caught")["ci95"]
    assert isinstance(lower, list)
    assert f"{100 * lower[0]:.1f}%" == landing.CAUGHT_LOWER_BOUND
    assert (ROOT / landing.REPORT_PAGE).is_file()
    assert report["dataset"]["synthetic"] is True


# Error pages ------------------------------------------------------------------------------


def test_an_unknown_page_is_the_designed_404(client: TestClient) -> None:
    response = client.get("/no-such-page", headers=PAGE)

    assert response.status_code == 404
    assert "Page not found" in response.text
    assert 'href="/"' in response.text


def test_a_failing_page_is_the_designed_500(client: TestClient) -> None:
    response = client.get("/app/broken", headers=PAGE)

    assert response.status_code == 500
    assert "Something broke" in response.text
    assert "boom" not in response.text


def test_api_errors_stay_json_even_for_browsers(client: TestClient) -> None:
    response = client.get("/documents/missing/test", headers=PAGE)

    assert response.status_code == 404
    assert response.json() == {"detail": "document not found"}


def test_api_clients_get_json_for_an_unknown_path(client: TestClient) -> None:
    response = client.get("/no-such-page", headers={"Accept": "application/json"})

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}


@pytest.mark.parametrize(
    ("path", "api"),
    [
        ("/documents", True),
        ("/documents/123/file", True),
        ("/review", True),
        ("/me", True),
        ("/openapi.json", True),
        ("/docs", True),
        ("/", False),
        ("/app/documents", False),
        ("/app/review", False),
        ("/documentsx", False),
        ("/login", False),
    ],
)
def test_api_paths_are_told_apart_from_pages(path: str, api: bool) -> None:
    assert is_api_path(path) is api


# Static files and the theme ---------------------------------------------------------------


def test_static_urls_carry_a_content_hash() -> None:
    url = static_url("app.css")

    assert re.fullmatch(r"/static/app\.css\?v=[0-9a-f]{12}", url)


@pytest.mark.parametrize(
    ("name", "content_type"),
    [
        ("app.css", "text/css"),
        ("theme.js", "text/javascript"),
        ("htmx-2.0.11.min.js", "text/javascript"),
        ("favicon.svg", "image/svg+xml"),
        ("fonts/public-sans-latin-wght.woff2", "font/woff2"),
    ],
)
def test_static_files_are_served(client: TestClient, name: str, content_type: str) -> None:
    response = client.get(static_url(name))

    assert response.status_code == 200
    assert response.headers["content-type"].startswith(content_type)


@pytest.mark.parametrize("path", ["/", "/no-such-page"])
def test_every_page_loads_the_theme_before_the_styles_and_has_the_switch(
    client: TestClient, path: str
) -> None:
    text = client.get(path, headers=PAGE).text

    theme = text.index(f'<script src="{static_url("theme.js")}"></script>')
    assert theme < text.index(static_url("app.css"))
    assert "data-theme-toggle" in text
    assert 'aria-pressed="false"' in text


def test_templates_have_no_inline_scripts_styles_or_handlers() -> None:
    for template in TEMPLATES_DIR.glob("*.html"):
        text = template.read_text()
        assert not re.search(r"<script(?![^>]*\bsrc=)", text), template.name
        assert "<style" not in text, template.name
        assert not re.search(r"\sstyle=", text), template.name
        assert not re.search(r"\son[a-z]+=", text), template.name


def test_the_built_css_has_both_themes() -> None:
    css = (STATIC_DIR / "app.css").read_text()

    assert ".dark" in css
    assert "--paper" in css


# Headers ----------------------------------------------------------------------------------


def test_pages_get_the_security_headers(client: TestClient) -> None:
    response = client.get("/", headers=PAGE)

    csp = response.headers["content-security-policy"]
    assert "default-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "unsafe-inline" not in csp
    assert "unsafe-eval" not in csp
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "same-origin"


def test_error_pages_get_the_security_headers(client: TestClient) -> None:
    response = client.get("/no-such-page", headers=PAGE)

    assert "content-security-policy" in response.headers


def test_the_api_docs_keep_their_defaults(client: TestClient) -> None:
    response = client.get("/docs")

    assert response.status_code == 200
    assert "content-security-policy" not in response.headers


def test_json_responses_are_not_sniffed(client: TestClient) -> None:
    response = client.get("/health")

    assert response.headers["x-content-type-options"] == "nosniff"
    assert "content-security-policy" not in response.headers
