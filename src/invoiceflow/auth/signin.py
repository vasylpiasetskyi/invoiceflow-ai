"""Email and password sign-in for the web app, with a limit on failed attempts.

Failed attempts are rows in `login_attempts`. Sign-in is refused, before the password is
checked, once an email or a client IP has too many failures within the window. A wrong
email and a wrong password fail the same way and take about the same time.
"""

from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from invoiceflow.auth.passwords import hash_password, verify_password
from invoiceflow.db.models import LoginAttempt, Tenant, User


@dataclass(frozen=True)
class SignInLimits:
    max_failures_per_email: int
    max_failures_per_ip: int
    window: timedelta


class SignInError(Exception):
    """Sign-in failed. The message is safe to show: it never says which part was wrong."""


class WrongCredentialsError(SignInError):
    def __init__(self) -> None:
        super().__init__("The email or the password is wrong.")


class TooManyAttemptsError(SignInError):
    def __init__(self, window: timedelta) -> None:
        minutes = max(1, round(window.total_seconds() / 60))
        super().__init__(f"Too many failed sign-ins. Try again in {minutes} minutes.")


class UnknownUserError(LookupError):
    """No user has this email."""


def _clean_email(email: str) -> str:
    return email.strip().lower()[:320]


async def _failures(
    session: AsyncSession, column: InstrumentedAttribute[str], value: str, window: timedelta
) -> int:
    count = await session.scalar(
        select(func.count())
        .select_from(LoginAttempt)
        .where(column == value, LoginAttempt.created_at > func.now() - window)
    )
    return count or 0


async def sign_in(
    session: AsyncSession, *, email: str, password: str, client_ip: str, limits: SignInLimits
) -> tuple[User, str]:
    """The user and their tenant's name, or a SignInError. The caller commits either way,
    so a failure is recorded."""
    address = _clean_email(email)
    ip = client_ip[:64]
    if (
        await _failures(session, LoginAttempt.email, address, limits.window)
        >= limits.max_failures_per_email
        or await _failures(session, LoginAttempt.client_ip, ip, limits.window)
        >= limits.max_failures_per_ip
    ):
        raise TooManyAttemptsError(limits.window)

    row = (
        await session.execute(
            select(User, Tenant.name)
            .join(Tenant, Tenant.id == User.tenant_id)
            .where(User.email == address)
        )
    ).one_or_none()
    # An unknown email still costs one verification (see verify_password).
    if not verify_password(row[0].password_hash if row else None, password) or row is None:
        # Old rows go as new ones come: the table holds about one window of failures.
        await session.execute(
            delete(LoginAttempt).where(LoginAttempt.created_at < func.now() - limits.window)
        )
        session.add(LoginAttempt(email=address, client_ip=ip))
        await session.flush()
        raise WrongCredentialsError()

    user, tenant_name = row
    # A success clears the email's failures; the IP's stay, so one IP cannot try many
    # accounts by signing in to its own between attempts.
    await session.execute(delete(LoginAttempt).where(LoginAttempt.email == address))
    return user, tenant_name


async def set_password(session: AsyncSession, email: str, password: str) -> User:
    """Set a user's password. Raises UnknownUserError for an unknown email, WeakPasswordError
    for a bad password. The caller commits."""
    user = await session.scalar(select(User).where(User.email == _clean_email(email)))
    if user is None:
        raise UnknownUserError(f"no user with email {_clean_email(email)}")
    user.password_hash = hash_password(password)
    await session.flush()
    return user
