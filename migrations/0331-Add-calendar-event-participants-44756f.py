# Copyright 2016 Eugene Frolov <eugene@frolov.net.ru>
#
# All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

from restalchemy.storage.sql import migrations


class MigrationStep(migrations.AbstractMigrationStep):
    def __init__(self):
        self._depends = ["0330-Add-shared-project-calendar-d207ce.py"]

    @property
    def migration_id(self):
        return "44756f03-ef14-4683-8ec8-b612bb98366d"

    @property
    def is_manual(self):
        return False

    _events = """
        SELECT e.* FROM m_workspace_calendar_events e
        WHERE EXISTS (
            SELECT 1 FROM m_workspace_internal_calendars c
            WHERE c.uuid = e.calendar_uuid
              AND (c.owner_user_uuid IS NULL OR c.owner_user_uuid = e.owner_user_uuid)
        )
        WITH CHECK OPTION
    """

    def upgrade(self, session):
        session.execute(f"""
            ALTER TABLE m_workspace_calendar_events
                ADD COLUMN participant_uuids uuid[] NOT NULL DEFAULT '{{}}';
            CREATE INDEX calendar_event_participants_idx
                ON m_workspace_calendar_events USING gin (participant_uuids);
            CREATE OR REPLACE VIEW m_workspace_internal_calendar_events AS {self._events};
        """)
        # A replay can include old project-wide notifications and invitations
        # that have since been revoked. Keep only the deletion marker in that case.
        session.execute("""
            CREATE FUNCTION workspace_can_read_meeting_change(
                project uuid, recipient uuid, snapshot jsonb
            ) RETURNS boolean LANGUAGE sql STABLE AS $$
                SELECT snapshot->>'owner_user_uuid' = recipient::text
                    OR (snapshot - 'uuid' - 'calendar_uuid') = '{}'::jsonb
                    OR (snapshot->'participant_uuids' ? recipient::text AND EXISTS (
                        SELECT 1 FROM m_workspace_calendar_events e
                        WHERE e.project_id = project
                          AND e.uuid = (snapshot->>'uuid')::uuid
                          AND e.owner_user_uuid::text = snapshot->>'owner_user_uuid'
                          AND recipient = ANY(e.participant_uuids)
                    ))
            $$;
            CREATE VIEW m_workspace_authorized_events AS
                SELECT * FROM m_workspace_supported_visible_events
                WHERE object_type <> 'calendar_event'
                   OR workspace_can_read_meeting_change(
                        project_id, user_uuid, payload->'snapshot'
                   );
        """)

    def downgrade(self, session):
        session.execute(f"""
            DROP VIEW m_workspace_authorized_events;
            DROP FUNCTION workspace_can_read_meeting_change(uuid, uuid, jsonb);
            DROP VIEW m_workspace_internal_calendar_events;
            ALTER TABLE m_workspace_calendar_events DROP COLUMN participant_uuids;
            CREATE VIEW m_workspace_internal_calendar_events AS {self._events};
        """)


migration_step = MigrationStep()
