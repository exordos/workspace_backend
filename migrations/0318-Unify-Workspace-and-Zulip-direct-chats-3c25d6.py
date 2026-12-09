# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

from restalchemy.storage.sql import migrations


# Keep the Zulip stream for existing duplicates so delivery receipts, provider
# mapping, and the UUIDs of its topics and message placements remain intact.
MERGE_PAIRS = """
    WITH eligible AS (
        SELECT project_id,uuid,default_topic_uuid,is_archived,created_at,
               source_name,provider_uuid,provider_identity,
               LEAST(owner_uuid,direct_user_uuid) AS first_user,
               GREATEST(owner_uuid,direct_user_uuid) AS second_user
        FROM messenger_streams
        WHERE private AND direct_user_uuid IS NOT NULL
          AND NOT encryption AND current_encryption_key_uuid IS NULL AND deleted_at IS NULL
          AND (source_name='native' OR (source_name='zulip' AND provider_identity LIKE 'dm:%%'))
    ), keepers AS (
        SELECT DISTINCT ON (project_id,first_user,second_user)
               project_id,first_user,second_user,uuid,provider_uuid
        FROM eligible stream
        WHERE source_name='zulip'
        ORDER BY project_id,first_user,second_user,EXISTS (
            SELECT 1 FROM messenger_direct_stream_aliases alias
            WHERE (alias.project_id,alias.stream_uuid)=(stream.project_id,stream.uuid)
        ) DESC,is_archived,created_at,uuid
    ), candidates AS (
        SELECT duplicate.project_id, duplicate.uuid AS duplicate, keeper.uuid AS keeper,
               duplicate.default_topic_uuid, duplicate.is_archived, duplicate.created_at,
               duplicate.provider_uuid, duplicate.provider_identity,
               count(*) OVER (
                   PARTITION BY duplicate.project_id,keeper.uuid,duplicate.provider_uuid
               ) AS provider_copies
        FROM eligible duplicate JOIN keepers keeper USING (project_id,first_user,second_user)
        WHERE duplicate.provider_uuid IS DISTINCT FROM keeper.provider_uuid
    )
    SELECT * FROM candidates WHERE provider_uuid IS NULL OR provider_copies=1
    ORDER BY created_at,duplicate
"""

# The provider view exposes the realm-specific identity while retaining the
# project's stream UUID. The primary route uses the existing stream columns.
CREATE_ZULIP_ROUTES = """
    CREATE TABLE IF NOT EXISTS messenger_direct_zulip_routes (
        project_id uuid NOT NULL,
        provider_uuid uuid NOT NULL,
        provider_identity varchar(255) NOT NULL,
        stream_uuid uuid NOT NULL,
        PRIMARY KEY (project_id,provider_uuid,provider_identity),
        UNIQUE (project_id,stream_uuid,provider_uuid)
    );
    CREATE VIEW messenger_zulip_streams_v1 AS
    WITH routes AS (
        SELECT project_id,uuid AS stream_uuid,provider_uuid,provider_identity,true AS primary_route
        FROM messenger_streams WHERE source_name='zulip'
        UNION ALL
        SELECT project_id,stream_uuid,provider_uuid,provider_identity,false AS primary_route
        FROM messenger_direct_zulip_routes
    )
    SELECT stream.uuid,stream.project_id,stream.name,stream.description,stream.owner_uuid,
           stream.private,stream.direct_user_uuid,stream.invite_only,stream.is_archived,
           stream.default_topic_uuid,stream.deleted_at,stream.created_at,stream.updated_at,
           stream.source_name,stream.status,route.provider_uuid,route.provider_identity,route.primary_route,
           provider.hostname AS provider_hostname,
           stream.private AND stream.direct_user_uuid IS NOT NULL AS direct_chat
    FROM routes route
    JOIN messenger_streams stream ON (stream.project_id,stream.uuid)=(route.project_id,route.stream_uuid)
    JOIN messenger_providers provider ON provider.uuid=route.provider_uuid;
"""

