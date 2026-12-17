import pytest

from invoiceflow.auth.keys import KEY_PREFIX, PREFIX_LENGTH, generate_key, hash_key
from invoiceflow.auth.users import normalize_email


def test_a_new_key_is_random_and_only_its_hash_is_kept() -> None:
    first, second = generate_key(), generate_key()

    assert first.key != second.key
    assert first.key.startswith(KEY_PREFIX)
    assert len(first.key) > 40  # 32 random bytes, base64
    assert first.prefix == first.key[:PREFIX_LENGTH]
    assert first.key_hash == hash_key(first.key)
    assert len(first.key_hash) == 64
    assert first.key not in first.key_hash


@pytest.mark.parametrize(
    ("raw", "clean"),
    [("Admin@Example.COM", "admin@example.com"), ("  a.b@c.io ", "a.b@c.io")],
)
def test_emails_are_lower_case_and_trimmed(raw: str, clean: str) -> None:
    assert normalize_email(raw) == clean


@pytest.mark.parametrize("bad", ["", "admin", "@example.com", "a@b", "a b@c.io", "a@b@c.io"])
def test_odd_emails_are_refused(bad: str) -> None:
    with pytest.raises(ValueError, match="not an email address"):
        normalize_email(bad)
