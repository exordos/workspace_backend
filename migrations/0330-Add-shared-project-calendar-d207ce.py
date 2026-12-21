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
        self._depends = ["0329-Order-member-call-link-admissions-bd42d1.py"]

    @property
    def migration_id(self):
        return "d207ced0-29c7-4cf4-9425-538c3ea85f13"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute("""
            ALTER TABLE m_workspace_calendars
                ALTER COLUMN owner_user_uuid DROP NOT NULL,
                ADD CONSTRAINT calendar_project_key UNIQUE (project_id, uuid),
                ADD CONSTRAINT calendar_shared_internal CHECK (
                    owner_user_uuid IS NOT NULL OR
                    (external_account_uuid IS NULL AND "primary" AND NOT read_only)
                );
            CREATE UNIQUE INDEX calendar_one_shared_per_project
                ON m_workspace_calendars (project_id) WHERE owner_user_uuid IS NULL;

            -- The event owner is its author, including on a project calendar.
            ALTER TABLE m_workspace_calendar_events
                DROP CONSTRAINT m_workspace_calendar_events_project_id_owner_user_uuid_cal_fkey,
                ADD CONSTRAINT calendar_events_project_fk
                    FOREIGN KEY (project_id, calendar_uuid)
                    REFERENCES m_workspace_calendars (project_id, uuid) ON DELETE CASCADE,
                ADD CONSTRAINT calendar_events_author_fk
                    FOREIGN KEY (owner_user_uuid)
                    REFERENCES m_workspace_users (uuid) ON DELETE CASCADE;
            CREATE OR REPLACE VIEW m_workspace_internal_calendar_events AS
                SELECT e.* FROM m_workspace_calendar_events e
                WHERE EXISTS (
                    SELECT 1 FROM m_workspace_internal_calendars c
                    WHERE c.uuid = e.calendar_uuid
                      AND (c.owner_user_uuid IS NULL OR c.owner_user_uuid = e.owner_user_uuid)
                )
                WITH CHECK OPTION;

            CREATE FUNCTION workspace_ensure_shared_calendar(project uuid) RETURNS void
            LANGUAGE sql AS $$
                INSERT INTO m_workspace_calendars (uuid, project_id, name, "primary")
                SELECT gen_random_uuid(), project, 'Общий календарь', TRUE
                WHERE NOT EXISTS (
                    SELECT 1 FROM m_workspace_calendars
                    WHERE project_id = project AND owner_user_uuid IS NULL
                )
                ON CONFLICT (project_id) WHERE owner_user_uuid IS NULL DO NOTHING
            $$;
            SELECT workspace_ensure_shared_calendar(project_id)
            FROM (
                SELECT project_id FROM messenger_project_users
                UNION SELECT project_id FROM m_workspace_calendars
            ) projects WHERE project_id IS NOT NULL;
        """)

    def downgrade(self, session):
        session.execute("""
            -- Restore the personal-only foreign key before removing empty
            -- project calendars. Any shared events make the downgrade fail.
            ALTER TABLE m_workspace_calendar_events
                ADD CONSTRAINT m_workspace_calendar_events_project_id_owner_user_uuid_cal_fkey
                    FOREIGN KEY (project_id, owner_user_uuid, calendar_uuid)
                    REFERENCES m_workspace_calendars (project_id, owner_user_uuid, uuid)
                    ON DELETE CASCADE,
                DROP CONSTRAINT calendar_events_project_fk,
                DROP CONSTRAINT calendar_events_author_fk;
            CREATE OR REPLACE VIEW m_workspace_internal_calendar_events AS
                SELECT e.* FROM m_workspace_calendar_events e
                WHERE EXISTS (
                    SELECT 1 FROM m_workspace_internal_calendars c
                    WHERE c.uuid = e.calendar_uuid
                )
                WITH CHECK OPTION;
            DROP FUNCTION workspace_ensure_shared_calendar(uuid);
            DELETE FROM m_workspace_calendars WHERE owner_user_uuid IS NULL;
            DROP INDEX calendar_one_shared_per_project;
            ALTER TABLE m_workspace_calendars
                DROP CONSTRAINT calendar_shared_internal,
                DROP CONSTRAINT calendar_project_key,
                ALTER COLUMN owner_user_uuid SET NOT NULL;
        """)


migration_step = MigrationStep()
