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
        self._depends = ["0327-Revoke-guest-call-access-on-stream-removal-a0f8dc.py"]

    @property
    def migration_id(self):
        return "1a5a6716-97e1-426b-9deb-2e92ba0a1e0b"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute("""
            CREATE TABLE calls_links (
                uuid uuid PRIMARY KEY,
                project_id uuid NOT NULL,
                owner_user_uuid uuid NOT NULL,
                allow_guests boolean NOT NULL DEFAULT false,
                guest_window timestamptz NOT NULL DEFAULT statement_timestamp(),
                guest_joins integer NOT NULL DEFAULT 0,
                revoked boolean NOT NULL DEFAULT false,
                created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
                updated_at timestamptz NOT NULL DEFAULT statement_timestamp(),
                UNIQUE (project_id, uuid)
            );
            CREATE INDEX calls_link_owners ON calls_links (project_id, owner_user_uuid)
                WHERE NOT revoked;
            CREATE VIEW calls_visible_links AS
                SELECT l.uuid,l.project_id,l.owner_user_uuid,l.allow_guests,l.created_at,l.updated_at
                FROM calls_links l JOIN calls_project_users u ON u.project_id=l.project_id
                    AND u.user_uuid=l.owner_user_uuid AND u.created_at<=l.created_at
                WHERE NOT l.revoked;
            ALTER TABLE calls_meets ADD COLUMN link_uuid uuid,
                ADD FOREIGN KEY (project_id,link_uuid) REFERENCES calls_links (project_id,uuid) ON DELETE CASCADE,
                ADD CHECK (link_uuid IS NULL OR topic_uuid IS NULL);
            CREATE UNIQUE INDEX calls_current_link ON calls_meets (link_uuid)
                WHERE link_uuid IS NOT NULL AND NOT superseded;
            ALTER TABLE calls_connections ADD COLUMN link_guest boolean;
            ALTER VIEW calls_permitted_grants RENAME TO calls_topic_grants;
            CREATE VIEW calls_permitted_grants AS
                SELECT * FROM calls_topic_grants
                UNION ALL
                SELECT c.meet_uuid,c.device_uuid,c.generation,c.user_uuid
                FROM calls_connections c JOIN calls_meets m ON m.uuid=c.meet_uuid
                JOIN calls_links l ON l.uuid=m.link_uuid
                WHERE NOT m.superseded AND (
                    (c.link_guest AND l.allow_guests AND EXISTS
                        (SELECT FROM calls_visible_links v WHERE v.uuid=l.uuid))
                    OR (NOT c.link_guest AND EXISTS (
                        SELECT FROM calls_project_users u WHERE u.project_id=m.project_id
                            AND u.user_uuid=c.user_uuid AND u.created_at<=c.issued_at))
                );
        """)

    def downgrade(self, session):
        session.execute("""
            DO $ BEGIN
                IF EXISTS (SELECT FROM calls_connections WHERE link_guest IS NOT NULL) THEN
                    RAISE EXCEPTION 'Drain linked calls before downgrade';
                END IF;
            END $;
            DROP VIEW calls_permitted_grants;
            ALTER VIEW calls_topic_grants RENAME TO calls_permitted_grants;
            DROP VIEW calls_visible_links;
            UPDATE calls_meets SET superseded=true WHERE link_uuid IS NOT NULL;
            ALTER TABLE calls_connections DROP COLUMN link_guest;
            ALTER TABLE calls_meets DROP COLUMN link_uuid;
            DROP TABLE calls_links;
        """)


migration_step = MigrationStep()
