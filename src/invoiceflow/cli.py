"""The `invoiceflow` command.

invoiceflow create-admin --email you@example.com [--tenant workspace] [--stdin]
invoiceflow create-user --email admin@example.com --role admin --tenant demo
invoiceflow set-password --email admin@example.com [--stdin]
invoiceflow seed-demo [--reset]
invoiceflow cleanup-orphans [--dry-run] [--older-than-minutes 60]
invoiceflow cleanup-sandboxes
invoiceflow worker
invoiceflow import-master-data --tenant demo --suppliers suppliers.json --purchase-orders pos.json
"""

import argparse
import asyncio
import getpass
import sys
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from invoiceflow.auth.passwords import check_strength
from invoiceflow.auth.signin import UnknownUserError, set_password
from invoiceflow.auth.users import UserExistsError, create_user
from invoiceflow.db.models import Role
from invoiceflow.db.session import create_engine, create_sessionmaker
from invoiceflow.demo.sandbox import delete_expired_sandboxes
from invoiceflow.demo.seed import DEMO_TENANT, SeedError, seed_demo
from invoiceflow.documents.orphans import DEFAULT_GRACE, cleanup_orphans
from invoiceflow.documents.upload import UploadLimits
from invoiceflow.masterdata.importer import (
    MasterDataError,
    import_master_data,
    read_master_data,
    tenant_id_by_name,
)
from invoiceflow.settings import DatabaseSettings, StorageSettings, get_settings
from invoiceflow.storage.base import StorageError
from invoiceflow.storage.s3 import S3Storage
from invoiceflow.worker.main import run_worker


class _DatabaseAndStorageSettings(DatabaseSettings, StorageSettings):
    pass


# Not the demo tenant: "View demo" visitors see every document in it.
DEFAULT_ADMIN_TENANT = "workspace"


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


async def _create_admin(email: str, tenant: str, password: str) -> int:
    settings = DatabaseSettings()  # pyright: ignore[reportCallIssue]  # reads DATABASE_URL
    engine = create_engine(settings)
    try:
        async with create_sessionmaker(engine)() as session:
            # One transaction: a refused password leaves no user without one behind.
            user, key = await create_user(session, email=email, role=Role.ADMIN, tenant_name=tenant)
            await set_password(session, user.email, password)
            await session.commit()
    finally:
        await engine.dispose()
    print(f"created admin {user.email} in tenant {tenant.strip()}")
    print("Sign in to the web app at /login with this email and password.")
    print("API key for Postman (shown once; store it now, it cannot be shown again):")
    print(key.key)
    return 0


def _read_password(*, from_stdin: bool) -> str:
    """The new password: one line from stdin for scripts, else typed twice without echo."""
    if from_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    password = getpass.getpass("New password: ")
    check_strength(password)  # say so before asking again
    if getpass.getpass("Repeat it: ") != password:
        raise ValueError("the passwords do not match")
    return password


async def _set_password(email: str, password: str) -> int:
    settings = DatabaseSettings()  # pyright: ignore[reportCallIssue]  # reads DATABASE_URL
    engine = create_engine(settings)
    try:
        async with create_sessionmaker(engine)() as session:
            user = await set_password(session, email, password)
            await session.commit()
    finally:
        await engine.dispose()
    print(f"password set for {user.email}; they can sign in to the web app")
    return 0


async def _seed_demo(*, reset: bool) -> int:
    settings = get_settings()
    engine = create_engine(settings)
    storage = S3Storage.from_settings(settings)
    try:
        report = await seed_demo(
            create_sessionmaker(engine),
            storage,
            dataset_dir=settings.demo_dataset_dir,
            run_file=settings.demo_run_file,
            limits=UploadLimits(
                max_bytes=settings.max_upload_bytes,
                max_pages=settings.max_upload_pages,
                job_max_attempts=settings.job_max_attempts,
            ),
            checks=settings.check_settings(),
            reset=reset,
        )
    finally:
        storage.close()
        await engine.dispose()
    if report.skipped:
        print(f"tenant {DEMO_TENANT} already has documents; nothing changed (--reset reloads it)")
    else:
        if report.deleted:
            print(f"deleted {report.deleted} documents from tenant {DEMO_TENANT}")
        print(f"loaded {report.loaded} invoices into tenant {DEMO_TENANT}")
    print(", ".join(f"{status} {count}" for status, count in report.statuses.items()))
    return 0


async def _cleanup_orphans(grace: timedelta, *, dry_run: bool) -> int:
    settings = _DatabaseAndStorageSettings()  # pyright: ignore[reportCallIssue]  # from env
    engine = create_engine(settings)
    storage = S3Storage.from_settings(settings)
    try:
        report = await cleanup_orphans(
            create_sessionmaker(engine), storage, grace=grace, dry_run=dry_run
        )
    finally:
        storage.close()
        await engine.dispose()
    verb = "would delete" if dry_run else "deleted"
    for key in report.orphans:
        print(f"{verb} {key}")
    print(f"checked {report.checked} objects; {verb} {len(report.orphans)} orphans")
    return 0