# The previous schema ignores these maps. Keep the rows through a rollback
# and reattach the constraints once the active stream/provider schema is back.
RESTORE_ROUTE_CONSTRAINTS = """
    DELETE FROM messenger_direct_stream_aliases alias
    WHERE NOT EXISTS (
        SELECT FROM messenger_streams stream
        WHERE (stream.project_id,stream.uuid)=(alias.project_id,alias.stream_uuid)
    );
    DELETE FROM messenger_direct_zulip_routes route
    WHERE NOT EXISTS (
        SELECT FROM messenger_streams stream
        WHERE (stream.project_id,stream.uuid)=(route.project_id,route.stream_uuid)
    ) OR NOT EXISTS (
        SELECT FROM messenger_providers provider WHERE provider.uuid=route.provider_uuid
    );
    ALTER TABLE messenger_direct_stream_aliases
        ADD CONSTRAINT messenger_direct_stream_aliases_stream_fkey
        FOREIGN KEY (project_id,stream_uuid)
            REFERENCES messenger_streams(project_id,uuid) ON DELETE CASCADE;
    ALTER TABLE messenger_direct_zulip_routes
        ADD CONSTRAINT messenger_direct_zulip_routes_stream_fkey
        FOREIGN KEY (project_id,stream_uuid)
            REFERENCES messenger_streams(project_id,uuid) ON DELETE CASCADE,
        ADD CONSTRAINT messenger_direct_zulip_routes_provider_fkey
        FOREIGN KEY (provider_uuid) REFERENCES messenger_providers(uuid);
"""


FILE_VISIBILITY = """
    CREATE OR REPLACE VIEW m_workspace_visible_files_v1 AS
    SELECT files.uuid,files.project_id,files.name,files.description,
           files.user_uuid,files.stream_uuid,files.content_type,files.size_bytes,
           files.hash,files.created_at,files.updated_at,files.storage_type,
           files.storage_id,files.storage_object_id,files.acl_mode,
           bindings.user_uuid AS viewer_user_uuid,files.source_name,
           files.provider_uuid,files.provider_identity,files.status
    FROM m_workspace_files files
    JOIN messenger_stream_bindings bindings
      ON (bindings.project_id,bindings.stream_uuid)=(files.project_id,files.stream_uuid)
    JOIN messenger_streams stream
      ON (stream.project_id,stream.uuid)=(files.project_id,files.stream_uuid)
    WHERE files.acl_mode='stream' AND bindings.active AND stream.deleted_at IS NULL
      AND (
          files.source_name<>'zulip' OR NOT stream.private OR stream.direct_user_uuid IS NULL
          OR EXISTS (
              SELECT 1 FROM messenger_topics topic
              JOIN messenger_user_topic_bindings member
                ON (member.project_id,member.topic_uuid)=(topic.project_id,topic.uuid)
              WHERE (topic.project_id,topic.stream_uuid)=(files.project_id,files.stream_uuid)
                AND topic.source_name='zulip' AND topic.provider_uuid=files.provider_uuid
                AND topic.deleted_at IS NULL AND member.user_uuid=bindings.user_uuid
          )
      )
    UNION
    SELECT files.uuid,files.project_id,files.name,files.description,
           files.user_uuid,files.stream_uuid,files.content_type,files.size_bytes,
           files.hash,files.created_at,files.updated_at,files.storage_type,
           files.storage_id,files.storage_object_id,files.acl_mode,
           files.user_uuid AS viewer_user_uuid,files.source_name,
           files.provider_uuid,files.provider_identity,files.status
    FROM m_workspace_files files WHERE files.acl_mode='owner'
    UNION
    SELECT files.uuid,files.project_id,files.name,files.description,
           files.user_uuid,files.stream_uuid,files.content_type,files.size_bytes,
           files.hash,files.created_at,files.updated_at,files.storage_type,
           files.storage_id,files.storage_object_id,files.acl_mode,
           NULL::uuid AS viewer_user_uuid,files.source_name,
           files.provider_uuid,files.provider_identity,files.status
    FROM m_workspace_files files WHERE files.acl_mode='public'
"""

