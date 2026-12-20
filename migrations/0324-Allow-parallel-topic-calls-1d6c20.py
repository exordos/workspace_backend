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
        self._depends = ["0323-Add-native-topic-calls-31029e.py"]

    @property
    def migration_id(self):
        return "1d6c20ab-dafb-4c98-bca9-d79ce4951006"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute("""
            CREATE INDEX calls_by_topic
                ON calls_meets (project_id, topic_uuid) WHERE NOT superseded;
            DROP INDEX calls_current_topic;
        """)

    def downgrade(self, session):
        # Never choose a winner if two live rooms still share a topic.
        session.execute("""
            UPDATE calls_meets SET superseded = true
            WHERE NOT superseded
              AND empty_since <= statement_timestamp() - interval '60 seconds';
            CREATE UNIQUE INDEX calls_current_topic
                ON calls_meets (project_id, topic_uuid) WHERE NOT superseded;
            DROP INDEX calls_by_topic;
        """)


migration_step = MigrationStep()
