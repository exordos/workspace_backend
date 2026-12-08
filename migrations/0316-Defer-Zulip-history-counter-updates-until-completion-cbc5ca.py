# Copyright 2026 Genesis Corporation.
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
        self._depends = ["0315-Add-stream-avatar-99bbf4.py"]

    @property
    def migration_id(self):
        return "cbc5ca56-3e69-462e-8dac-295296bd6dc2"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute("""
            ALTER TABLE zulip_history_accounts ADD COLUMN counters_dirty boolean NOT NULL DEFAULT false;
            UPDATE zulip_history_accounts job SET counters_dirty=true
            WHERE NOT job.finished OR job.registration IS NOT NULL OR EXISTS (
                SELECT 1 FROM zulip_history_recovery_accounts recovery
                WHERE recovery.external_account_uuid=job.external_account_uuid
                  AND (NOT recovery.finished OR recovery.registration IS NOT NULL)
            );

            CREATE FUNCTION messenger_skip_history_counter_update() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                RETURN NULL;
            END $$;
            CREATE TRIGGER messenger_skip_history_counter_update
                BEFORE INSERT ON messenger_counter_updates
                FOR EACH ROW WHEN (current_setting('workspace.zulip_history',true)='on')
                EXECUTE FUNCTION messenger_skip_history_counter_update();

            CREATE INDEX messenger_counter_updates_ready
                ON messenger_counter_updates(publish_updates DESC, revision);
        """)

    def downgrade(self, session):
        session.execute("""
            DROP INDEX messenger_counter_updates_ready;
            DROP TRIGGER messenger_skip_history_counter_update ON messenger_counter_updates;
            DROP FUNCTION messenger_skip_history_counter_update();
            ALTER TABLE zulip_history_accounts DROP COLUMN counters_dirty;
        """)


migration_step = MigrationStep()