# An existing provider topic binding records the viewer's remote identity.
# If there is no such binding, both account identities must match the DM key.
DIRECT_TOPIC_ACCESS = """
    CREATE FUNCTION messenger_zulip_direct_topic_allowed(project_ uuid,topic_ uuid,viewer_ uuid)
    RETURNS boolean LANGUAGE sql STABLE AS $$
        SELECT EXISTS (
            SELECT 1 FROM messenger_topics topic
            JOIN messenger_streams stream
              ON (stream.project_id,stream.uuid)=(topic.project_id,topic.stream_uuid)
            JOIN m_external_accounts_v2 viewer
              ON (viewer.project_id,viewer.provider_uuid,viewer.owner_user_uuid)
                = (topic.project_id,topic.provider_uuid,viewer_)
             AND viewer.provider='zulip' AND viewer.external_account_id IS NOT NULL
            LEFT JOIN m_external_accounts_v2 peer
              ON (peer.project_id,peer.provider_uuid,peer.owner_user_uuid)
                = (topic.project_id,topic.provider_uuid,CASE WHEN viewer_=stream.owner_uuid
                     THEN stream.direct_user_uuid ELSE stream.owner_uuid END)
             AND peer.provider='zulip' AND peer.external_account_id IS NOT NULL
            LEFT JOIN messenger_user_topic_bindings binding
              ON (binding.project_id,binding.topic_uuid,binding.user_uuid,binding.provider_uuid)
                = (topic.project_id,topic.uuid,viewer_,topic.provider_uuid)
            WHERE topic.project_id=project_ AND topic.uuid=topic_ AND topic.source_name='zulip'
              AND stream.private AND viewer_ IN (stream.owner_uuid,stream.direct_user_uuid)
              AND (binding.provider_identity=topic.provider_identity||':'||viewer.external_account_id
                   OR topic.provider_identity='dm:'||messenger_uuid_v5(topic.provider_uuid,'dm:'||
                        CASE WHEN stream.owner_uuid=stream.direct_user_uuid THEN viewer.external_account_id
                             WHEN (length(viewer.external_account_id),viewer.external_account_id)
                               <= (length(peer.external_account_id),peer.external_account_id)
                               THEN viewer.external_account_id||','||peer.external_account_id
                             ELSE peer.external_account_id||','||viewer.external_account_id
                        END)||':')
        )
    $$;
"""

REVOKE_UNLINKED_ACCESS = """
    WITH denied AS (
        SELECT topic.project_id,topic.uuid,member.user_uuid
        FROM messenger_topics topic
        JOIN messenger_stream_bindings member
          ON (member.project_id,member.stream_uuid)=(topic.project_id,topic.stream_uuid)
        WHERE topic.project_id=%s AND topic.stream_uuid=%s AND topic.source_name='zulip'
          AND NOT messenger_zulip_direct_topic_allowed(topic.project_id,topic.uuid,member.user_uuid)
    ), removed_topics AS (
        DELETE FROM messenger_user_topic_bindings binding USING denied
        WHERE (binding.project_id,binding.topic_uuid,binding.user_uuid)
            = (denied.project_id,denied.uuid,denied.user_uuid)
    )
    DELETE FROM messenger_user_message_bindings binding
    USING messenger_message_placements placement,denied
    WHERE (placement.project_id,placement.uuid)=(binding.project_id,binding.placement_uuid)
      AND (placement.project_id,placement.topic_uuid,binding.user_uuid)
        = (denied.project_id,denied.uuid,denied.user_uuid)
"""


def _switch_zulip_stream_queries(session, before, after):
    for name in (
        "zulip_capture_outgoing()",
        "zulip_direct_message_recipients(uuid,uuid,uuid,uuid)",
    ):
        definition = session.execute(
            "SELECT pg_get_functiondef(%s::regprocedure) AS definition", (name,)
        ).fetchone()["definition"]
        target = f"{before} stream"
        if target not in definition:
            raise RuntimeError(f"Unexpected provider lookup in {name}")
        session.execute(definition.replace(target, f"{after} stream"))


