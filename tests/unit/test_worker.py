from datetime import timedelta

import pytest

from invoiceflow.worker.worker import backoff_delay


@pytest.mark.parametrize(
    ("attempt", "seconds"),
    [(1, 10), (2, 20), (3, 40), (4, 80), (7, 600), (30, 600)],
)
def test_backoff_doubles_up_to_the_cap(attempt: int, seconds: float) -> None:
    delay = backoff_delay(attempt, base=10, cap=600, rand=lambda: 1.0)
    assert delay == timedelta(seconds=seconds)


def test_jitter_keeps_half_to_all_of_the_delay() -> None:
    assert backoff_delay(3, base=10, cap=600, rand=lambda: 0.0) == timedelta(seconds=20)
    assert backoff_delay(3, base=10, cap=600, rand=lambda: 0.5) == timedelta(seconds=30)


def test_zero_base_means_no_wait() -> None:
    assert backoff_delay(5, base=0, cap=600) == timedelta(0)
