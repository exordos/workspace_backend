# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import uuid

import psycopg
from restalchemy.storage.sql import migrations

from workspace.tests.integration import conftest


_BEFORE_AVATARS = "0314-Add-sticker-storage-cleanup-queue-133bce.py"
_AVATARS = "0315-Add-stream-avatar-99bbf4.py"


def test_stream_avatar_migration_round_trips_without_changing_existing_views(_database):
    with conftest.isolated_migration_database(_BEFORE_AVATARS) as url:
        with psycopg.connect(url, autocommit=True) as db:
            owner, project = uuid.uuid4(), uuid.uuid4()
            stream_uuid = uuid.UUID(
                conftest.seed_user_stream(db, project, owner, "Test channel")
            )
            old_view = db.execute(
                "SELECT 'messenger_api_user_streams_v1'::regclass::oid"
            ).fetchone()[0]
            db.execute("""
                CREATE VIEW test_stream_reader AS
                SELECT uuid, name FROM messenger_api_user_streams_v1
                """)
            engine = migrations.MigrationEngine(
                migrations_path=str(conftest.MIGRATIONS_DIR)
            )
            engine.apply_migration(_AVATARS)
            reference = "urn:url:https://example.invalid/avatar.png"
            db.execute(
                "UPDATE messenger_streams SET avatar = %s WHERE uuid = %s",
                (reference, stream_uuid),
            )
            assert db.execute(
                "SELECT avatar FROM messenger_streams WHERE uuid = %s",
                (stream_uuid,),
            ).fetchone() == (reference,)

            engine.rollback_migration(_AVATARS)
            assert not db.execute("""
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'messenger_streams' AND column_name = 'avatar'
                """).fetchone()
            assert db.execute(
                "SELECT 'messenger_api_user_streams_v1'::regclass::oid"
            ).fetchone() == (old_view,)
            assert db.execute(
                "SELECT name FROM test_stream_reader WHERE uuid = %s", (stream_uuid,)
            ).fetchone() == ("Test channel",)

            engine.apply_migration(_AVATARS)
            assert db.execute(
                "SELECT name, avatar FROM messenger_streams WHERE uuid = %s",
                (stream_uuid,),
            ).fetchone() == ("Test channel", None)
