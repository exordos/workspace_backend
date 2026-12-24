# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import uuid

import psycopg
import pytest
from restalchemy.storage.sql import migrations

from workspace.tests.integration import conftest


def test_apns_upgrade_preserves_legacy_route_and_blocks_unsafe_downgrade(_database):
    previous = "0334-Bind-meeting-replay-to-invitation-lifetime-556baa.py"
    migration = "0335-Route-APNs-registrations-by-application-2b27e9.py"
    with conftest.isolated_migration_database(previous) as url:
        with psycopg.connect(url, autocommit=True) as db:
            owner = uuid.uuid4()
            conftest.seed_workspace_user(db, owner, "ios-owner")
            db.execute(
                """
                INSERT INTO m_workspace_push_devices
                    (uuid, project_id, user_uuid, platform, transport,
                     registration_token, encryption)
                VALUES (%s, %s, %s, 'ios', 'apns_sandbox', '01ab',
                        jsonb_build_object(
                            'kind', 'HPKE', 'key_uuid', %s::uuid,
                            'algorithm', 'HPKE-v1-BASE-X25519-HKDF-SHA256-AES-256-GCM',
                            'public_key', repeat('a', 43)))
                """,
                (uuid.uuid4(), uuid.uuid4(), owner, uuid.uuid4()),
            )
            engine = migrations.MigrationEngine(
                migrations_path=str(conftest.MIGRATIONS_DIR)
            )
            engine.apply_migration(migration)
            read = "SELECT registration_token, app_id FROM m_workspace_push_devices"
            assert db.execute(read).fetchall() == [("01ab", None)]
            engine.rollback_migration(migration)
            engine.apply_migration(migration)
            assert db.execute(read).fetchall() == [("01ab", None)]
            change = "UPDATE m_workspace_push_devices SET app_id = %s"
            with pytest.raises(psycopg.errors.CheckViolation):
                db.execute(change, ("com.example.unlisted",))
            app_id = "com.exordos.workspace.desktop"
            db.execute(change, (app_id,))
            with pytest.raises(psycopg.errors.RaiseException, match="Retire new iOS"):
                engine.rollback_migration(migration)
            assert db.execute(read).fetchall() == [("01ab", app_id)]
