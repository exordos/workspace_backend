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
        self._depends = ["0311-Store-groupware-credentials-separately-7330e1.py"]

    @property
    def migration_id(self):
        return "d0befbbd-7f9c-435a-8de2-4bcce3cb1fac"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute("""
            ALTER TABLE m_mail_messages
            ADD COLUMN attachments_not_loaded BOOLEAN NOT NULL DEFAULT FALSE
        """)

    def downgrade(self, session):
        session.execute("""
            ALTER TABLE m_mail_messages DROP COLUMN attachments_not_loaded
        """)


migration_step = MigrationStep()
