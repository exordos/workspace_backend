# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import importlib.util
import uuid

import pytest

from workspace.tests.integration import conftest

# Both tests rebuild historical tables. Keep later calendar constraints intact.
pytestmark = pytest.mark.isolated_schema("0321")


def _load_migration(pattern):
    path = next(conftest.MIGRATIONS_DIR.glob(pattern))
    spec = importlib.util.spec_from_file_location("mail_api_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration.migration_step


def test_mail_schema_migration_round_trip(db):
    migration = _load_migration("0309-Add-canonical-Mail-API-*.py")
    successor = _load_migration("0310-Add-personal-Calendar-*.py")
    groupware = _load_migration("0311-Store-groupware-credentials-*.py")
    omitted_attachments = _load_migration("0312-Track-omitted-mail-attachments-*.py")
    internal = _load_migration("0321-Expose-only-internal-*.py")
    internal.downgrade(db)
    omitted_attachments.downgrade(db)
    groupware.downgrade(db)
    successor.downgrade(db)
    migration.downgrade(db)
    try:
        assert db.execute(
            """
            SELECT to_regclass('m_mail_folders'),
                   to_regclass('m_mail_messages'),
                   to_regclass('mail_outgoing_intents'),
                   to_regclass('groupware_mailbox_progress'),
                   to_regclass('groupware_calendar_event_bindings')
            """
        ).fetchone() == (None, None, None, None, None)
        constraint = db.execute(
            """
            SELECT pg_get_constraintdef(oid)
            FROM pg_constraint
            WHERE conname = 'm_workspace_events_object_type_check'
            """
        ).fetchone()[0]
        assert "mail_folder" not in constraint
        assert "mail_message" not in constraint
        assert db.execute(
            "SELECT to_regprocedure('mail_outgoing_wakeup()')"
        ).fetchone() == (None,)
    finally:
        migration.upgrade(db)
        successor.upgrade(db)
        groupware.upgrade(db)
        omitted_attachments.upgrade(db)
        internal.upgrade(db)

    assert db.execute(
        """
        SELECT to_regclass('m_mail_folders'),
               to_regclass('m_mail_messages'),
               to_regclass('mail_outgoing_intents')
        """
    ).fetchone() == (
        "m_mail_folders",
        "m_mail_messages",
        "mail_outgoing_intents",
    )
    constraint = db.execute(
        """
        SELECT pg_get_constraintdef(oid)
        FROM pg_constraint
        WHERE conname = 'm_workspace_events_object_type_check'
        """
    ).fetchone()[0]
    assert "mail_folder" in constraint
    assert "mail_message" in constraint
    assert "calendar_event" in constraint
    assert db.execute(
        "SELECT to_regclass('m_workspace_calendars'), to_regclass('m_workspace_calendar_events')"
    ).fetchone() == ("m_workspace_calendars", "m_workspace_calendar_events")
    assert db.execute(
        "SELECT to_regprocedure('mail_outgoing_wakeup()')"
    ).fetchone() == ("mail_outgoing_wakeup()",)
    assert db.execute(
        """
        SELECT column_default, is_nullable
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'm_mail_messages'
          AND column_name = 'attachments_not_loaded'
        """
    ).fetchone() == ("false", "NO")


def test_remove_only_legacy_caldav_calendars(db):
    migration = _load_migration("0322-Remove-legacy-CalDAV-*.py")
    owner, project, caldav, other = (uuid.uuid4() for _ in range(4))
    conftest.seed_workspace_user(db, owner, "cassi-calendar")
    db.execute(
        """INSERT INTO m_external_accounts_v2
            (uuid, project_id, owner_user_uuid, provider, settings)
            VALUES (%s, %s, %s, ' CalDAV ', '{}'), (%s, %s, %s, 'google', '{}')""",
        (caldav, project, owner, other, project, owner),
    )
    db.execute(
        """INSERT INTO groupware_account_credentials
            (external_account_uuid, service, encrypted_password)
            VALUES (%s, 'calendar', %s)""",
        (caldav, b"preserved"),
    )
    for name, account in (
        ("Internal", None),
        ("Other", other),
        ("Linked", caldav),
        ("Bound", caldav),
        ("Detached", None),
    ):
        calendar, event = uuid.uuid4(), uuid.uuid4()
        db.execute(
            """INSERT INTO m_workspace_calendars
                (uuid, project_id, owner_user_uuid, name, external_account_uuid)
                VALUES (%s, %s, %s, %s, %s)""",
            (calendar, project, owner, name, account),
        )
        db.execute(
            """INSERT INTO m_workspace_calendar_events
                (uuid, project_id, owner_user_uuid, calendar_uuid, payload, starts_at, ends_at)
                VALUES (%s, %s, %s, %s, jsonb_build_object('title', %s::text),
                        now(), now() + interval '1 hour')""",
            (event, project, owner, calendar, name),
        )
        if name in ("Bound", "Detached"):
            db.execute(
                """INSERT INTO groupware_calendar_bindings (calendar_uuid, remote_path)
                    VALUES (%s, '/old/')""",
                (calendar,),
            )
            db.execute(
                """INSERT INTO groupware_calendar_event_bindings
                    (event_uuid, calendar_uuid, remote_path, etag, data)
                    VALUES (%s, %s, '/old/event.ics', 'etag', 'data')""",
                (event, calendar),
            )

    migration.upgrade(db)
    migration.downgrade(db)
    assert db.execute(
        "SELECT name FROM m_workspace_calendars ORDER BY name"
    ).fetchall() == [("Internal",), ("Other",)]
    assert db.execute(
        "SELECT payload->>'title' FROM m_workspace_calendar_events ORDER BY 1"
    ).fetchall() == [("Internal",), ("Other",)]
    assert db.execute("SELECT * FROM groupware_calendar_bindings").fetchall() == []
    assert (
        db.execute("SELECT * FROM groupware_calendar_event_bindings").fetchall() == []
    )
    assert db.execute(
        "SELECT encrypted_password FROM groupware_account_credentials WHERE external_account_uuid=%s",
        (caldav,),
    ).fetchone() == (b"preserved",)
