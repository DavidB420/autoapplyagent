from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from .config import settings

class Base(DeclarativeBase):
    pass

engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False}
    if settings.database_url.startswith("sqlite") else {},
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

def init_db() -> None:
    from . import models  # noqa
    Base.metadata.create_all(bind=engine)
    if settings.database_url.startswith("sqlite"):
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            conn.exec_driver_sql("PRAGMA busy_timeout=5000")
            _add_missing_columns(conn)
            conn.commit()


# Columns added after the initial schema. create_all() won't add columns to an
# existing table, so add them in place (SQLite only; nullable columns only).
_ADDED_COLUMNS = {
    "jobs": {
        "source": "VARCHAR(50)",
        "source_id": "VARCHAR(255)",
        "listing_url": "TEXT",
        "posted_at": "DATETIME",
        "location_match": "VARCHAR(30)",
        "location_rank": "INTEGER",
        "distance_km": "FLOAT",
    },
}


def _add_missing_columns(conn) -> None:
    for table, columns in _ADDED_COLUMNS.items():
        existing = {row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")}
        for name, ddl in columns.items():
            if name not in existing:
                conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
