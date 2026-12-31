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


# Columns added after a table was first created. create_all() never alters an
# existing table, so add them in place (SQLite only; nullable or defaulted only).
_ADDED_COLUMNS = {
    "applications": {
        "mode": "VARCHAR(20) NOT NULL DEFAULT 'review'",
        "documents_json": "TEXT",
        "resume_requested": "BOOLEAN NOT NULL DEFAULT 0",
        "submit_approved": "BOOLEAN NOT NULL DEFAULT 0",
        "external_application_id": "VARCHAR(255)",
        "generate_cover_letter": "BOOLEAN NOT NULL DEFAULT 0",
        "generated_cover_letter_id": "INTEGER",
    },
    "candidate_documents": {
        "type": "VARCHAR(50) NOT NULL DEFAULT 'other'",
        "path": "TEXT",
        "text": "TEXT",
        "label": "VARCHAR(255)",
        "is_default": "BOOLEAN NOT NULL DEFAULT 0",
        "generated": "BOOLEAN NOT NULL DEFAULT 0",
        "application_id": "INTEGER",
    },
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
    # Keep the new semantic document columns populated for pre-existing rows.
    tables = {
        row[0] for row in conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    if "candidate_documents" in tables:
        conn.exec_driver_sql(
            "UPDATE candidate_documents SET type = document_type "
            "WHERE type IS NULL OR type = 'other'"
        )
        conn.exec_driver_sql(
            "UPDATE candidate_documents SET path = stored_filename "
            "WHERE path IS NULL"
        )
        conn.exec_driver_sql(
            "UPDATE candidate_documents SET text = extracted_text "
            "WHERE text IS NULL"
        )