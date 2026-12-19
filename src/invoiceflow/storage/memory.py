"""In-memory storage for tests. Not for running the app: objects vanish with the process."""

from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import quote

from invoiceflow.storage.base import ObjectNotFoundError, StoredObject


def _utc_now() -> datetime:
    return datetime.now(UTC)


class MemoryStorage:
    def __init__(self, *, now: Callable[[], datetime] = _utc_now) -> None:
        self._now = now  # tests pass a clock to control object age
        self._objects: dict[str, tuple[bytes, str, datetime]] = {}

    async def put(self, key: str, data: bytes, *, content_type: str) -> None:
        self._objects[key] = (data, content_type, self._now())

    async def get(self, key: str) -> bytes:
        try:
            return self._objects[key][0]
        except KeyError:
            raise ObjectNotFoundError(key) from None

    async def delete(self, key: str) -> None:
        self._objects.pop(key, None)

    async def list_objects(self, prefix: str) -> list[StoredObject]:
        return [
            StoredObject(key=key, size=len(data), last_modified=modified)
            for key, (data, _, modified) in sorted(self._objects.items())
            if key.startswith(prefix)
        ]

    async def presigned_url(self, key: str, *, expires_in: int) -> str:
        return f"memory://{quote(key)}?expires_in={expires_in}"

    def content_type(self, key: str) -> str:
        """Test helper: the content type an object was stored with."""
        try:
            return self._objects[key][1]
        except KeyError:
            raise ObjectNotFoundError(key) from None
