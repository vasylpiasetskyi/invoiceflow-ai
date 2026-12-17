"""The `invoiceflow` command.

invoiceflow create-user --email admin@example.com --role admin --tenant demo
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence

from invoiceflow.auth.users import UserExistsError, create_user
from invoiceflow.db.models import Role
from invoiceflow.db.session import create_engine, create_sessionmaker
from invoiceflow.settings import DatabaseSettings


async def _create_user(email: str, role: Role, tenant: str) -> int:
    settings = DatabaseSettings()  # pyright: ignore[reportCallIssue]  # reads DATABASE_URL
    engine = create_engine(settings)
    try:
        async with create_sessionmaker(engine)() as session:
            user, key = await create_user(session, email=email, role=role, tenant_name=tenant)
            await session.commit()
    finally:
        await engine.dispose()
    print(f"created {user.role} {user.email} in tenant {tenant.strip()}")
    print("API key (shown once; store it now, it cannot be shown again):")
    print(key.key)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="invoiceflow", description="InvoiceFlow AI admin commands."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser("create-user", help="create a user and print an API key")
    create.add_argument("--email", required=True)
    create.add_argument("--role", required=True, choices=[role.value for role in Role])
    create.add_argument("--tenant", required=True, help="tenant name; created if new")

    args = parser.parse_args(argv)
    try:
        if args.command == "create-user":
            return asyncio.run(_create_user(args.email, Role(args.role), args.tenant))
    except (UserExistsError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    parser.error(f"unknown command {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
