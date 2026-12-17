"""API keys: random tokens shown once; only their SHA-256 hash is stored.

A slow password hash (argon2) protects low-entropy passwords from guessing. A key
with 256 random bits cannot be guessed, so a fast hash is enough, and it lets the
lookup by hash use a unique index.
"""

import hashlib
import secrets
from dataclasses import dataclass

KEY_PREFIX = "ifk_"  # makes keys recognisable, e.g. by secret scanners
PREFIX_LENGTH = 12  # what lists may show: "ifk_" and 8 random characters


@dataclass(frozen=True)
class NewKey:
    key: str  # give to the user once, never store
    prefix: str
    key_hash: str


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def generate_key() -> NewKey:
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    return NewKey(key=key, prefix=key[:PREFIX_LENGTH], key_hash=hash_key(key))
