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
        self._depends = ["0314-Add-sticker-storage-cleanup-queue-133bce.py"]

    @property
    def migration_id(self):
        return "99bbf41d-7f6d-4ff5-b868-f3003550a06e"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute("ALTER TABLE messenger_streams ADD COLUMN avatar text")

    def downgrade(self, session):
        session.execute("ALTER TABLE messenger_streams DROP COLUMN avatar")


migration_step = MigrationStep()
