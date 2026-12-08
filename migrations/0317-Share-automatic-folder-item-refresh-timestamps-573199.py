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


# Migration 0294 physically deletes streams and enforces deleted_at IS NULL.
# The item collection and nested folder snapshot share a refresh timestamp.
ITEM_VIEW = """
    CREATE OR REPLACE VIEW messenger_api_user_folder_items_v1 AS
    SELECT item.uuid, item.project_id, item.user_uuid, item.folder_uuid, item.stream_uuid,
           item.order_index, item.pinned_at, item.chat_type,
           COALESCE(binding.unread_count, 0) AS unread_count,
           COALESCE(binding.active_unread_count, 0) AS active_unread_count,
           COALESCE(binding.passive_unread_count, 0) AS passive_unread_count,
           item.created_at, {updated_at} AS updated_at
    FROM messenger_folder_items item
    JOIN messenger_stream_bindings binding USING (project_id, user_uuid, stream_uuid)
    JOIN messenger_streams stream ON stream.project_id=item.project_id AND stream.uuid=item.stream_uuid
    {folder_join}
    WHERE binding.active AND NOT stream.is_archived
"""


class MigrationStep(migrations.AbstractMigrationStep):
    def __init__(self):
        self._depends = [
            "0316-Defer-Zulip-history-counter-updates-until-completion-cbc5ca.py"
        ]

    @property
    def migration_id(self):
        return "57319992-9228-49ef-a0db-fbbd26a166a4"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute("""
            ALTER TABLE messenger_folder_items
                ADD COLUMN uses_folder_timestamp boolean NOT NULL DEFAULT false;
            CREATE FUNCTION messenger_use_item_edit_timestamp() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                NEW.uses_folder_timestamp := false;
                RETURN NEW;
            END $$;
            CREATE TRIGGER messenger_use_item_edit_timestamp
                BEFORE UPDATE OF pinned_at, order_index ON messenger_folder_items
                FOR EACH ROW EXECUTE FUNCTION messenger_use_item_edit_timestamp();
        """)
        session.execute(
            ITEM_VIEW.format(
                updated_at="CASE WHEN item.uses_folder_timestamp THEN folder.updated_at ELSE item.updated_at END",
                folder_join="""LEFT JOIN messenger_user_folder_bindings folder
                ON (folder.project_id,folder.user_uuid,folder.folder_uuid)
                 = (item.project_id,item.user_uuid,item.folder_uuid)""",
            )
        )

    def downgrade(self, session):
        session.execute(ITEM_VIEW.format(updated_at="item.updated_at", folder_join=""))
        session.execute("""
            UPDATE messenger_folder_items item SET updated_at=folder.updated_at
            FROM messenger_user_folder_bindings folder
            WHERE item.uses_folder_timestamp AND
                (item.project_id,item.user_uuid,item.folder_uuid) =
                (folder.project_id,folder.user_uuid,folder.folder_uuid);
            DROP TRIGGER messenger_use_item_edit_timestamp ON messenger_folder_items;
            DROP FUNCTION messenger_use_item_edit_timestamp();
            ALTER TABLE messenger_folder_items DROP COLUMN uses_folder_timestamp;
        """)


migration_step = MigrationStep()
