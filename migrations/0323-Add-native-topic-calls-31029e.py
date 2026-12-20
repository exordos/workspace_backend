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
            "0322-Remove-legacy-CalDAV-calendars-and-their-events-4e719a.py"
        ]

    @property
    def migration_id(self):
        return "31029e51-7047-4542-a08f-a47547d636a1"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute("""
            CREATE TABLE calls_meets (
                uuid uuid PRIMARY KEY,
                project_id uuid NOT NULL,
                topic_uuid uuid NOT NULL,
                created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
                updated_at timestamptz NOT NULL DEFAULT statement_timestamp(),
                empty_since timestamptz DEFAULT statement_timestamp(),
                superseded boolean NOT NULL DEFAULT false,
                FOREIGN KEY (project_id, topic_uuid)
                    REFERENCES messenger_topics (project_id, uuid) ON DELETE CASCADE
            );
            CREATE UNIQUE INDEX calls_current_topic
                ON calls_meets (project_id, topic_uuid) WHERE NOT superseded;

            CREATE VIEW calls_active_meets AS
                SELECT * FROM calls_meets
                WHERE NOT superseded AND
                    (empty_since IS NULL OR
                     empty_since > statement_timestamp() - interval '60 seconds');

            CREATE VIEW calls_visible_meets AS
                SELECT m.uuid, m.project_id, m.topic_uuid, m.created_at,
                       m.updated_at, t.user_uuid
                FROM calls_active_meets m
                JOIN messenger_api_user_topics_v1 t
                  ON t.project_id = m.project_id AND t.uuid = m.topic_uuid
                WHERE t.visible;

            CREATE TABLE calls_devices (
                project_id uuid NOT NULL,
                device_uuid uuid NOT NULL,
                user_uuid uuid NOT NULL,
                PRIMARY KEY (project_id, device_uuid)
            );
            CREATE TABLE calls_connections (
                meet_uuid uuid REFERENCES calls_meets ON DELETE CASCADE,
                device_uuid uuid NOT NULL,
                generation uuid NOT NULL,
                participant_sid text,
                PRIMARY KEY (meet_uuid, device_uuid)
            );
        """)

    def downgrade(self, session):
        session.execute("""
            DROP VIEW calls_visible_meets, calls_active_meets;
            DROP TABLE calls_connections, calls_devices, calls_meets;
        """)


migration_step = MigrationStep()
