import time

import pytest

from invoiceflow.auth.passwords import (
    MAX_LENGTH,
    MIN_LENGTH,
    WeakPasswordError,
    hash_password,
    verify_password,
)
from invoiceflow.web.auth import HOME, safe_next

GOOD = "correct horse battery"


def test_a_hash_is_argon2id_and_verifies() -> None:
    hashed = hash_password(GOOD)

    assert hashed.startswith("$argon2id$")
    assert GOOD not in hashed
    assert verify_password(hashed, GOOD)
    assert not verify_password(hashed, GOOD + "!")


def test_two_hashes_of_one_password_differ() -> None:
    assert hash_password(GOOD) != hash_password(GOOD)


@pytest.mark.parametrize("password", ["x" * (MIN_LENGTH - 1), "x" * (MAX_LENGTH + 1)])
def test_too_short_or_too_long_is_refused(password: str) -> None:
    with pytest.raises(WeakPasswordError):
        hash_password(password)


def test_no_hash_never_verifies() -> None:
    assert not verify_password(None, GOOD)
    assert not verify_password("", GOOD)
    assert not verify_password(None, "a password nobody has: only its verification time matters")


def test_a_broken_hash_does_not_verify() -> None:
    assert not verify_password("not-a-hash", GOOD)


def test_a_huge_password_is_refused_without_hashing() -> None:
    assert not verify_password(hash_password(GOOD), "x" * (MAX_LENGTH + 1))


def test_no_hash_takes_about_as_long_as_a_real_one() -> None:
    """A wrong email must not answer faster than a wrong password."""
    hashed = hash_password(GOOD)
    verify_password(None, GOOD)  # warm the dummy hash

    def timed(password_hash: str | None) -> float:
        start = time.perf_counter()
        for _ in range(3):
            verify_password(password_hash, "wrong password")
        return time.perf_counter() - start

    real, missing = timed(hashed), timed(None)
    assert missing > real / 3


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("/app/review", "/app/review"),
        ("/app/documents?status=needs_review", "/app/documents?status=needs_review"),
        (None, HOME),
        ("", HOME),
        ("/login", HOME),
        ("https://evil.example/app", HOME),
        ("//evil.example/app", HOME),
        ("/app//evil.example", HOME),
        ("/app\\..\\evil", HOME),
    ],
)
def test_after_sign_in_only_app_pages_are_allowed(target: str | None, expected: str) -> None:
    assert safe_next(target) == expected
