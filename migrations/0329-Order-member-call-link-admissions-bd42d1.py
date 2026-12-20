# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

from restalchemy.storage.sql import migrations


class MigrationStep(migrations.AbstractMigrationStep):
    def __init__(self):
        self._depends = ["0328-Add-reusable-Workspace-call-links-1a5a67.py"]

    @property
    def migration_id(self):
        return "bd42d1a9-02a2-4af1-bdb0-f493b9bcf4b7"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute("ALTER TABLE calls_connections ADD COLUMN join_order bigint")

    def downgrade(self, session):
        session.execute("ALTER TABLE calls_connections DROP COLUMN join_order")


migration_step = MigrationStep()
