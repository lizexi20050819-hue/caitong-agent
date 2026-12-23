"""Run with python -m scripts.migrate_sessions <path> after alembic upgrade head."""
import argparse
from pathlib import Path
import sqlite3

import sqlalchemy as sa
from backend.app.db import Base, Conversation, LegacyImport, session
from backend.app.services.session_store import import_legacy


def migrate(path):
    uri = path.resolve(strict=True).as_uri() + "?mode=ro"
    source = sa.create_engine("sqlite://", creator=lambda: sqlite3.connect(uri, uri=True))
    try:
        with source.connect() as conn, session() as db, db.begin():
            if sa.inspect(conn).has_table("conversations"):
                if db.bind.dialect.name != "postgresql":
                    raise ValueError("Normalized SQLite import requires PostgreSQL")
                # Copy accounts and conversations as one snapshot, never merge two live stores.
                marker = "__sqlite_snapshot_v1__"
                if db.get(LegacyImport, marker):
                    return 0
                if any(db.scalar(sa.select(sa.func.count()).select_from(t))
                       for t in Base.metadata.sorted_tables):
                    raise ValueError("Destination must be empty for a full SQLite snapshot")
                conn.exec_driver_sql("BEGIN")
                tables = set(sa.inspect(conn).get_table_names())
                added = {"jobs", "run_events", "llm_calls"}
                for table in Base.metadata.sorted_tables:
                    if table.name == "llm_billing" and table.name not in tables:
                        continue
                    if table.name in added and tables.isdisjoint(added):
                        continue  # Phase 1 snapshot
                    for rows in conn.execute(sa.select(table)).mappings().partitions(500):
                        db.execute(table.insert(), [dict(row) for row in rows])
                db.execute(sa.text("SELECT setval(pg_get_serial_sequence('llm_calls','id'), "
                                   "COALESCE(MAX(id), 1), MAX(id) IS NOT NULL) FROM llm_calls"))
                db.add(LegacyImport(id=marker))
                return db.scalar(sa.select(sa.func.count()).select_from(Conversation))
            return import_legacy(db, conn)
    finally:
        source.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    print("Imported conversations:", migrate(parser.parse_args().source))
