"""Opaque page cursors for keyset pagination.

A cursor is the position of the last row of a page, base64url-encoded JSON. Clients pass
it back unchanged; its content is not part of the API and may change.
"""

import base64
import binascii
import json
import uuid
from datetime import datetime

from invoiceflow.db.repositories import Position


class InvalidCursorError(ValueError):
    pass


def encode_cursor(position: Position) -> str:
    raw = json.dumps({"t": position.created_at.isoformat(), "id": str(position.id)})
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> Position:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        data = json.loads(raw)
        created_at = datetime.fromisoformat(data["t"])
        position = Position(created_at=created_at, id=uuid.UUID(data["id"]))
    except (binascii.Error, ValueError, KeyError, TypeError) as exc:
        raise InvalidCursorError("invalid cursor") from exc
    if created_at.tzinfo is None:
        raise InvalidCursorError("invalid cursor")
    return position