async def _cleanup_sandboxes() -> int:
    settings = _DatabaseAndStorageSettings()  # pyright: ignore[reportCallIssue]  # from env
    engine = create_engine(settings)
    storage = S3Storage.from_settings(settings)
    try:
        deleted = await delete_expired_sandboxes(
            create_sessionmaker(engine), storage, now=datetime.now(UTC)
        )
    finally:
        storage.close()
        await engine.dispose()
    for name in deleted:
        print(f"deleted {name}")
    print(f"deleted {len(deleted)} expired sandboxes")
    return 0


async def _import_master_data(tenant: str, suppliers: Path, purchase_orders: Path) -> int:
    data = read_master_data(suppliers, purchase_orders)
    settings = DatabaseSettings()  # pyright: ignore[reportCallIssue]  # reads DATABASE_URL
    engine = create_engine(settings)
    try:
        async with create_sessionmaker(engine)() as session:
            tenant_id = await tenant_id_by_name(session, tenant)
            report = await import_master_data(session, tenant_id, data)
            await session.commit()
    finally:
        await engine.dispose()
    print(
        f"tenant {tenant.strip()}: suppliers {report.suppliers_created} created, "
        f"{report.suppliers_updated} updated; purchase orders "
        f"{report.purchase_orders_created} created, {report.purchase_orders_updated} updated"
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="invoiceflow", description="InvoiceFlow AI admin commands."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    admin = commands.add_parser(
        "create-admin", help="create an admin who can sign in to the web app; prints an API key"
    )
    admin.add_argument("--email", required=True)
    admin.add_argument(
        "--tenant",
        default=DEFAULT_ADMIN_TENANT,
        help=f"tenant name; created if new (default {DEFAULT_ADMIN_TENANT!r})",
    )
    admin.add_argument(
        "--stdin", action="store_true", help="read the password from one line of stdin"
    )

    create = commands.add_parser("create-user", help="create a user and print an API key")
    create.add_argument("--email", required=True)
    create.add_argument("--role", required=True, choices=[role.value for role in Role])
    create.add_argument("--tenant", required=True, help="tenant name; created if new")

    password = commands.add_parser("set-password", help="set a user's password for the web sign-in")
    password.add_argument("--email", required=True)
    password.add_argument(
        "--stdin", action="store_true", help="read the password from one line of stdin"
    )

    demo = commands.add_parser(
        "seed-demo", help="load the demo tenant from the synthetic dataset and a recorded run"
    )
    demo.add_argument(
        "--reset",
        action="store_true",
        help=f"first delete every document of tenant {DEMO_TENANT!r}, then load it again",
    )

    cleanup = commands.add_parser(
        "cleanup-orphans", help="delete stored files that no document points to"
    )
    cleanup.add_argument(
        "--older-than-minutes",
        type=int,
        default=int(DEFAULT_GRACE.total_seconds() // 60),
        help="only files at least this old, so uploads in progress are left alone",
    )
    cleanup.add_argument("--dry-run", action="store_true", help="list, do not delete")

    commands.add_parser(
        "cleanup-sandboxes",
        help="delete expired visitor sandboxes and their files (the worker does it hourly)",
    )

    commands.add_parser(
        "worker", help="process queued documents until SIGTERM; delete expired sandboxes hourly"
    )

    master = commands.add_parser(
        "import-master-data", help="create or update a tenant's suppliers and purchase orders"
    )
    master.add_argument("--tenant", required=True, help="an existing tenant name")
    master.add_argument("--suppliers", required=True, type=Path, help="suppliers JSON file")
    master.add_argument(
        "--purchase-orders", required=True, type=Path, help="purchase orders JSON file"
    )

    args = parser.parse_args(argv)
    try:
        if args.command == "create-admin":
            new_password = _read_password(from_stdin=args.stdin)
            return asyncio.run(_create_admin(args.email, args.tenant, new_password))
        if args.command == "create-user":
            return asyncio.run(_create_user(args.email, Role(args.role), args.tenant))
        if args.command == "set-password":
            new_password = _read_password(from_stdin=args.stdin)
            return asyncio.run(_set_password(args.email, new_password))
        if args.command == "seed-demo":
            return asyncio.run(_seed_demo(reset=args.reset))
        if args.command == "cleanup-orphans":
            if args.older_than_minutes < 1:
                parser.error("--older-than-minutes must be at least 1")
            grace = timedelta(minutes=args.older_than_minutes)
            return asyncio.run(_cleanup_orphans(grace, dry_run=args.dry_run))
        if args.command == "cleanup-sandboxes":
            return asyncio.run(_cleanup_sandboxes())
        if args.command == "import-master-data":
            return asyncio.run(
                _import_master_data(args.tenant, args.suppliers, args.purchase_orders)
            )
        if args.command == "worker":
            asyncio.run(run_worker(get_settings()))
            return 0
    except StorageError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except (UserExistsError, MasterDataError, UnknownUserError, SeedError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    parser.error(f"unknown command {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
