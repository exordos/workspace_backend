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
        self._depends = ["0318-Unify-Workspace-and-Zulip-direct-chats-3c25d6.py"]

    @property
    def migration_id(self):
        return "160544c5-6711-4679-9d88-4b8c20921844"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute(
            """
            CREATE TABLE messenger_reports (
                project_id uuid NOT NULL,
                user_uuid uuid NOT NULL,
                report_uuid uuid NOT NULL,
                target_type text NOT NULL CHECK (target_type IN ('message', 'stream', 'topic')),
                target_uuid uuid NOT NULL,
                target_created_at timestamptz NOT NULL,
                reason text NOT NULL CHECK (reason IN (
                    'spam', 'fraud', 'harassment', 'inappropriate_content', 'other'
                )),
                comment varchar(2000),
                created_at timestamptz NOT NULL DEFAULT now(),
                PRIMARY KEY (project_id, user_uuid, report_uuid)
            );
            REVOKE ALL ON messenger_reports FROM PUBLIC;
            DO $migration$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'workspace') THEN
                    GRANT SELECT, INSERT ON messenger_reports TO workspace;
                END IF;
            END
            $migration$;
            """
        )

    def downgrade(self, session):
        session.execute("DROP TABLE messenger_reports")


migration_step = MigrationStep()
