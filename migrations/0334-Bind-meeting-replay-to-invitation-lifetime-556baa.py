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
        self._depends = ["0333-Calendar-participants-a52dbe.py"]

    @property
    def migration_id(self):
        return "556baac7-0b24-41c1-adb7-d45c6c994031"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        # Keep generations on the canonical row, outside the API views. A fresh
        # row or a new invitation must never restore a revoked snapshot.
        session.execute("""
            ALTER TABLE m_workspace_calendar_events
                ADD COLUMN invitation_generations jsonb NOT NULL DEFAULT '{}';
            CREATE FUNCTION workspace_refresh_invitations() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                SELECT COALESCE(jsonb_object_agg(person::text,
                    COALESCE(OLD.invitation_generations->>person::text,
                             gen_random_uuid()::text)), '{}')
                INTO NEW.invitation_generations
                FROM unnest(NEW.participant_uuids) AS person;
                RETURN NEW;
            END $$;
            CREATE TRIGGER calendar_invitations
                BEFORE INSERT OR UPDATE OF participant_uuids
                ON m_workspace_calendar_events FOR EACH ROW
                EXECUTE FUNCTION workspace_refresh_invitations();
            UPDATE m_workspace_calendar_events SET participant_uuids = participant_uuids
            WHERE cardinality(participant_uuids) > 0;
        """)
        session.execute("""
            CREATE FUNCTION workspace_can_replay_meeting(
                project uuid, recipient uuid, change_id uuid, change jsonb
            ) RETURNS boolean LANGUAGE sql STABLE AS $$
                SELECT CASE
                    WHEN snapshot->>'owner_user_uuid' = recipient::text THEN true
                    WHEN snapshot - 'uuid' - 'calendar_uuid' = '{}'::jsonb THEN true
                    -- Before invitations the owner's direct events had no owner
                    -- field. Deferred publication used a single-person audience.
                    WHEN NOT (snapshot ?| ARRAY['owner_user_uuid', 'participant_uuids'])
                    THEN EXISTS (
                        SELECT 1 FROM m_workspace_events d
                        WHERE d.uuid = change_id AND d.project_id = project
                          AND d.user_uuid = recipient
                    ) OR EXISTS (
                        SELECT 1 FROM m_workspace_broadcast_message_events_v1 b
                        WHERE b.uuid = change_id AND b.project_id = project
                          AND NOT EXISTS (
                              SELECT 1 FROM m_workspace_event_audience_members_v1 m
                              WHERE m.audience_snapshot_uuid = b.audience_snapshot_uuid
                                AND m.user_uuid <> recipient
                          )
                    )
                    ELSE snapshot->'participant_uuids' ? recipient::text AND EXISTS (
                        SELECT 1 FROM m_workspace_calendar_events e
                        WHERE e.project_id = project
                          AND e.uuid = (snapshot->>'uuid')::uuid
                          AND e.owner_user_uuid::text = snapshot->>'owner_user_uuid'
                          AND e.invitation_generations->>recipient::text
                              = change->>'_calendar_invitation'
                    )
                END FROM (SELECT change->'snapshot' AS snapshot) details
            $$;
            CREATE OR REPLACE VIEW m_workspace_authorized_events AS
                SELECT * FROM m_workspace_supported_visible_events
                WHERE object_type <> 'calendar_event'
                   OR workspace_can_replay_meeting(project_id, user_uuid, uuid, payload);
        """)

    def downgrade(self, session):
        session.execute("""
            CREATE OR REPLACE VIEW m_workspace_authorized_events AS
                SELECT * FROM m_workspace_supported_visible_events
                WHERE object_type <> 'calendar_event'
                   OR workspace_can_read_meeting_change(
                       project_id, user_uuid, payload->'snapshot'
                   );
            DROP FUNCTION workspace_can_replay_meeting(uuid, uuid, uuid, jsonb);
            DROP TRIGGER calendar_invitations ON m_workspace_calendar_events;
            DROP FUNCTION workspace_refresh_invitations();
            ALTER TABLE m_workspace_calendar_events DROP COLUMN invitation_generations;
        """)


migration_step = MigrationStep()
