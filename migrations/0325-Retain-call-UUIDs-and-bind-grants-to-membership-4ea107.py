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
        self._depends = ["0324-Allow-parallel-topic-calls-1d6c20.py"]

    @property
    def migration_id(self):
        return "4ea1078f-f7bf-4534-8fe5-fd96ba1b72c2"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute("""
            -- The public meet UUID also names a room in the media server.
            -- Keep it reserved across hard deletes, even during a media outage.
            ALTER TABLE calls_meets
                ADD COLUMN last_grant_at timestamptz,
                DROP CONSTRAINT calls_meets_project_id_topic_uuid_fkey,
                ALTER COLUMN topic_uuid DROP NOT NULL,
                ADD FOREIGN KEY (project_id, topic_uuid)
                    REFERENCES messenger_topics (project_id, uuid)
                    ON DELETE SET NULL (topic_uuid);
            CREATE INDEX calls_recent_rooms ON calls_meets (project_id, last_grant_at)
                WHERE last_grant_at IS NOT NULL;

            ALTER TABLE calls_devices
                DROP CONSTRAINT calls_devices_pkey,
                ADD PRIMARY KEY (project_id, user_uuid, device_uuid);
            ALTER TABLE calls_connections
                ADD COLUMN user_uuid uuid,
                ADD COLUMN issued_at timestamptz NOT NULL DEFAULT statement_timestamp(),
                ADD COLUMN missing_since timestamptz,
                ADD COLUMN membership_uuid uuid,
                ADD COLUMN membership_generation bigint;
            UPDATE calls_connections c SET user_uuid = d.user_uuid
                FROM calls_meets m JOIN calls_devices d ON d.project_id = m.project_id
                WHERE m.uuid = c.meet_uuid AND d.device_uuid = c.device_uuid;
            ALTER TABLE calls_connections
                DROP CONSTRAINT calls_connections_pkey,
                ADD PRIMARY KEY (meet_uuid, user_uuid, device_uuid);
            -- Expiry can race a roster scan. Keep membership revocation independent.
            CREATE VIEW calls_memberships AS
                SELECT m.uuid AS meet_uuid, t.user_uuid, b.uuid AS membership_uuid,
                       b.membership_generation
                FROM calls_meets m
                JOIN messenger_api_user_topics_v1 t
                  ON t.project_id = m.project_id AND t.uuid = m.topic_uuid
                JOIN messenger_stream_bindings b
                  ON b.project_id = t.project_id AND b.stream_uuid = t.stream_uuid
                 AND b.user_uuid = t.user_uuid AND b.active
                WHERE t.visible AND NOT m.superseded;

            CREATE VIEW calls_permitted_grants AS
                SELECT c.meet_uuid, c.device_uuid, c.generation, b.user_uuid
                FROM calls_connections c
                JOIN calls_memberships b USING (meet_uuid, user_uuid, membership_uuid, membership_generation);
        """)

    def downgrade(self, session):
        # Refuse to discard retired room IDs when restoring the old NOT NULL constraint.
        session.execute("""
            ALTER TABLE calls_meets ALTER COLUMN topic_uuid SET NOT NULL;
            ALTER TABLE calls_meets DROP COLUMN last_grant_at;
            DROP VIEW calls_permitted_grants, calls_memberships;
            INSERT INTO calls_devices (project_id, device_uuid, user_uuid)
                SELECT m.project_id, c.device_uuid, c.user_uuid
                FROM calls_connections c JOIN calls_meets m ON m.uuid = c.meet_uuid
                ON CONFLICT DO NOTHING;
            ALTER TABLE calls_devices
                DROP CONSTRAINT calls_devices_pkey,
                ADD PRIMARY KEY (project_id, device_uuid);
            ALTER TABLE calls_connections
                DROP CONSTRAINT calls_connections_pkey,
                ADD PRIMARY KEY (meet_uuid, device_uuid),
                DROP COLUMN user_uuid,
                DROP COLUMN issued_at, DROP COLUMN missing_since,
                DROP COLUMN membership_uuid, DROP COLUMN membership_generation;
            ALTER TABLE calls_meets
                DROP CONSTRAINT calls_meets_project_id_topic_uuid_fkey,
                ADD FOREIGN KEY (project_id, topic_uuid)
                    REFERENCES messenger_topics (project_id, uuid) ON DELETE CASCADE;
        """)


migration_step = MigrationStep()
