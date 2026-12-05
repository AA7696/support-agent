"""Reset the store to its seed state: `uv run store-reset`.

1. Create the `store` database if it doesn't exist yet.
2. In one transaction: drop every store table, create them again, insert the seed data.
   If anything fails, Postgres rolls the whole thing back and the old data stays.
"""

from sqlalchemy import create_engine, func, make_url, select, text
from sqlalchemy.orm import Session

from store_api.config import settings
from store_api.db import engine
from store_api.models import Base, Customer, Order, Payment, PaymentKind, Product, Shipment
from store_api.seed import seed


def ensure_database() -> None:
    """Create the store's database on the Postgres server if it is missing.

    You can't connect to a database that doesn't exist, so this connects to the
    built-in `postgres` database instead. CREATE DATABASE can't run inside a
    transaction, hence AUTOCOMMIT.
    """
    url = make_url(settings.store_database_url)
    if not url.database:
        raise SystemExit("STORE_DATABASE_URL must name a database, e.g. .../store")
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            exists = conn.scalar(
                text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": url.database}
            )
            if not exists:
                # A database name can't be a query parameter, so quote it safely instead.
                quoted = conn.dialect.identifier_preparer.quote(url.database)
                conn.execute(text(f"CREATE DATABASE {quoted}"))
                print(f"Created database {url.database!r}")
    finally:
        admin.dispose()


def reset() -> None:
    ensure_database()
    # engine.begin() opens one transaction and commits at the end of the block,
    # or rolls back on any error. Postgres can undo table drops and creates too.
    with engine.begin() as conn:
        Base.metadata.drop_all(conn)
        Base.metadata.create_all(conn)
        with Session(bind=conn) as session:
            seed(session)
            session.flush()  # send the INSERTs now, inside this transaction


def summary() -> str:
    with Session(engine) as s:

        def count(model: type[Base]) -> int:
            return s.scalar(select(func.count()).select_from(model)) or 0

        refunds = s.scalar(
            select(func.count()).select_from(Payment).where(Payment.kind == PaymentKind.REFUND)
        )
        return (
            f"{count(Product)} products, {count(Customer)} customers, {count(Order)} orders, "
            f"{count(Payment)} payments ({refunds} refunds), {count(Shipment)} shipments"
        )


def main() -> None:
    url = make_url(settings.store_database_url)
    print(f"Resetting store database {url.database!r} on {url.host}:{url.port} ...")
    reset()
    print(f"Done: {summary()}")


if __name__ == "__main__":
    main()
