"""Behaviour every `Storage` implementation must share.

A test module subclasses `StorageContract` and provides a `storage` fixture with an empty
store. Each implementation then runs the same cases.
"""

from datetime import UTC, datetime, timedelta

import pytest

from invoiceflow.storage.base import ObjectNotFoundError, Storage

PDF = "application/pdf"


@pytest.mark.anyio
class StorageContract:
    async def test_get_returns_what_put_stored(self, storage: Storage) -> None:
        await storage.put("documents/a", b"%PDF-1.7 one", content_type=PDF)
        assert await storage.get("documents/a") == b"%PDF-1.7 one"

    async def test_put_replaces_an_existing_object(self, storage: Storage) -> None:
        await storage.put("documents/a", b"old", content_type=PDF)
        await storage.put("documents/a", b"new", content_type=PDF)
        assert await storage.get("documents/a") == b"new"

    async def test_get_of_a_missing_key_raises_not_found(self, storage: Storage) -> None:
        with pytest.raises(ObjectNotFoundError):
            await storage.get("documents/missing")

    async def test_delete_removes_the_object(self, storage: Storage) -> None:
        await storage.put("documents/a", b"x", content_type=PDF)
        await storage.delete("documents/a")
        with pytest.raises(ObjectNotFoundError):
            await storage.get("documents/a")

    async def test_delete_of_a_missing_key_is_not_an_error(self, storage: Storage) -> None:
        await storage.delete("documents/missing")

    async def test_list_returns_only_the_prefix_in_key_order(self, storage: Storage) -> None:
        await storage.put("documents/b", b"bb", content_type=PDF)
        await storage.put("documents/a", b"a", content_type=PDF)
        await storage.put("other/c", b"ccc", content_type=PDF)

        objects = await storage.list_objects("documents/")

        assert [(o.key, o.size) for o in objects] == [("documents/a", 1), ("documents/b", 2)]

    async def test_list_reports_a_recent_aware_modification_time(self, storage: Storage) -> None:
        await storage.put("documents/a", b"x", content_type=PDF)

        [obj] = await storage.list_objects("documents/")

        assert obj.last_modified.tzinfo is not None
        assert abs(datetime.now(UTC) - obj.last_modified) < timedelta(minutes=1)

    async def test_list_of_an_empty_prefix_is_empty(self, storage: Storage) -> None:
        assert await storage.list_objects("documents/") == []

    async def test_presigned_url_names_the_key_and_lifetime(self, storage: Storage) -> None:
        url = await storage.presigned_url("documents/a", expires_in=300)
        assert "documents/a" in url
        assert "300" in url
