from __future__ import annotations

import logging
import time as _time
from datetime import date, datetime, time
from typing import Any

import certifi
from pymongo import MongoClient
from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

from app.core.config import get_settings

logger = logging.getLogger("app.mongo")
_mongo_client: MongoClient | None = None

# Mirroring stays off until the startup sync has actually loaded Atlas into the
# local SQLite cache. Otherwise a fresh (empty) SQLite on a new Render instance
# would hand out ids starting at 1 again and upsert them over existing Atlas
# documents with the same id -- silently destroying real data.
_mirroring_enabled = False

SYNC_ATTEMPTS = 3
SYNC_RETRY_DELAY_SECONDS = 5


def get_mongo_client() -> MongoClient | None:
    global _mongo_client
    if _mongo_client is None:
        settings = get_settings()
        if not settings.MONGODB_URL:
            logger.warning("MONGODB_URL is not set in environment or .env")
            return None
        # certifi's CA bundle: slim/managed Python images don't always ship the
        # system roots Atlas's certificate chains up to.
        _mongo_client = MongoClient(
            settings.MONGODB_URL,
            tlsCAFile=certifi.where(),
            serverSelectionTimeoutMS=10000,
            connectTimeoutMS=10000,
            socketTimeoutMS=20000,
        )
    return _mongo_client


def get_mongo_db():
    settings = get_settings()
    client = get_mongo_client()
    if client is None:
        return None
    return client[settings.MONGODB_DB_NAME]


def _serialize_val(val: Any) -> Any:
    if isinstance(val, (datetime, date, time)):
        return val.isoformat()
    return val


def _deserialize_row(row_dict: dict[str, Any], table) -> dict[str, Any]:
    cleaned = {}
    for col in table.columns:
        col_name = col.name
        if col_name in row_dict:
            val = row_dict[col_name]
            # Convert ISO string to time or date if needed by SQLite
            if val is not None:
                python_type = getattr(col.type, "python_type", None)
                if python_type is time and isinstance(val, str):
                    try:
                        val = time.fromisoformat(val)
                    except Exception:
                        pass
                elif python_type is date and isinstance(val, str):
                    try:
                        val = date.fromisoformat(val)
                    except Exception:
                        pass
                elif python_type is datetime and isinstance(val, str):
                    try:
                        val = datetime.fromisoformat(val)
                    except Exception:
                        pass
            cleaned[col_name] = val
    return cleaned


def sync_from_mongo(engine) -> None:
    """Restores local database cache from MongoDB Atlas on startup, retrying a
    few times for transient network errors. Only a successful sync turns
    write-mirroring on (see _mirroring_enabled)."""
    global _mirroring_enabled
    from app.db.base import Base
    Base.metadata.create_all(bind=engine)

    if get_mongo_db() is None:
        logger.info("MONGODB_URL not provided; skipping initial MongoDB sync.")
        return

    for attempt in range(1, SYNC_ATTEMPTS + 1):
        try:
            _load_from_mongo(engine)
            _mirroring_enabled = True
            return
        except Exception as exc:
            logger.warning(f"MongoDB Atlas sync attempt {attempt}/{SYNC_ATTEMPTS} failed: {exc}")
            if attempt < SYNC_ATTEMPTS:
                _time.sleep(SYNC_RETRY_DELAY_SECONDS)

    logger.error(
        "Could not sync from MongoDB Atlas -- running on the local SQLite cache only, and "
        "write-mirroring to Atlas is DISABLED for this process so it can't overwrite real data. "
        "If the error is an SSL handshake / TLSV1_ALERT_INTERNAL_ERROR, Atlas is rejecting this "
        "server's IP: add it (or 0.0.0.0/0) under Atlas -> Network Access."
    )


def _load_from_mongo(engine) -> None:
    from app.db.base import Base

    db = get_mongo_db()
    db.command("ping")
    logger.info("Connected to MongoDB Atlas successfully.")

    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            col_name = table.name
            if col_name.startswith("sqlite_") or col_name.startswith("alembic_"):
                continue
            
            collection = db[col_name]
            cursor = collection.find({})
            docs = list(cursor)
            if not docs:
                continue

            # Clear local table and populate from MongoDB
            conn.execute(table.delete())
            rows = []
            for doc in docs:
                doc.pop("_id", None)
                cleaned = _deserialize_row(doc, table)
                if cleaned:
                    rows.append(cleaned)
            
            if rows:
                conn.execute(table.insert(), rows)
                logger.info(f"Loaded {len(rows)} records from MongoDB into '{col_name}'")

    logger.info("Database cache populated from MongoDB Atlas.")


def setup_mongo_mirroring(session_factory) -> None:
    """Attaches SQLAlchemy event listener to mirror all mutations to MongoDB Atlas."""

    @event.listens_for(session_factory, "after_flush")
    def after_flush_sync(session: Session, flush_context) -> None:
        if not _mirroring_enabled:
            return
        try:
            db = get_mongo_db()
        except Exception as e:
            logger.error(f"Failed to connect to MongoDB in after_flush: {e}")
            return
        if db is None:
            return

        # Handle Inserts and Updates
        for obj in list(session.new) + list(session.dirty):
            table = getattr(obj, "__tablename__", None)
            if not table:
                continue

            try:
                mapper = inspect(obj)
                data = {}
                # Columns only: mapper.attrs also yields relationships, whose ORM
                # objects BSON can't encode (the whole write would be dropped).
                for col in mapper.mapper.column_attrs:
                    val = getattr(obj, col.key, None)
                    data[col.key] = _serialize_val(val)

                # Primary key identifier
                pk_val = getattr(obj, "id", None)
                if pk_val is not None:
                    db[table].replace_one({"id": pk_val}, data, upsert=True)
                else:
                    # Table without id column (e.g. association tables)
                    db[table].insert_one(data)
            except Exception as e:
                logger.error(f"Failed to mirror write to MongoDB for table '{table}': {e}")

        # Handle Deletes
        for obj in list(session.deleted):
            table = getattr(obj, "__tablename__", None)
            if not table:
                continue

            try:
                pk_val = getattr(obj, "id", None)
                if pk_val is not None:
                    db[table].delete_one({"id": pk_val})
            except Exception as e:
                logger.error(f"Failed to mirror delete to MongoDB for table '{table}': {e}")