# The placement trigger handles previews and its cascading FK updates sparse
# read, star, pin, and mention flags. Topic bindings are keyed by topic UUID.
MOVE_SCOPE = (
    "messenger_topics",
    "messenger_message_placements",
    "m_workspace_drafts",
    "m_workspace_files",
    "bridge_zulip_v5_file_links",
    "messenger_folder_items",
    "messenger_counter_updates",
)


def _merge_stream(session, pair):
    project, duplicate, keeper = pair["project_id"], pair["duplicate"], pair["keeper"]
    if session.execute(
        """
        SELECT 1 FROM messenger_stream_bindings member
        JOIN messenger_streams stream ON stream.project_id=member.project_id
          AND stream.uuid=member.stream_uuid
        WHERE member.project_id=%s AND member.stream_uuid IN (%s,%s) AND member.active
          AND member.user_uuid NOT IN (stream.owner_uuid,stream.direct_user_uuid)
        LIMIT 1
        """,
        (project, duplicate, keeper),
    ).fetchone():
        raise RuntimeError(
            "A private stream being merged has an unexpected active member"
        )
    session.execute(
        """
        UPDATE messenger_stream_bindings saved SET
            active=saved.active OR old.active,
            membership_started_at=CASE
                WHEN NOT old.active THEN saved.membership_started_at
                WHEN saved.active THEN LEAST(saved.membership_started_at,old.membership_started_at)
                ELSE old.membership_started_at END,
            role=CASE WHEN old.active AND old.role='owner' THEN old.role ELSE saved.role END,
            notification_mode=CASE
                WHEN old.notification_updated_at > saved.notification_updated_at
                THEN old.notification_mode ELSE saved.notification_mode END,
            notification_updated_at=GREATEST(saved.notification_updated_at,old.notification_updated_at)
        FROM messenger_stream_bindings old
        WHERE saved.project_id=%s AND old.project_id=saved.project_id
          AND saved.stream_uuid=%s AND old.stream_uuid=%s AND old.user_uuid=saved.user_uuid
        """,
        (project, keeper, duplicate),
    )
    session.execute(
        """
        UPDATE messenger_stream_bindings old SET stream_uuid=%s
        WHERE old.project_id=%s AND old.stream_uuid=%s AND NOT EXISTS (
            SELECT FROM messenger_stream_bindings saved
            WHERE saved.project_id=old.project_id AND saved.stream_uuid=%s
              AND saved.user_uuid=old.user_uuid
        )
        """,
        (keeper, project, duplicate, keeper),
    )
    session.execute(
        """
        UPDATE messenger_folder_items saved SET
            automatic=saved.automatic AND old.automatic,
            order_index=LEAST(saved.order_index,old.order_index),
            pinned_at=GREATEST(saved.pinned_at,old.pinned_at)
        FROM messenger_folder_items old
        WHERE saved.project_id=%s AND saved.stream_uuid=%s
          AND old.project_id=saved.project_id AND old.stream_uuid=%s
          AND (old.user_uuid,old.folder_uuid)=(saved.user_uuid,saved.folder_uuid)
        """,
        (project, keeper, duplicate),
    )
    session.execute(
        """
        DELETE FROM messenger_folder_items old USING messenger_folder_items saved
        WHERE saved.project_id=%s AND saved.stream_uuid=%s
          AND old.project_id=saved.project_id AND old.stream_uuid=%s
          AND (old.user_uuid,old.folder_uuid)=(saved.user_uuid,saved.folder_uuid)
        """,
        (project, keeper, duplicate),
    )
    for table in MOVE_SCOPE:
        session.execute(
            f"UPDATE {table} SET stream_uuid=%s WHERE project_id=%s AND stream_uuid=%s",
            (keeper, project, duplicate),
        )
    session.execute(REVOKE_UNLINKED_ACCESS, (project, keeper))
    session.execute(
        """
        UPDATE messenger_streams saved SET
          default_topic_uuid=CASE WHEN EXISTS (
              SELECT FROM messenger_topics current
              WHERE current.project_id=saved.project_id AND current.uuid=saved.default_topic_uuid
                AND current.source_name='native'
          ) THEN saved.default_topic_uuid ELSE COALESCE(%s,saved.default_topic_uuid) END,
          is_archived=saved.is_archived AND %s,
          updated_at=NOW()
        WHERE saved.project_id=%s AND saved.uuid=%s
        """,
        (
            pair["default_topic_uuid"] if pair["provider_uuid"] is None else None,
            pair["is_archived"],
            project,
            keeper,
        ),
    )
    if pair["provider_uuid"] is not None:
        session.execute(
            """
            INSERT INTO messenger_direct_zulip_routes VALUES (%s,%s,%s,%s)
            ON CONFLICT (project_id,provider_uuid,provider_identity)
                DO UPDATE SET stream_uuid=EXCLUDED.stream_uuid
            """,
            (project, pair["provider_uuid"], pair["provider_identity"], keeper),
        )
        session.execute(
            "UPDATE bridge_zulip_v5_deliveries SET stream_uuid=%s WHERE project_id=%s AND stream_uuid=%s",
            (keeper, project, duplicate),
        )
        session.execute(
            """
            UPDATE bridge_zulip_v5_channels channel SET stream_uuid=%s
            FROM m_external_accounts_v2 account
            WHERE account.uuid=channel.external_account_uuid AND account.project_id=%s
              AND channel.stream_uuid=%s
            """,
            (keeper, project, duplicate),
        )
        session.execute(
            """
            UPDATE messenger_topics topic SET name='zulip ('||provider.hostname||')'
            FROM messenger_providers provider
            WHERE provider.uuid=%s AND topic.provider_uuid=provider.uuid
              AND topic.project_id=%s AND topic.stream_uuid=%s
              AND topic.provider_identity=%s||':' AND topic.name='zulip'
              AND length(provider.hostname)<=119
            """,
            (pair["provider_uuid"], project, keeper, pair["provider_identity"]),
        )
        session.execute(
            """
            UPDATE zulip_outgoing_intents
            SET data=jsonb_set(data,'{stream_uuid}',to_jsonb(%s::uuid))
            WHERE project_id=%s AND data->>'stream_uuid'=%s AND status<>'done'
            """,
            (keeper, project, str(duplicate)),
        )
    session.execute(
        """
        INSERT INTO messenger_direct_stream_aliases VALUES (%s,%s,%s)
        ON CONFLICT (project_id,old_uuid) DO UPDATE SET stream_uuid=EXCLUDED.stream_uuid
        """,
        (project, duplicate, keeper),
    )
    for table in ("messenger_domain_outbox_events", "messenger_projection_tasks"):
        ordering = (
            ", ordering_key=replace(ordering_key,%s,%s)"
            if table == "messenger_projection_tasks"
            else ""
        )
        ids = (str(duplicate), str(keeper))
        session.execute(
            f"""
            UPDATE {table} SET scope_key=replace(scope_key,%s,%s){ordering},
                payload=payload
                    || CASE WHEN payload->>'stream_uuid'=%s
                        THEN jsonb_build_object('stream_uuid',%s::uuid) ELSE '{{}}'::jsonb END
                    || CASE WHEN payload->>'resource_kind'='stream'
                        AND payload->>'resource_uuid'=%s
                        THEN jsonb_build_object('resource_uuid',%s::uuid) ELSE '{{}}'::jsonb END
            WHERE project_id=%s AND (
                payload->>'stream_uuid'=%s OR
                (payload->>'resource_kind'='stream' AND payload->>'resource_uuid'=%s)
            )
            """,
            (
                *ids,
                *(ids if ordering else ()),
                str(duplicate),
                keeper,
                str(duplicate),
                keeper,
                project,
                str(duplicate),
                str(duplicate),
            ),
        )
    session.execute(
        "DELETE FROM messenger_streams WHERE project_id=%s AND uuid=%s",
        (project, duplicate),
    )
    # Rebuild counters and automatic folders without publishing notification pushes.
    session.execute(
        """
        SELECT messenger_queue_counters(topic.project_id,binding.user_uuid,topic.stream_uuid,topic.uuid,false)
        FROM messenger_topics topic
        JOIN messenger_user_topic_bindings binding
          ON binding.project_id=topic.project_id AND binding.topic_uuid=topic.uuid
        WHERE topic.project_id=%s AND topic.stream_uuid=%s
        """,
        (project, keeper),
    )


