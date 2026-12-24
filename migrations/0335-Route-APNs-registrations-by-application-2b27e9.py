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
        self._depends = ["0334-Bind-meeting-replay-to-invitation-lifetime-556baa.py"]

    @property
    def migration_id(self):
        return "2b27e9de-4462-41de-995d-a09e99c2775d"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        # Existing devices keep the original route without a backfill.
        session.execute(
            """
            ALTER TABLE m_workspace_push_devices
            ADD COLUMN app_id VARCHAR(255) CHECK (
                app_id IS NULL OR (
                    platform = 'ios' AND transport IN ('apns', 'apns_sandbox')
                    AND app_id IN ('com.exordos.workspace', 'com.exordos.workspace.desktop')
                )
            )
            """
        )

    def downgrade(self, session):
        # Never silently reinterpret the new application's tokens as legacy tokens.
        session.execute(
            """
            DO $$
            BEGIN
                LOCK TABLE m_workspace_push_devices IN ACCESS EXCLUSIVE MODE;
                IF EXISTS (SELECT 1 FROM m_workspace_push_devices
                           WHERE app_id = 'com.exordos.workspace.desktop') THEN
                    RAISE EXCEPTION 'Retire new iOS registrations before downgrade';
                END IF;
                ALTER TABLE m_workspace_push_devices DROP COLUMN app_id;
            END $$;
            """
        )


migration_step = MigrationStep()
