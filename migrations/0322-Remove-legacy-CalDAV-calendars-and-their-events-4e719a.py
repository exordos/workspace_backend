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
        self._depends = ["0321-Expose-only-internal-Workspace-calendars-085fd3.py"]

    @property
    def migration_id(self):
        return "4e719a3f-73fb-439a-bf64-aac820ab192e"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        # Only CalDAV wrote remote bindings. They survive account deletion
        # because the calendar's external_account_uuid is set to NULL.
        # Events and both kinds of binding cascade from the calendar.
        session.execute("""
            DELETE FROM m_workspace_calendars
            WHERE external_account_uuid IN (
                SELECT uuid FROM m_external_accounts_v2
                WHERE provider ~* '^[[:space:]]*caldav[[:space:]]*$'
            ) OR uuid IN (
                SELECT calendar_uuid FROM groupware_calendar_bindings
            );
        """)

    def downgrade(self, session):
        # Data-only migration. A downgrade cannot reconstruct deleted events.
        pass


migration_step = MigrationStep()
