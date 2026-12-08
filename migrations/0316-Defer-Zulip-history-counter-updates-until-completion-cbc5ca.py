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
            ALTER TABLE messenger_counter_updates ADD COLUMN deferred_for_history uuid
                REFERENCES m_external_accounts_v2(uuid) ON DELETE SET NULL;

            UPDATE messenger_counter_updates pending
            SET deferred_for_history=account.uuid
            FROM m_external_accounts_v2 account
            WHERE NOT pending.publish_updates
              AND pending.project_id=account.project_id
              AND pending.user_uuid=account.owner_user_uuid
              AND account.provider='zulip'
              AND (
                  EXISTS (
                      SELECT 1 FROM zulip_history_accounts job
                      WHERE job.external_account_uuid=account.uuid
                        AND (NOT job.finished OR job.registration IS NOT NULL)
                  )
                  OR EXISTS (
                      SELECT 1 FROM zulip_history_recovery_accounts job
                      WHERE job.external_account_uuid=account.uuid
                        AND (NOT job.finished OR job.registration IS NOT NULL)
                  )
              );

            CREATE INDEX messenger_counter_updates_ready
                ON messenger_counter_updates(publish_updates DESC, revision)
                WHERE deferred_for_history IS NULL;
            CREATE INDEX messenger_counter_updates_deferred_account
                ON messenger_counter_updates(deferred_for_history)
                WHERE deferred_for_history IS NOT NULL;

            CREATE FUNCTION messenger_defer_zulip_history_counter() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.publish_updates THEN
                    NEW.deferred_for_history := NULL;
                ELSIF current_setting('workspace.zulip_history',true)='on' THEN
                    NEW.deferred_for_history := COALESCE(
                        NULLIF(current_setting('workspace.zulip_history_account',true),'')::uuid,
                        NEW.deferred_for_history
                    );
                END IF;
                RETURN NEW;
            END $$;
            CREATE TRIGGER messenger_defer_zulip_history_counter
                BEFORE INSERT OR UPDATE OF revision,publish_updates ON messenger_counter_updates
                FOR EACH ROW EXECUTE FUNCTION messenger_defer_zulip_history_counter();
        """)

    def downgrade(self, session):
        session.execute("""
            DROP TRIGGER messenger_defer_zulip_history_counter ON messenger_counter_updates;
            DROP FUNCTION messenger_defer_zulip_history_counter();
            ALTER TABLE messenger_counter_updates DROP COLUMN deferred_for_history;
        """)


migration_step = MigrationStep()
