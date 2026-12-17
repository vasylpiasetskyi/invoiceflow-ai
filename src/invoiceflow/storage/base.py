"""The storage interface: where original uploaded files live.

The app depends on `Storage`, not on S3. `S3Storage` talks to any S3-compatible service;
`MemoryStorage` keeps objects in a dict, for API tests that do not need a real service.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

DOCUMENTS_PREFIX = "documents/"


def tenant_documents_prefix(tenant_id: uuid.UUID) -> str:
    """Where one tenant's files live, so maintenance can work tenant by tenant."""
    return f"{DOCUMENTS_PREFIX}{tenant_id}/"


def new_document_key(tenant_id: uuid.UUID) -> str:
    """A random object key for an uploaded file. Never derived from the user's file name."""
    return f"{tenant_documents_prefix(tenant_id)}{uuid.uuid4()}"


@dataclass(frozen=True, slots=True)
class StoredObject:
    key: str
    size: int
    last_modified: datetime  # timezone-aware


class StorageError(Exception):
    """The storage service failed or could not be reached. Worth a retry later."""


class ObjectNotFoundError(LookupError):
    """No object under this key. Retrying will not help."""


class Storage(Protocol):
    async def put(self, key: str, data: bytes, *, content_type: str) -> None:
        """Store `data` under `key`, replacing any object already there."""
        ...

    async def get(self, key: str) -> bytes:
        """Return the object's bytes. Raises ObjectNotFoundError if there is none."""
        ...

    async def delete(self, key: str) -> None:
        """Remove the object. A missing key is not an error."""
        ...

    async def list_objects(self, prefix: str) -> list[StoredObject]:
        """All objects whose key starts with `prefix`, in key order."""
        ...

    async def presigned_url(self, key: str, *, expires_in: int) -> str:
        """A URL that downloads the object without credentials for `expires_in` seconds.

        Does not check that the object exists; callers check the database first.
        """
        ...