class MigrationStep(migrations.AbstractMigrationStep):
    def __init__(self):
        self._depends = [
            "0317-Share-automatic-folder-item-refresh-timestamps-573199.py"
        ]

    @property
    def migration_id(self):
        return "3c25d66d-8480-41e3-959c-11ebdc9bd54d"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute("""
            CREATE INDEX messenger_plain_direct_pair_idx ON messenger_streams (
                project_id, LEAST(owner_uuid,direct_user_uuid), GREATEST(owner_uuid,direct_user_uuid)
            ) WHERE private AND NOT encryption AND direct_user_uuid IS NOT NULL
                AND current_encryption_key_uuid IS NULL AND deleted_at IS NULL;
            CREATE TABLE IF NOT EXISTS messenger_direct_stream_aliases (
                project_id uuid NOT NULL,
                old_uuid uuid NOT NULL,
                stream_uuid uuid NOT NULL,
                PRIMARY KEY (project_id, old_uuid)
            );
            CREATE INDEX IF NOT EXISTS messenger_direct_stream_aliases_stream_idx
                ON messenger_direct_stream_aliases(project_id,stream_uuid);
        """)
        session.execute(CREATE_ZULIP_ROUTES)
        session.execute(RESTORE_ROUTE_CONSTRAINTS)
        session.execute(DIRECT_TOPIC_ACCESS)
        session.execute(FILE_VISIBILITY)
        _switch_zulip_stream_queries(
            session, "messenger_streams", "messenger_zulip_streams_v1"
        )
        pairs = session.execute(MERGE_PAIRS).fetchall()
        if not pairs:
            return
        session.execute("""
            ALTER TABLE m_workspace_drafts
                ALTER CONSTRAINT m_workspace_drafts_topic_uuid_fkey DEFERRABLE;
            ALTER TABLE m_workspace_drafts
                ALTER CONSTRAINT m_workspace_drafts_binding_fkey DEFERRABLE;
            SET CONSTRAINTS ALL DEFERRED;
        """)
        for pair in pairs:
            _merge_stream(session, pair)
        session.execute("""
            UPDATE m_workspace_event_cursors cursor
            SET epoch_generation=gen_random_uuid(),
                pruned_through_epoch_version=current_epoch_version
            WHERE EXISTS (
                SELECT FROM messenger_direct_stream_aliases alias
                JOIN messenger_stream_bindings binding
                  ON binding.project_id=alias.project_id AND binding.stream_uuid=alias.stream_uuid
                WHERE alias.project_id=cursor.project_id AND binding.user_uuid=cursor.user_uuid
            );
            SET CONSTRAINTS ALL IMMEDIATE;
            ALTER TABLE m_workspace_drafts
                ALTER CONSTRAINT m_workspace_drafts_topic_uuid_fkey NOT DEFERRABLE;
            ALTER TABLE m_workspace_drafts
                ALTER CONSTRAINT m_workspace_drafts_binding_fkey NOT DEFERRABLE;
        """)

    def downgrade(self, session):
        # The merge is forward-only. Keep file access scoped to topics and
        # retain both routing maps for re-upgrade.
        _switch_zulip_stream_queries(
            session, "messenger_zulip_streams_v1", "messenger_streams"
        )
        session.execute(
            "DROP FUNCTION messenger_zulip_direct_topic_allowed(uuid,uuid,uuid)"
        )
        session.execute("DROP VIEW messenger_zulip_streams_v1")
        session.execute("""
            ALTER TABLE messenger_direct_zulip_routes
                DROP CONSTRAINT messenger_direct_zulip_routes_stream_fkey,
                DROP CONSTRAINT messenger_direct_zulip_routes_provider_fkey;
            ALTER TABLE messenger_direct_stream_aliases
                DROP CONSTRAINT messenger_direct_stream_aliases_stream_fkey;
            DROP INDEX messenger_plain_direct_pair_idx;
        """)


migration_step = MigrationStep()
