# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

from restalchemy.storage.sql import migrations


class MigrationStep(migrations.AbstractMigrationStep):
    def __init__(self):
        self._depends = [
            "0317-Share-automatic-folder-item-refresh-timestamps-573199.py"
        ]

    @property
    def migration_id(self):
        return "39fdebe1-2c74-42ad-bfca-69bfd32b25d4"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute(
            "ALTER TABLE groupware_calendar_bindings ADD COLUMN last_write_at timestamptz, ADD COLUMN timezone_data text"
        )
        session.execute("""
            ALTER TABLE m_workspace_calendar_events
                ADD COLUMN series_data text,
                ADD COLUMN series_refresh_at timestamptz,
                ADD COLUMN series_uuid uuid REFERENCES m_workspace_calendar_events(uuid) ON DELETE CASCADE,
                ADD COLUMN recurrence_id text
            """)
        session.execute("""
            ALTER TABLE m_workspace_calendars
            ADD COLUMN occurrence_seed uuid NOT NULL DEFAULT gen_random_uuid()
            """)
        session.execute("""
            CREATE UNIQUE INDEX calendar_event_occurrence_uidx
            ON m_workspace_calendar_events (series_uuid, recurrence_id)
            WHERE series_uuid IS NOT NULL
            """)

        session.execute("""
            CREATE INDEX calendar_series_refresh_idx
            ON m_workspace_calendar_events (series_refresh_at)
            WHERE series_refresh_at IS NOT NULL
            """)

    def downgrade(self, session):
        session.execute(
            "LOCK TABLE m_workspace_calendar_events IN ACCESS EXCLUSIVE MODE"
        )
        local = session.execute("""
            SELECT 1 FROM m_workspace_calendar_events event
            WHERE event.series_data IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM groupware_calendar_event_bindings binding
                WHERE binding.event_uuid = event.uuid
            ) LIMIT 1
            """).fetchone()
        if local:
            raise RuntimeError(
                "Export and remove local calendar series before downgrading"
            )
        session.execute("ALTER TABLE m_workspace_calendars DROP COLUMN occurrence_seed")
        # The provider retains the original resource. The legacy schema
        # can only represent singles. Cascades remove children and bindings.
        session.execute(
            "DELETE FROM m_workspace_calendar_events WHERE series_data IS NOT NULL"
        )
        session.execute("""
            UPDATE m_workspace_calendar_events
            SET payload = payload - ARRAY['recurrence_rule', 'time_zone', 'all_day']
            WHERE payload ?| ARRAY['recurrence_rule', 'time_zone', 'all_day']
            """)
        session.execute(
            "ALTER TABLE groupware_calendar_bindings DROP COLUMN last_write_at, DROP COLUMN timezone_data"
        )
        session.execute("""
            ALTER TABLE m_workspace_calendar_events
                DROP COLUMN recurrence_id, DROP COLUMN series_uuid,
                DROP COLUMN series_refresh_at, DROP COLUMN series_data
            """)


migration_step = MigrationStep()
