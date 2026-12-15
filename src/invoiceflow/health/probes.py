"""Readiness probes: can this process reach the services it needs?

Each probe raises `ProbeError` with a short, safe message on failure. Messages go
into the public `/ready` response, so they never contain URLs, keys or passwords.
Unexpected exceptions are reported by type name only and logged in full.
"""

import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

import anyio
import httpx
from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

logger = logging.getLogger(__name__)


class ProbeError(Exception):
    """A dependency is not ready. The message is safe to show to clients."""


class Probe(Protocol):
    name: str

    async def check(self) -> None:
        """Return if the dependency is ready, raise `ProbeError` if not."""
        ...


@dataclass(frozen=True)
class ProbeResult:
    name: str
    ok: bool
    duration_ms: float
    error: str | None = None


class DatabaseProbe:
    name = "db"

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def check(self) -> None:
        try:
            async with self._engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        except (DBAPIError, OSError) as exc:
            raise ProbeError("cannot connect to database") from exc


class StorageProbe:
    name = "storage"

    def __init__(self, client: "S3Client", bucket: str) -> None:
        self._client = client
        self._bucket = bucket

    async def check(self) -> None:
        # boto3 is sync: run it in a worker thread. On timeout, stop waiting for it;
        # the client's own short timeouts end the thread soon after.
        await anyio.to_thread.run_sync(self._head_bucket, abandon_on_cancel=True)

    def _head_bucket(self) -> None:
        try:
            self._client.head_bucket(Bucket=self._bucket)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("404", "NoSuchBucket"):
                raise ProbeError(f"bucket '{self._bucket}' does not exist") from exc
            if code in ("403", "AccessDenied"):
                raise ProbeError(f"access denied to bucket '{self._bucket}'") from exc
            raise ProbeError(f"storage error {code or 'unknown'}") from exc
        except BotoCoreError as exc:
            raise ProbeError("cannot reach storage endpoint") from exc


class LLMProbe:
    """Checks the OpenAI-compatible endpoint answers and the configured model is available."""

    name = "llm"

    def __init__(
        self,
        client: httpx.AsyncClient,
        base_url: str,
        model: str,
        api_key: str | None = None,
    ) -> None:
        self._client = client
        self._url = f"{base_url}/models"
        self._model = model
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    async def check(self) -> None:
        try:
            response = await self._client.get(self._url, headers=self._headers)
        except httpx.HTTPError as exc:
            raise ProbeError("cannot reach LLM endpoint") from exc

        if response.status_code != httpx.codes.OK:
            raise ProbeError(f"LLM endpoint returned HTTP {response.status_code}")

        try:
            models = {item["id"] for item in response.json()["data"]}
        except (ValueError, KeyError, TypeError) as exc:
            raise ProbeError("LLM endpoint returned an unexpected /models response") from exc

        if self._model not in models:
            raise ProbeError(f"model '{self._model}' is not available on the LLM endpoint")


async def run_probes(probes: Sequence[Probe], timeout_seconds: float) -> list[ProbeResult]:
    """Run all probes at the same time, each with its own timeout. Never raises."""
    results: dict[str, ProbeResult] = {}

    async def run_one(probe: Probe) -> None:
        started = time.perf_counter()
        error: str | None = None
        try:
            with anyio.fail_after(timeout_seconds):
                await probe.check()
        except TimeoutError:
            error = f"timed out after {timeout_seconds:g}s"
            logger.warning("readiness probe %s failed: %s", probe.name, error)
        except ProbeError as exc:
            error = str(exc)
            logger.warning("readiness probe %s failed: %s", probe.name, error, exc_info=exc)
        except Exception as exc:
            # Unknown errors may carry hosts or credentials: report the type only.
            error = f"unexpected error ({type(exc).__name__})"
            logger.exception("readiness probe %s failed", probe.name)
        duration_ms = round((time.perf_counter() - started) * 1000, 1)
        results[probe.name] = ProbeResult(probe.name, error is None, duration_ms, error)

    async with anyio.create_task_group() as tg:
        for probe in probes:
            tg.start_soon(run_one, probe)

    return [results[probe.name] for probe in probes]
