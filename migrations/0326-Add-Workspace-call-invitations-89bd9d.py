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
        self._depends = [
            "0325-Retain-call-UUIDs-and-bind-grants-to-membership-4ea107.py"
        ]

    @property
    def migration_id(self):
        return "89bd9d3a-04a1-41e8-a875-455c01d92da4"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute("""
            CREATE TABLE calls_invites (
                uuid uuid PRIMARY KEY,
                meet_uuid uuid NOT NULL REFERENCES calls_meets ON DELETE CASCADE,
                inviter_uuid uuid NOT NULL,
                invitee_uuid uuid NOT NULL CHECK (invitee_uuid <> inviter_uuid),
                status text NOT NULL DEFAULT 'ringing'
                    CHECK (status IN ('ringing','accepted','missed','declined','cancelled')),
                created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
                updated_at timestamptz NOT NULL DEFAULT statement_timestamp(),
                ring_until timestamptz NOT NULL DEFAULT statement_timestamp() + interval '30 seconds',
                membership_uuid uuid,
                membership_generation bigint
            );
            CREATE UNIQUE INDEX calls_one_ringing ON calls_invites (meet_uuid, invitee_uuid)
                WHERE status = 'ringing';
            CREATE INDEX calls_invite_timeout ON calls_invites (ring_until) WHERE status = 'ringing';
            CREATE INDEX calls_inviter_history ON calls_invites (inviter_uuid, uuid);
            CREATE INDEX calls_invitee_history ON calls_invites (invitee_uuid, created_at);
            ALTER TABLE calls_connections ADD COLUMN invite_uuid uuid REFERENCES calls_invites;

            CREATE VIEW calls_project_users AS
                SELECT p.project_id, p.user_uuid, p.created_at
                FROM messenger_project_users p JOIN m_workspace_users u ON u.uuid = p.user_uuid
                WHERE NOT u.disabled AND u.source <> 'hidden';

            -- A removed member must not fall back to a guest admission through an old invite.
            CREATE VIEW calls_valid_invites AS
                SELECT i.uuid, i.meet_uuid, i.invitee_uuid
                FROM calls_invites i JOIN calls_meets m ON m.uuid = i.meet_uuid
                JOIN calls_project_users p ON p.project_id = m.project_id
                    AND p.user_uuid = i.invitee_uuid AND p.created_at <= i.created_at
                WHERE NOT m.superseded AND m.topic_uuid IS NOT NULL
                  AND i.status IN ('accepted','ringing','missed')
                  AND (i.membership_uuid IS NULL OR EXISTS (
                      SELECT FROM calls_memberships b WHERE b.meet_uuid = i.meet_uuid
                        AND b.user_uuid = i.invitee_uuid AND b.membership_uuid = i.membership_uuid
                        AND b.membership_generation = i.membership_generation));

            CREATE OR REPLACE VIEW calls_permitted_grants AS
                SELECT c.meet_uuid, c.device_uuid, c.generation, b.user_uuid
                FROM calls_connections c
                JOIN calls_memberships b USING (meet_uuid, user_uuid, membership_uuid, membership_generation)
                UNION ALL
                SELECT c.meet_uuid, c.device_uuid, c.generation, c.user_uuid
                FROM calls_connections c JOIN calls_valid_invites i
                  ON i.uuid = c.invite_uuid AND i.meet_uuid = c.meet_uuid AND i.invitee_uuid = c.user_uuid
                WHERE c.membership_uuid IS NULL;

            CREATE VIEW calls_invite_states AS
                SELECT i.uuid, m.project_id, i.meet_uuid, i.inviter_uuid, i.invitee_uuid,
                       i.created_at, i.updated_at, i.ring_until,
                       CASE WHEN i.status = 'ringing' AND
                         (i.ring_until <= statement_timestamp() OR a.uuid IS NULL OR v.uuid IS NULL)
                         THEN 'missed' ELSE i.status END AS status,
                       (a.uuid IS NOT NULL AND v.uuid IS NOT NULL) AS can_join
                FROM calls_invites i JOIN calls_meets m ON m.uuid = i.meet_uuid
                LEFT JOIN calls_active_meets a ON a.uuid = m.uuid
                LEFT JOIN calls_valid_invites v ON v.uuid = i.uuid;

            CREATE VIEW calls_present_members AS
                SELECT DISTINCT c.meet_uuid, c.user_uuid
                FROM calls_connections c JOIN calls_memberships b
                  USING (meet_uuid, user_uuid, membership_uuid, membership_generation)
                WHERE c.participant_sid IS NOT NULL AND c.missing_since IS NULL;

            CREATE VIEW calls_visible_invites AS
                SELECT i.*, i.invitee_uuid AS viewer_uuid FROM calls_invite_states i
                UNION ALL
                SELECT i.*, i.inviter_uuid FROM calls_invite_states i
                UNION ALL
                SELECT i.*, b.user_uuid FROM calls_invite_states i
                JOIN calls_present_members b ON b.meet_uuid = i.meet_uuid
                WHERE i.status = 'ringing' AND b.user_uuid NOT IN (i.invitee_uuid, i.inviter_uuid);
        """)

    def downgrade(self, session):
        session.execute("""
            DROP VIEW calls_visible_invites, calls_present_members, calls_invite_states;
            CREATE OR REPLACE VIEW calls_permitted_grants AS
                SELECT c.meet_uuid, c.device_uuid, c.generation, b.user_uuid
                FROM calls_connections c
                JOIN calls_memberships b USING (meet_uuid, user_uuid, membership_uuid, membership_generation);
            DROP VIEW calls_valid_invites, calls_project_users;
            ALTER TABLE calls_connections DROP COLUMN invite_uuid;
            DROP TABLE calls_invites;
        """)


migration_step = MigrationStep()
