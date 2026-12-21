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
        self._depends = ["0331-Add-calendar-event-participants-44756f.py"]

    @property
    def migration_id(self):
        return "3e8f6b08-c6b1-43ec-9871-ff89ffcb9d7e"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute("""
            CREATE UNIQUE INDEX calendar_one_personal_per_user
                ON m_workspace_calendars (project_id,owner_user_uuid)
                WHERE owner_user_uuid IS NOT NULL AND "primary"
                    AND NOT read_only AND external_account_uuid IS NULL;

            CREATE FUNCTION workspace_ensure_personal_calendars(
                project uuid, people uuid[]
            ) RETURNS void LANGUAGE sql AS $$
                INSERT INTO m_workspace_calendars
                    (uuid, project_id, owner_user_uuid, name, "primary")
                SELECT gen_random_uuid(), project, u.uuid, 'Личный календарь', TRUE
                FROM m_workspace_users u
                WHERE u.uuid = ANY(people) AND NOT EXISTS (
                    SELECT 1 FROM m_workspace_calendars c
                    WHERE c.project_id = project AND c.owner_user_uuid = u.uuid
                      AND c."primary" AND NOT c.read_only
                      AND c.external_account_uuid IS NULL
                )
                ORDER BY u.uuid
                ON CONFLICT DO NOTHING
            $$;

            SELECT workspace_ensure_personal_calendars(project_id, array_agg(user_uuid))
            FROM (
                SELECT project_id, user_uuid FROM messenger_project_users
                UNION SELECT project_id, owner_user_uuid FROM m_workspace_internal_calendar_events
                UNION SELECT project_id, unnest(participant_uuids) FROM m_workspace_internal_calendar_events
            ) users WHERE project_id IS NOT NULL GROUP BY project_id;

            -- Preserve meetings created during the shared-calendar preview.
            UPDATE m_workspace_calendar_events e SET calendar_uuid = p.uuid
            FROM m_workspace_calendars c, m_workspace_internal_calendars p
            WHERE e.calendar_uuid = c.uuid AND c.owner_user_uuid IS NULL
              AND p.project_id = e.project_id AND p.owner_user_uuid = e.owner_user_uuid
              AND p."primary" AND NOT p.read_only;

            ALTER TABLE m_workspace_calendar_events
                ADD COLUMN participants_can_edit boolean NOT NULL DEFAULT FALSE;
            CREATE OR REPLACE VIEW m_workspace_internal_calendar_events AS
                SELECT e.* FROM m_workspace_calendar_events e
                WHERE EXISTS (
                    SELECT 1 FROM m_workspace_internal_calendars c
                    WHERE c.uuid = e.calendar_uuid AND c.owner_user_uuid = e.owner_user_uuid
                ) WITH CHECK OPTION;

            -- One canonical event. Project it into the viewer's calendar
            -- before Restalchemy applies filters and pagination.
            CREATE VIEW m_workspace_calendar_agenda AS
                SELECT e.*, e.owner_user_uuid AS viewer_uuid
                FROM m_workspace_internal_calendar_events e
                UNION ALL
                SELECT e.uuid, e.project_id, e.owner_user_uuid, c.uuid, e.payload,
                       e.starts_at, e.ends_at, e.created_at, e.updated_at,
                       e.participant_uuids, e.participants_can_edit, c.owner_user_uuid
                FROM m_workspace_internal_calendar_events e
                JOIN m_workspace_internal_calendars c ON c.project_id = e.project_id
                   AND c."primary" AND NOT c.read_only
                   AND c.owner_user_uuid <> e.owner_user_uuid
                   AND e.participant_uuids @> ARRAY[c.owner_user_uuid];
        """)

    def downgrade(self, session):
        session.execute("""
            DROP VIEW m_workspace_calendar_agenda;
            DROP VIEW m_workspace_internal_calendar_events;
            ALTER TABLE m_workspace_calendar_events DROP COLUMN participants_can_edit;
            CREATE VIEW m_workspace_internal_calendar_events AS
                SELECT e.* FROM m_workspace_calendar_events e
                WHERE EXISTS (
                    SELECT 1 FROM m_workspace_internal_calendars c
                    WHERE c.uuid = e.calendar_uuid
                      AND (c.owner_user_uuid IS NULL OR c.owner_user_uuid = e.owner_user_uuid)
                ) WITH CHECK OPTION;
            DROP FUNCTION workspace_ensure_personal_calendars(uuid, uuid[]);
            DROP INDEX calendar_one_personal_per_user;
        """)


migration_step = MigrationStep()
