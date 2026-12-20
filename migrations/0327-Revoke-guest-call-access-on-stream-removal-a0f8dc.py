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
        self._depends = ["0326-Add-Workspace-call-invitations-89bd9d.py"]

    @property
    def migration_id(self):
        return "a0f8dce5-1557-40ec-a8eb-a4500a0dedc5"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute("""
            -- A user can receive an invite as a guest and become a member later.
            -- Bind older guest invitations to the retiring membership, so the
            -- existing generation check invalidates both invites and live grants.
            CREATE FUNCTION calls_retire_guest_invites() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                UPDATE calls_invites i
                SET membership_uuid = OLD.uuid, membership_generation = OLD.membership_generation
                FROM calls_meets m JOIN messenger_topics t
                  ON t.project_id = m.project_id AND t.uuid = m.topic_uuid
                WHERE i.meet_uuid = m.uuid AND i.invitee_uuid = OLD.user_uuid
                  AND i.membership_uuid IS NULL AND m.project_id = OLD.project_id
                  AND t.stream_uuid = OLD.stream_uuid AND NOT m.superseded
                  AND i.status IN ('ringing', 'accepted', 'missed');
                RETURN NULL;
            END
            $$;
            CREATE TRIGGER calls_guest_on_leave
            AFTER UPDATE OF active ON messenger_stream_bindings
            FOR EACH ROW WHEN (OLD.active AND NOT NEW.active)
            EXECUTE FUNCTION calls_retire_guest_invites();
            CREATE TRIGGER calls_guest_on_delete
            AFTER DELETE ON messenger_stream_bindings
            FOR EACH ROW WHEN (OLD.active)
            EXECUTE FUNCTION calls_retire_guest_invites();
        """)

    def downgrade(self, session):
        session.execute("""
            DROP TRIGGER calls_guest_on_leave ON messenger_stream_bindings;
            DROP TRIGGER calls_guest_on_delete ON messenger_stream_bindings;
            DROP FUNCTION calls_retire_guest_invites();
        """)


migration_step = MigrationStep()
