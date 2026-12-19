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
    # Apply the same predicate before LIMIT in the direct, deferred and filtered
    # cursor readers. Keep the original rows and epoch numbers for retention.
    _SUPPORTED_EVENT = """
        CASE
            WHEN object_type = 'external_account' THEN
                COALESCE(payload->'snapshot'->>'provider', '')
                    !~* '^[[:space:]]*(caldav|calendar)[[:space:]]*$'
            WHEN object_type IN ('calendar', 'calendar_event') THEN
                payload->'snapshot'->>'external_account_uuid' IS NULL
                AND COALESCE((
                    SELECT c.external_account_uuid IS NULL AND NOT EXISTS (
                        SELECT 1 FROM groupware_calendar_bindings b
                        WHERE b.calendar_uuid = c.uuid
                    )
                    FROM m_workspace_calendars c
                    WHERE c.project_id = event.project_id
                      AND c.created_at <= event.created_at
                      AND c.uuid = CASE WHEN event.object_type = 'calendar'
                          THEN (event.payload->>'uuid')::uuid
                          ELSE (event.payload->'snapshot'->>'calendar_uuid')::uuid
                      END
                ), event.payload->'_internal_calendar' = 'true'::jsonb)
            ELSE TRUE
        END
    """

    def __init__(self):
        self._depends = [
            "0320-Retire-Zulip-synchronization-and-keep-native-history-2a4a37.py"
        ]

    @property
    def migration_id(self):
        return "085fd3a8-2b7d-4128-b325-0f4de95157de"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        # Updatable views keep legacy data out of both point reads and pagination.
        session.execute(f"""
            CREATE VIEW m_workspace_internal_calendars AS
                SELECT uuid, project_id, owner_user_uuid, name, "primary",
                       read_only, created_at, updated_at
                FROM m_workspace_calendars c
                WHERE external_account_uuid IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM groupware_calendar_bindings b
                      WHERE b.calendar_uuid = c.uuid
                  )
                WITH CHECK OPTION;

            CREATE VIEW m_workspace_internal_calendar_events AS
                SELECT e.* FROM m_workspace_calendar_events e
                WHERE EXISTS (
                    SELECT 1 FROM m_workspace_internal_calendars c
                    WHERE c.uuid = e.calendar_uuid
                )
                WITH CHECK OPTION;

            CREATE VIEW m_workspace_supported_external_accounts AS
                SELECT * FROM m_external_accounts_v2
                WHERE provider !~* '^[[:space:]]*(caldav|calendar)[[:space:]]*$'
                WITH CHECK OPTION;

            CREATE VIEW m_workspace_supported_direct_events AS
                SELECT * FROM m_workspace_events event WHERE {self._SUPPORTED_EVENT};
            CREATE VIEW m_workspace_supported_broadcast_events AS
                SELECT * FROM m_workspace_broadcast_message_events_v1 event
                WHERE {self._SUPPORTED_EVENT};
            CREATE VIEW m_workspace_supported_visible_events AS
                SELECT * FROM m_workspace_visible_events event WHERE {self._SUPPORTED_EVENT};
        """)

    def downgrade(self, session):
        session.execute("""
            DROP VIEW m_workspace_supported_visible_events;
            DROP VIEW m_workspace_supported_broadcast_events;
            DROP VIEW m_workspace_supported_direct_events;
            DROP VIEW m_workspace_supported_external_accounts;
            DROP VIEW m_workspace_internal_calendar_events;
            DROP VIEW m_workspace_internal_calendars;
        """)


migration_step = MigrationStep()
