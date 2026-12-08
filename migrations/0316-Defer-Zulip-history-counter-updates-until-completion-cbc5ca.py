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
            ALTER TABLE zulip_history_accounts
                ADD COLUMN counter_scopes jsonb NOT NULL DEFAULT '{}';
            ALTER TABLE zulip_history_recovery_accounts
                ADD COLUMN counter_scopes jsonb NOT NULL DEFAULT '{}';
            ALTER TABLE messenger_counter_updates
                ADD COLUMN live_revision bigint,
                ADD COLUMN live_revision_for bigint;

            CREATE FUNCTION messenger_skip_history_counter_update() RETURNS trigger
            LANGUAGE plpgsql AS $$
            DECLARE scope text := NEW.user_uuid::text || '/' || NEW.topic_uuid::text;
            BEGIN
                UPDATE zulip_history_accounts
                SET counter_scopes=counter_scopes || jsonb_build_object(scope,NEW.stream_uuid)
                WHERE external_account_uuid=current_setting('workspace.zulip_history_account')::uuid
                  AND project_id=NEW.project_id AND NOT counter_scopes ? scope;
                RETURN NULL;
            END $$;
            CREATE TRIGGER messenger_skip_history_counter_update
                BEFORE INSERT ON messenger_counter_updates
                FOR EACH ROW WHEN (NULLIF(current_setting('workspace.zulip_history_account',true),'') IS NOT NULL)
                EXECUTE FUNCTION messenger_skip_history_counter_update();

            CREATE INDEX messenger_counter_updates_ready
                ON messenger_counter_updates(publish_updates DESC,
                    (CASE WHEN live_revision_for=revision THEN live_revision ELSE revision END));
        """)

    def downgrade(self, session):
        session.execute("""
            DROP INDEX messenger_counter_updates_ready;
            DROP TRIGGER messenger_skip_history_counter_update ON messenger_counter_updates;
            DROP FUNCTION messenger_skip_history_counter_update();
            ALTER TABLE messenger_counter_updates DROP COLUMN live_revision, DROP COLUMN live_revision_for;
            ALTER TABLE zulip_history_recovery_accounts DROP COLUMN counter_scopes;
            ALTER TABLE zulip_history_accounts DROP COLUMN counter_scopes;
        """)


migration_step = MigrationStep()
