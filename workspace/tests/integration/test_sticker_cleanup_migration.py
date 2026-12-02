"""Integration coverage for the durable sticker cleanup queue migration."""

import uuid as sys_uuid

import psycopg
import pytest
from restalchemy.storage.sql import migrations as ra_migrations

from workspace.tests.integration import conftest


MIGRATION_FILE = "0314-Add-sticker-storage-cleanup-queue-133bce.py"
MIGRATION_ID = "133bce49-a763-4a3c-ae29-14b4e01c9c2a"


@pytest.fixture
def _sticker_cleanup_migration(_database):
    with conftest.isolated_migration_database(MIGRATION_FILE) as url:
        engine = ra_migrations.MigrationEngine(
            migrations_path=str(conftest.MIGRATIONS_DIR)
        )
        with psycopg.connect(url, autocommit=True) as db:
            yield engine, db


def test_cleanup_migration_grants_and_guarded_round_trip(_sticker_cleanup_migration):
    engine, db = _sticker_cleanup_migration
    sticker_uuid = sys_uuid.uuid4()
    grants = db.execute(
        """
        SELECT privilege_type
        FROM information_schema.role_table_grants
        WHERE table_name = 'messenger_sticker_cleanup_tasks'
          AND grantee = 'workspace'
        ORDER BY privilege_type
        """
    ).fetchall()
    expected_grants = {("DELETE",), ("INSERT",), ("SELECT",), ("UPDATE",)}
    # CI runs migrations as the runtime role, which also owns the table there.
    if db.execute("SELECT current_user").fetchone() == ("workspace",):
        assert expected_grants <= set(grants)
    else:
        assert set(grants) == expected_grants
    assert (
        db.execute(
            """
            SELECT privilege_type
            FROM information_schema.table_privileges
            WHERE table_name = 'messenger_sticker_cleanup_tasks'
              AND grantee = 'PUBLIC'
            """
        ).fetchall()
        == []
    )

    db.execute(
        """
        INSERT INTO messenger_sticker_cleanup_tasks (
            sticker_uuid, storage_object_id, size_bytes, sha256
        ) VALUES (%s, %s, %s, %s)
        """,
        (sticker_uuid, f"stickers/{sticker_uuid}/media.png", 1, "a" * 64),
    )
    with pytest.raises(RuntimeError, match="must complete"):
        engine.rollback_migration(MIGRATION_FILE)

    assert db.execute(
        "SELECT to_regclass('messenger_sticker_cleanup_tasks')"
    ).fetchone() == ("messenger_sticker_cleanup_tasks",)
    assert db.execute(
        "SELECT applied FROM ra_migrations WHERE uuid = %s",
        (MIGRATION_ID,),
    ).fetchone() == (True,)

    db.execute(
        """
        UPDATE messenger_sticker_cleanup_tasks
        SET status = 'completed'
        WHERE sticker_uuid = %s
        """,
        (sticker_uuid,),
    )
    engine.rollback_migration(MIGRATION_FILE)

    assert db.execute(
        "SELECT to_regclass('messenger_sticker_cleanup_tasks')"
    ).fetchone() == (None,)
    assert db.execute(
        "SELECT applied FROM ra_migrations WHERE uuid = %s",
        (MIGRATION_ID,),
    ).fetchone() == (False,)
