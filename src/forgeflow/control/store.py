"""PostgreSQL control-store boundary. External calls never run in a transaction."""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import psycopg
from psycopg.rows import dict_row

_PACKAGED_MIGRATIONS = Path(__file__).resolve().parents[1] / "_migrations" / "control"
DEFAULT_MIGRATIONS = (_PACKAGED_MIGRATIONS if _PACKAGED_MIGRATIONS.is_dir()
                      else Path(__file__).resolve().parents[3] / "migrations" / "control")


class ControlStore:
    def __init__(self, database_url: str, migrations_dir: str | Path | None = None,
                 connection: psycopg.Connection | None = None) -> None:
        self.database_url = database_url
        selected = migrations_dir or os.environ.get("FORGEFLOW_CONTROL_MIGRATIONS")
        self.migrations_dir = Path(selected) if selected else DEFAULT_MIGRATIONS
        self.connection = connection or psycopg.connect(
            database_url, autocommit=False, row_factory=dict_row, connect_timeout=5)

    def close(self) -> None:
        self.connection.close()

    @contextmanager
    def ticket_command(self, tenant_id: str, ticket_id: str) -> Iterator[None]:
        """Serialize cross-store commands while keeping ERP I/O outside SQL transactions."""
        key = f"ticket:{tenant_id}:{ticket_id}"
        with self.transaction() as cursor:
            cursor.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (key,))
        try:
            yield
        finally:
            with self.transaction() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (key,))

    @contextmanager
    def transaction(self) -> Iterator[psycopg.Cursor]:
        # Store calls are external boundaries. A caller may have left an
        # implicit read transaction open; commit it before opening the write
        # block, otherwise psycopg creates a savepoint and close rolls it back.
        if self.connection.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
            self.connection.commit()
        with self.connection.transaction():
            with self.connection.cursor() as cursor:
                yield cursor

    def migrate(self) -> list[int]:
        paths = sorted(self.migrations_dir.glob("*.sql"))
        if not paths or not any(path.name == "001_control.sql" for path in paths):
            # A wheel without SQL used to silently create only the migration
            # marker table. Never report success for an uninitialized database.
            raise RuntimeError("control_migrations_missing")
        applied: list[int] = []
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS control_schema_migrations "
            "(version integer PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
        done = {row["version"] for row in self.connection.execute(
            "SELECT version FROM control_schema_migrations").fetchall()}
        for path in paths:
            version = int(path.stem.split("_", 1)[0])
            if version in done:
                continue
            with self.connection.transaction():
                self.connection.execute(path.read_text(encoding="utf-8"))
                self.connection.execute(
                    "INSERT INTO control_schema_migrations(version) VALUES (%s)", (version,))
            applied.append(version)
        # The migration table check above opens an implicit transaction. Commit
        # it here; otherwise a later close would roll back the DDL.
        self.connection.commit()
        return applied

    def seed_tenant(self, tenant_id: str, display_name: str, policy_version: int = 1,
                    principals: tuple[tuple[str, str, str], ...] = ()) -> None:
        with self.connection.transaction():
            self.connection.execute(
                "INSERT INTO control_tenants(id, display_name, policy_version) VALUES (%s, %s, %s) "
                "ON CONFLICT (id) DO UPDATE SET display_name=EXCLUDED.display_name, "
                "policy_version=EXCLUDED.policy_version",
                (tenant_id, display_name, policy_version))
            for principal_id, name, role in principals:
                # (tenant_id, id) is the principal key; the same id in another
                # tenant is a different membership, never a silent rebind.
                self.connection.execute(
                    "INSERT INTO control_principals(id, tenant_id, display_name, role) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT (tenant_id, id) DO UPDATE SET "
                    "display_name=EXCLUDED.display_name, role=EXCLUDED.role",
                    (principal_id, tenant_id, name, role))
