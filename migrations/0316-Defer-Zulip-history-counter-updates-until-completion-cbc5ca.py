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
            CREATE TABLE zulip_history_counter_updates (
                external_account_uuid uuid NOT NULL,
                project_id uuid NOT NULL,
                user_uuid uuid NOT NULL,
                topic_uuid uuid NOT NULL,
                PRIMARY KEY (external_account_uuid,project_id,user_uuid,topic_uuid),
                FOREIGN KEY (external_account_uuid,project_id)
                    REFERENCES m_external_accounts_v2(uuid,project_id) ON DELETE CASCADE
            );

            WITH deferred AS (
                DELETE FROM messenger_counter_updates pending USING m_external_accounts_v2 account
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
                  )
                RETURNING account.uuid,pending.project_id,pending.user_uuid,pending.topic_uuid
            )
            INSERT INTO zulip_history_counter_updates(external_account_uuid,project_id,user_uuid,topic_uuid)
            SELECT uuid,project_id,user_uuid,topic_uuid FROM deferred;

            CREATE INDEX messenger_counter_updates_ready
                ON messenger_counter_updates(publish_updates DESC, revision);

            CREATE FUNCTION messenger_defer_zulip_history_counter() RETURNS trigger
            LANGUAGE plpgsql AS $$
            DECLARE
                history_account uuid := NULLIF(current_setting('workspace.zulip_history_account',true),'')::uuid;
            BEGIN
                IF history_account IS NOT NULL THEN
                    INSERT INTO zulip_history_counter_updates(external_account_uuid,project_id,user_uuid,topic_uuid)
                    VALUES(history_account,NEW.project_id,NEW.user_uuid,NEW.topic_uuid)
                    ON CONFLICT DO NOTHING;
                    RETURN NULL;
                END IF;
                RETURN NEW;
            END $$;
            CREATE TRIGGER messenger_defer_zulip_history_counter
                BEFORE INSERT ON messenger_counter_updates
                FOR EACH ROW WHEN (NOT NEW.publish_updates)
                EXECUTE FUNCTION messenger_defer_zulip_history_counter();
        """)

    def downgrade(self, session):
        session.execute("""
            DROP TRIGGER messenger_defer_zulip_history_counter ON messenger_counter_updates;
            DROP FUNCTION messenger_defer_zulip_history_counter();
            DROP INDEX messenger_counter_updates_ready;

            INSERT INTO messenger_counter_updates(project_id,user_uuid,stream_uuid,topic_uuid,publish_updates)
            SELECT DISTINCT pending.project_id,pending.user_uuid,topic.stream_uuid,pending.topic_uuid,false
            FROM zulip_history_counter_updates pending
            JOIN messenger_topics topic ON (topic.project_id,topic.uuid)=(pending.project_id,pending.topic_uuid)
            ORDER BY 1,2,4
            ON CONFLICT(project_id,user_uuid,topic_uuid) DO UPDATE
                SET revision=EXCLUDED.revision,stream_uuid=EXCLUDED.stream_uuid,next_retry_at=NULL;
            DROP TABLE zulip_history_counter_updates;
        """)


migration_step = MigrationStep()
