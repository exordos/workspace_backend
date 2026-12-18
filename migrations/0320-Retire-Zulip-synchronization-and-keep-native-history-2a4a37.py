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


def _retire_storage(session):
    # Keep raw observations and undelivered work for offline recovery only.
    # Moving existing relations avoids copying the message history. Detached
    # foreign keys must never cascade back into the live application.
    tables = ", ".join(BRIDGE_TABLES)
    observations = " UNION ALL ".join(f"SELECT FROM {table}" for table in BRIDGE_TABLES)
    if not session.execute(
        "SELECT EXISTS (SELECT FROM m_external_accounts_v2 WHERE lower(btrim(provider))='zulip' "
        f"UNION ALL {observations}) AS used"
    ).fetchone()["used"]:
        session.execute(f"DROP TABLE {tables}")
        session.execute(
            "DROP SEQUENCE IF EXISTS messenger_message_change_revision_seq, "
            "bridge_zulip_v5_flag_change_revision_seq, bridge_zulip_v5_reaction_revision_seq"
        )
        return
    session.execute("""
        CREATE SCHEMA workspace_import_archive;
        REVOKE ALL ON SCHEMA workspace_import_archive FROM PUBLIC;
        CREATE TABLE workspace_import_archive.accounts AS
            SELECT uuid,project_id,owner_user_uuid,provider_uuid,external_account_id
            FROM m_external_accounts_v2 WHERE lower(btrim(provider))='zulip';
    """)
    links = session.execute(
        """
        SELECT format('ALTER TABLE %%s DROP CONSTRAINT %%I',conrelid::regclass,conname) AS ddl
        FROM pg_constraint
        WHERE contype='f' AND connamespace=current_schema()::regnamespace
          AND conrelid::regclass::text=ANY(%s) AND NOT confrelid::regclass::text=ANY(%s)
        """,
        (list(BRIDGE_TABLES), list(BRIDGE_TABLES)),
    ).fetchall()
    for link in links:
        session.execute(link["ddl"])
    for table in BRIDGE_TABLES:
        session.execute(f"ALTER TABLE {table} SET SCHEMA workspace_import_archive")
    for sequence in (
        "messenger_message_change_revision_seq",
        "bridge_zulip_v5_flag_change_revision_seq",
        "bridge_zulip_v5_reaction_revision_seq",
    ):
        session.execute(
            f"ALTER SEQUENCE IF EXISTS {sequence} SET SCHEMA workspace_import_archive"
        )


# These are the only relations that belong exclusively to the retired workers.
# Do not match arbitrary application objects by name or use DROP CASCADE.
BRIDGE_TABLES = (
    "bridge_zulip_v5_channels",
    "bridge_zulip_v5_content_snapshots",
    "bridge_zulip_v5_deliveries",
    "bridge_zulip_v5_file_links",
    "bridge_zulip_v5_files",
    "bridge_zulip_v5_flag_changes",
    "bridge_zulip_v5_message_changes",
    "bridge_zulip_v5_message_contents",
    "bridge_zulip_v5_message_counter_changes",
    "bridge_zulip_v5_message_flags",
    "bridge_zulip_v5_messages",
    "bridge_zulip_v5_reaction_changes",
    "bridge_zulip_v5_reaction_messages",
    "bridge_zulip_v5_reactions",
    "bridge_zulip_v5_topic_changes",
    "bridge_zulip_v5_topic_notifications",
    "bridge_zulip_v5_topics",
    "m_integration_bridge_event_cursors",
    "messenger_direct_zulip_routes",
    "messenger_message_changes",
    "workspace_zulip_label_repairs_0298",
    "zulip_entity_links",
    "zulip_history_accounts",
    "zulip_history_batches",
    "zulip_history_block_receipts",
    "zulip_history_recovery_accounts",
    "zulip_history_recovery_batches",
    "zulip_incoming_attachments",
    "zulip_incoming_events",
    "zulip_incoming_subscriptions",
    "zulip_outgoing_intents",
    "zulip_poll_observations",
)
NATIVE_TABLES = (
    "messenger_streams",
    "messenger_topics",
    "messenger_stream_bindings",
    "messenger_user_topic_bindings",
    "messenger_messages",
    "messenger_message_reaction_facts",
    "m_workspace_files",
)

RETIRE_WRITERS = """
DROP TRIGGER bridge_zulip_v5_hash_message_content ON bridge_zulip_v5_message_contents;
DROP TRIGGER bridge_zulip_v5_skip_reconciliation_message_change ON bridge_zulip_v5_message_changes;
DROP TRIGGER bridge_zulip_v5_track_placement_version ON bridge_zulip_v5_messages;
DROP TRIGGER messenger_capture_sparse_flags ON messenger_user_message_stars;
DROP TRIGGER messenger_capture_sparse_flags ON messenger_user_message_unreads;
DROP TRIGGER messenger_skip_history_counter_update ON messenger_counter_updates;
DROP TRIGGER messenger_skip_zulip_reconciliation_message_change ON messenger_message_changes;
DROP TRIGGER messenger_supplied_content_time ON messenger_messages;
DROP TRIGGER newest_message_first ON bridge_zulip_v5_flag_changes;
DROP TRIGGER newest_message_first ON bridge_zulip_v5_message_changes;
DROP TRIGGER newest_message_first ON bridge_zulip_v5_reaction_changes;
DROP TRIGGER newest_message_first ON messenger_message_changes;
DROP TRIGGER zulip_capture_message_create ON messenger_message_placements;
DROP TRIGGER zulip_capture_message_delete ON messenger_messages;
DROP TRIGGER zulip_capture_message_update ON messenger_messages;
DROP TRIGGER zulip_capture_outgoing ON m_workspace_files;
DROP TRIGGER zulip_capture_outgoing ON messenger_message_reaction_facts;
DROP TRIGGER zulip_capture_outgoing ON messenger_stream_bindings;
DROP TRIGGER zulip_capture_outgoing ON messenger_streams;
DROP TRIGGER zulip_capture_outgoing ON messenger_topics;
DROP TRIGGER zulip_capture_outgoing ON messenger_user_topic_bindings;
DROP TRIGGER zulip_capture_outgoing_delete ON messenger_streams;
DROP TRIGGER zulip_capture_outgoing_delete ON messenger_topics;
DROP TRIGGER zulip_incoming_accounts_changed ON m_external_accounts_v2;
DROP TRIGGER zulip_incoming_events_ready ON zulip_incoming_events;
DROP TRIGGER zulip_outgoing_wakeup ON zulip_outgoing_intents;
DROP VIEW
    bridge_zulip_v5_flag_targets,
    bridge_zulip_v5_message_placement_states,
    bridge_zulip_v5_message_states,
    bridge_zulip_v5_project_user_states,
    bridge_zulip_v5_stream_binding_states,
    bridge_zulip_v5_stream_states,
    bridge_zulip_v5_topic_notification_states,
    bridge_zulip_v5_topic_states,
    messenger_zulip_streams_v1;
DROP FUNCTION
    bridge_zulip_v5_content_source_timestamp,
    bridge_zulip_v5_hash_message_content,
    bridge_zulip_v5_invalidate_history,
    bridge_zulip_v5_mark_message_changed,
    bridge_zulip_v5_mark_topic_changed,
    bridge_zulip_v5_message_created_at,
    bridge_zulip_v5_observe_message_flags,
    bridge_zulip_v5_order_message_change,
    bridge_zulip_v5_requeue_reactions,
    bridge_zulip_v5_route_task,
    bridge_zulip_v5_skip_reconciliation_message_change,
    bridge_zulip_v5_track_account_flags,
    bridge_zulip_v5_track_account_message_changes,
    bridge_zulip_v5_track_account_topic_changes,
    bridge_zulip_v5_track_channel_placement_changes,
    bridge_zulip_v5_track_channel_topic_changes,
    bridge_zulip_v5_track_delivery_flags,
    bridge_zulip_v5_track_history_source,
    bridge_zulip_v5_track_message_changes,
    bridge_zulip_v5_track_message_content_changes,
    bridge_zulip_v5_track_message_topic_changes,
    bridge_zulip_v5_track_placement_version,
    bridge_zulip_v5_track_remote_flags,
    bridge_zulip_v5_track_remote_reactions,
    bridge_zulip_v5_track_topic_notification_changes,
    bridge_zulip_v5_track_topic_notification_owner,
    bridge_zulip_v5_track_topic_notification_snapshot,
    bridge_zulip_v5_wake_changed_account,
    bridge_zulip_v5_wake_realtime,
    messenger_assign_provider_origin,
    messenger_capture_sparse_flags,
    messenger_mark_message_changed,
    messenger_mark_supplied_content_time,
    messenger_mark_zulip_placement_topic_changed,
    messenger_mark_zulip_stream_topics_changed,
    messenger_mark_zulip_user_message_changed,
    messenger_skip_history_counter_update,
    messenger_track_message_changes,
    messenger_track_zulip_membership_message_changes,
    messenger_track_zulip_placement_changes,
    messenger_track_zulip_placement_topic_changes,
    messenger_track_zulip_stream_topic_changes,
    messenger_track_zulip_topic_changes,
    messenger_track_zulip_topic_notification_binding,
    messenger_track_zulip_wildcard_mention_preferences,
    messenger_zulip_direct_topic_allowed,
    zulip_capture_outgoing,
    zulip_direct_message_recipients,
    zulip_incoming_wakeup,
    zulip_outgoing_wakeup,
    zulip_rebind_direct_user,
    zulip_record_content_snapshot;
DROP INDEX messenger_zulip_messages_author_idx, zulip_history_message_ids,
    m_workspace_events_zulip_outbound_candidates_idx;
ALTER TABLE messenger_counter_updates ALTER COLUMN publish_updates SET DEFAULT true;
"""

NATIVE_FUNCTIONS = """
CREATE OR REPLACE FUNCTION messenger_initialize_message_flags() RETURNS trigger
LANGUAGE plpgsql SET enable_seqscan TO off AS $$
BEGIN
    INSERT INTO messenger_user_message_unreads(project_id,user_uuid,placement_uuid,stream_uuid,topic_uuid)
    SELECT binding.project_id,binding.user_uuid,binding.placement_uuid,placement.stream_uuid,placement.topic_uuid
    FROM new_bindings binding
    JOIN messenger_message_placements placement ON placement.project_id=binding.project_id AND placement.uuid=binding.placement_uuid
    -- Keep canonical lookups keyed even if statistics predate this batch.
    JOIN LATERAL (SELECT * FROM messenger_messages
        WHERE project_id=placement.project_id AND uuid=placement.message_uuid LIMIT 1) message ON true
    LEFT JOIN messenger_stream_bindings membership ON membership.project_id=binding.project_id AND membership.user_uuid=binding.user_uuid
        AND membership.stream_uuid=placement.stream_uuid AND membership.active
    WHERE message.author_uuid<>binding.user_uuid AND message.created_at>=membership.membership_started_at
    ORDER BY binding.project_id,binding.user_uuid,binding.placement_uuid
    ON CONFLICT DO NOTHING;
    INSERT INTO messenger_user_message_mentions(project_id,user_uuid,placement_uuid,stream_uuid,topic_uuid)
    SELECT binding.project_id,binding.user_uuid,binding.placement_uuid,placement.stream_uuid,placement.topic_uuid
    FROM new_bindings binding
    JOIN messenger_message_placements placement ON placement.project_id=binding.project_id AND placement.uuid=binding.placement_uuid
    JOIN LATERAL (SELECT * FROM messenger_messages
        WHERE project_id=placement.project_id AND uuid=placement.message_uuid LIMIT 1) message ON true
    JOIN messenger_message_contents contents ON contents.uuid=message.content_uuid
    WHERE contents.workspace_content->>'kind'='markdown'
      AND position('](urn:user:'||binding.user_uuid::text||')' IN lower(contents.workspace_content->>'content'))>0
    ORDER BY binding.project_id,binding.user_uuid,binding.placement_uuid
    ON CONFLICT DO NOTHING;
    INSERT INTO messenger_counter_updates(project_id,user_uuid,stream_uuid,topic_uuid)
    SELECT DISTINCT binding.project_id,binding.user_uuid,placement.stream_uuid,placement.topic_uuid
    FROM new_bindings binding JOIN messenger_message_placements placement
      ON placement.project_id=binding.project_id AND placement.uuid=binding.placement_uuid ORDER BY 1,2,4
    ON CONFLICT(project_id,user_uuid,topic_uuid) DO UPDATE SET stream_uuid=EXCLUDED.stream_uuid,revision=EXCLUDED.revision,
        publish_updates=messenger_counter_updates.publish_updates OR EXCLUDED.publish_updates,next_retry_at=NULL;
    PERFORM pg_notify('workspace_counters','');
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION messenger_queue_counters(p_project uuid, p_user uuid, p_stream uuid, p_topic uuid, p_publish boolean DEFAULT NULL::boolean)
 RETURNS void
 LANGUAGE sql
AS $$
    INSERT INTO messenger_counter_updates(project_id,user_uuid,stream_uuid,topic_uuid,publish_updates)
    VALUES(p_project,p_user,p_stream,p_topic,COALESCE(p_publish,true))
    ON CONFLICT(project_id,user_uuid,topic_uuid) DO UPDATE
        SET stream_uuid=EXCLUDED.stream_uuid,revision=EXCLUDED.revision,publish_updates=messenger_counter_updates.publish_updates OR EXCLUDED.publish_updates,next_retry_at=NULL;
    SELECT pg_notify('workspace_counters','');
$$;

CREATE OR REPLACE FUNCTION messenger_track_content_version()
 RETURNS trigger
 LANGUAGE plpgsql
AS $$
DECLARE
    previous_workspace jsonb;
    next_workspace jsonb;
BEGIN
    IF TG_OP='INSERT' THEN
        NEW.content_revision := 1;
        NEW.content_updated_at := COALESCE(NEW.content_updated_at,NEW.updated_at);
    ELSE
        SELECT workspace_content INTO previous_workspace
            FROM messenger_message_contents WHERE uuid=OLD.content_uuid;
        SELECT workspace_content INTO next_workspace
            FROM messenger_message_contents WHERE uuid=NEW.content_uuid;
        NEW.content_revision := OLD.content_revision;
        IF NEW.content_uuid IS DISTINCT FROM OLD.content_uuid THEN
            NEW.content_revision := OLD.content_revision+1;
        END IF;
        IF next_workspace IS DISTINCT FROM previous_workspace THEN
            IF (NEW.content_updated_at IS NULL OR NEW.content_updated_at IS NOT DISTINCT FROM OLD.content_updated_at)
               AND current_setting('workspace.projected_message_content',true)
                   IS DISTINCT FROM (NEW.project_id::text || ':' || NEW.uuid::text) THEN
                NEW.content_updated_at := statement_timestamp() AT TIME ZONE 'UTC';
            END IF;
        END IF;
        NEW.content_updated_at := COALESCE(NEW.content_updated_at,OLD.content_updated_at);
    END IF;
    RETURN NEW;
END;
$$;
"""

# The old file ACL depended on the provider shared by a direct topic and a file.
# Store the same scope before clearing provenance. An empty array grants nobody access.
PRESERVE_ACCESS = """
ALTER TABLE m_workspace_files ADD COLUMN access_topic_uuids uuid[];
UPDATE m_workspace_files f SET access_topic_uuids=ARRAY(
    SELECT t.uuid FROM messenger_topics t
    WHERE (t.project_id,t.stream_uuid,t.provider_uuid)=(f.project_id,f.stream_uuid,f.provider_uuid)
      AND t.source_name='zulip' AND t.deleted_at IS NULL
)
FROM messenger_streams s WHERE (s.project_id,s.uuid)=(f.project_id,f.stream_uuid)
    AND s.private AND s.direct_user_uuid IS NOT NULL AND f.acl_mode='stream' AND f.source_name='zulip';

ALTER TABLE messenger_topics ADD COLUMN restricted_history boolean NOT NULL DEFAULT false;
UPDATE messenger_topics t SET restricted_history=true FROM messenger_streams s
WHERE (s.project_id,s.uuid)=(t.project_id,t.stream_uuid) AND s.private
  AND s.direct_user_uuid IS NOT NULL AND t.source_name='zulip';

-- Importers used different placement UUIDs. Preserve the explicit audience
-- of every placement of an imported message before removing provenance.
ALTER TABLE messenger_message_placements ADD COLUMN restricted_history boolean NOT NULL DEFAULT false;
UPDATE messenger_message_placements p SET restricted_history=true FROM messenger_messages m
WHERE (p.project_id,p.message_uuid)=(m.project_id,m.uuid) AND m.source_name='zulip';

-- Topic summaries are shared, even with members who cannot see old placements.
-- Invalidate derived text and claims before any new worker can publish them.
UPDATE messenger_topics t SET summary=NULL, summary_last_message_uuid=NULL
WHERE (t.summary IS NOT NULL OR t.summary_last_message_uuid IS NOT NULL)
  AND EXISTS (SELECT FROM messenger_message_placements p
              WHERE (p.project_id,p.topic_uuid)=(t.project_id,t.uuid) AND p.restricted_history);
UPDATE m_workspace_topic_summary_jobs j SET boundary_message_uuid=NULL, claim_token=NULL
WHERE EXISTS (SELECT FROM messenger_message_placements p
              WHERE (p.project_id,p.topic_uuid)=(j.project_id,j.topic_uuid) AND p.restricted_history);
UPDATE messenger_publication_outbox o SET
    payload = payload || '{"summary":null,"summary_last_message_uuid":null,"summary_has_new_messages":null}',
    recipient_payloads = CASE WHEN jsonb_typeof(recipient_payloads)='object' THEN
        COALESCE((SELECT jsonb_object_agg(key,value - ARRAY[
            'summary','summary_last_message_uuid','summary_has_new_messages'
        ]) FROM jsonb_each(recipient_payloads)), '{}'::jsonb)
        ELSE recipient_payloads END
WHERE o.kind IN ('topic.created','topic.updated')
  AND EXISTS (SELECT FROM messenger_message_placements p
              WHERE (p.project_id,p.topic_uuid)=(o.project_id,o.entity_uuid) AND p.restricted_history);

-- Keep the user's mute/follow choice. Only unread classification depended
-- on the old stream origin. Recount it without sending migration-time pushes.
SELECT messenger_queue_counters(t.project_id,b.user_uuid,t.stream_uuid,t.uuid,false)
FROM messenger_user_topic_bindings b
JOIN messenger_topics t ON (t.project_id,t.uuid)=(b.project_id,b.topic_uuid)
JOIN messenger_streams s ON (s.project_id,s.uuid)=(t.project_id,t.stream_uuid)
WHERE s.source_name='zulip' AND b.notification_mode IN ('mute','unmute')
  AND b.unread_count>0;

"""

# Rebuild projections with the same joins, visibility filters and ordering.
# PostgreSQL cannot drop a column through CREATE OR REPLACE VIEW.
DROP_VIEWS = """
DROP VIEW m_workspace_visible_files_v1,
    messenger_topic_messages_v1,
    messenger_api_message_page_candidates_v1,
    messenger_api_user_messages_v1,
    messenger_api_message_reactions_v1,
    messenger_api_stream_bindings_v1,
    messenger_api_user_topics_v1,
    messenger_api_user_streams_v1,
    messenger_messages_with_content_v1;
"""

NATIVE_VIEWS = """
CREATE VIEW messenger_messages_with_content_v1 AS
 SELECT message.uuid,
    message.project_id,
    message.legacy_public_uuid,
    message.author_uuid,
    contents.workspace_content AS payload,
    message.reactions,
    message.reaction_users,
    message.ingest_sequence,
    message.created_at,
    message.updated_at,
    message.deleted_at,
    contents.workspace_content_hash AS content_hash,
    message.content_updated_at
   FROM messenger_messages message
     JOIN messenger_message_contents contents ON contents.uuid = message.content_uuid;

CREATE VIEW messenger_api_user_streams_v1 AS
 SELECT stream.uuid,
    binding.user_uuid,
        CASE
            WHEN stream.private THEN COALESCE(NULLIF(btrim((COALESCE(peer.first_name, ''::character varying)::text || ' '::text) || COALESCE(peer.last_name, ''::character varying)::text), ''::text), peer.username::text, stream.name::text)::character varying
            ELSE stream.name
        END::character varying(2048) AS name,
    stream.description,
    stream.project_id,
    stream.created_at,
    stream.updated_at,
    stream.owner_uuid AS owner,
    binding.role,
    binding.notification_mode,
    binding.unread_count,
    binding.active_unread_count,
    binding.passive_unread_count,
    stream.invite_only,
    stream.announce,
    stream.private,
    stream.is_archived,
        CASE
            WHEN stream.direct_user_uuid IS NULL THEN NULL::uuid
            WHEN binding.user_uuid = stream.owner_uuid THEN stream.direct_user_uuid
            ELSE stream.owner_uuid
        END AS direct_user_uuid,
    stream.private_index,
    stream.color,
    ( SELECT last_message.placement_uuid
           FROM messenger_stream_last_messages last_message
          WHERE last_message.project_id = stream.project_id AND last_message.stream_uuid = stream.uuid) AS last_message_uuid,
    stream.default_topic_uuid,
    stream.deleted_at,
    true AS visible,
    stream.encryption,
    stream.current_encryption_key_uuid,
    stream.allow_key_sharing_by_holders
   FROM messenger_stream_bindings binding
     JOIN messenger_streams stream ON stream.project_id = binding.project_id AND stream.uuid = binding.stream_uuid
     LEFT JOIN m_workspace_users peer ON peer.uuid =
        CASE
            WHEN stream.private AND stream.direct_user_uuid IS NOT NULL AND stream.owner_uuid = binding.user_uuid THEN stream.direct_user_uuid
            WHEN stream.private AND stream.direct_user_uuid IS NOT NULL THEN stream.owner_uuid
            ELSE NULL::uuid
        END
  WHERE binding.active;

-- A direct chat can contain historical topics visible to only one member.
-- Keep those topics readable by their owners, but never default a send there.
CREATE VIEW messenger_shared_direct_topics_v1 AS
SELECT t.project_id,t.stream_uuid,t.uuid,t.created_at FROM messenger_topics t
JOIN messenger_streams s ON (s.project_id,s.uuid)=(t.project_id,t.stream_uuid)
WHERE s.private AND s.direct_user_uuid IS NOT NULL AND t.deleted_at IS NULL
  AND NOT EXISTS (
      SELECT FROM messenger_stream_bindings member
      LEFT JOIN messenger_user_topic_bindings b
        ON b.project_id=member.project_id AND b.user_uuid=member.user_uuid
       AND b.topic_uuid=t.uuid
      WHERE member.project_id=t.project_id AND member.stream_uuid=t.stream_uuid
        AND member.active AND b.uuid IS NULL
  );

-- Existing clients can go directly from a catalog snapshot to sending a
-- message. Repair one-sided defaults before serving the first snapshot.
WITH repair AS MATERIALIZED (
    SELECT s.project_id,s.uuid AS stream_uuid,shared.uuid AS replacement
    FROM messenger_streams s
    JOIN messenger_topics current_topic
      ON (current_topic.project_id,current_topic.uuid)=(s.project_id,s.default_topic_uuid)
    LEFT JOIN LATERAL (
        SELECT uuid FROM messenger_shared_direct_topics_v1 t
        WHERE t.project_id=s.project_id AND t.stream_uuid=s.uuid
        ORDER BY (t.uuid=s.default_topic_uuid) DESC,t.created_at,t.uuid LIMIT 1
    ) shared ON TRUE
    WHERE current_topic.restricted_history AND s.deleted_at IS NULL
      AND shared.uuid IS DISTINCT FROM s.default_topic_uuid
), created AS (
    INSERT INTO messenger_topics (uuid,project_id,stream_uuid,name)
    SELECT gen_random_uuid(),project_id,stream_uuid,'General Topic'
    FROM repair WHERE replacement IS NULL
    RETURNING project_id,stream_uuid,uuid
), bound AS (
    INSERT INTO messenger_user_topic_bindings (uuid,project_id,user_uuid,topic_uuid)
    SELECT messenger_uuid_v5(t.uuid,b.user_uuid::text),t.project_id,b.user_uuid,t.uuid
    FROM created t JOIN messenger_stream_bindings b USING (project_id,stream_uuid)
    WHERE b.active
)
UPDATE messenger_streams s SET default_topic_uuid=COALESCE(r.replacement,c.uuid)
FROM repair r LEFT JOIN created c USING (project_id,stream_uuid)
WHERE (s.project_id,s.uuid)=(r.project_id,r.stream_uuid);

CREATE VIEW messenger_api_user_topics_v1 AS
 SELECT topic.uuid,
    binding.user_uuid,
    topic.project_id,
    topic.created_at,
    topic.updated_at,
    topic.name,
    topic.stream_uuid,
    topic.color,
    ( SELECT last_message.placement_uuid
           FROM messenger_topic_last_messages last_message
          WHERE last_message.project_id = topic.project_id AND last_message.topic_uuid = topic.uuid) AS last_message_uuid,
    binding.unread_count,
    binding.active_unread_count,
    binding.passive_unread_count,
    stream.default_topic_uuid = topic.uuid AS is_default,
    topic.is_done,
    binding.notification_mode,
    topic.summary,
    topic.summary_last_message_uuid,
    binding.summary_has_new_messages,
    topic.summary_enabled,
    topic.summary_system_prompt,
    topic.summary_reasoning_effort,
    COALESCE(topic.deleted_at, stream.deleted_at) AS deleted_at,
    COALESCE(topic.deleted_at, stream.deleted_at) IS NULL AS visible
   FROM messenger_user_topic_bindings binding
     JOIN messenger_topics topic ON topic.project_id = binding.project_id AND topic.uuid = binding.topic_uuid
     JOIN messenger_streams stream ON stream.project_id = topic.project_id AND stream.uuid = topic.stream_uuid
     JOIN messenger_stream_bindings membership ON membership.project_id = topic.project_id AND membership.user_uuid = binding.user_uuid AND membership.stream_uuid = topic.stream_uuid AND membership.active;

CREATE VIEW messenger_api_stream_bindings_v1 AS
 SELECT target.uuid,
    viewer.project_id,
    viewer.user_uuid AS viewer_user_uuid,
    target.stream_uuid,
    target.user_uuid,
    target.who_uuid,
    target.role,
    target.notification_mode,
    target.notification_updated_at,
    target.created_at,
    target.updated_at,
    stream.deleted_at,
    true AS visible
   FROM messenger_stream_bindings viewer
     JOIN messenger_stream_bindings target ON target.project_id = viewer.project_id AND target.stream_uuid = viewer.stream_uuid AND target.active
     JOIN messenger_streams stream ON stream.project_id = viewer.project_id AND stream.uuid = viewer.stream_uuid
  WHERE viewer.active;

CREATE VIEW messenger_api_message_reactions_v1 AS
 SELECT fact.uuid,
    fact.project_id,
    binding.user_uuid AS viewer_user_uuid,
    fact.placement_uuid AS message_uuid,
    fact.user_uuid,
    fact.emoji_name,
    fact.created_at,
    fact.updated_at,
    COALESCE(message.deleted_at, stream.deleted_at) AS deleted_at,
    COALESCE(message.deleted_at, stream.deleted_at) IS NULL AS visible
   FROM messenger_message_reaction_facts fact
     JOIN messenger_messages_with_content_v1 message ON message.project_id = fact.project_id AND message.uuid = fact.canonical_message_uuid
     JOIN messenger_user_message_bindings binding ON binding.project_id = fact.project_id AND binding.placement_uuid = fact.placement_uuid
     JOIN messenger_message_placements placement ON placement.project_id = fact.project_id AND placement.uuid = fact.placement_uuid
     JOIN messenger_stream_bindings membership ON membership.project_id = fact.project_id AND membership.user_uuid = binding.user_uuid AND membership.stream_uuid = placement.stream_uuid AND membership.active
     JOIN messenger_streams stream ON stream.project_id = placement.project_id AND stream.uuid = placement.stream_uuid;

CREATE VIEW messenger_api_user_messages_v1 AS
 SELECT binding.uuid AS binding_uuid,
    binding.placement_uuid AS uuid,
    message.uuid AS canonical_message_uuid,
    binding.user_uuid,
    binding.project_id,
    message.created_at,
    message.updated_at,
    placement.stream_uuid,
    placement.topic_uuid,
    message.payload,
    message.author_uuid,
    unread.placement_uuid IS NULL AS read,
    pin.placement_uuid IS NOT NULL AS pinned,
    star.placement_uuid IS NOT NULL AS starred,
    message.author_uuid = binding.user_uuid AS is_own,
    mention.placement_uuid IS NOT NULL AS mentioned,
    message.reactions,
    message.reaction_users,
    COALESCE(message.deleted_at, stream.deleted_at, topic.deleted_at) AS deleted_at,
    COALESCE(message.deleted_at, stream.deleted_at, topic.deleted_at) IS NULL AS visible,
    membership.membership_generation
   FROM messenger_user_message_bindings binding
     LEFT JOIN messenger_user_message_mentions mention ON mention.project_id = binding.project_id AND mention.user_uuid = binding.user_uuid AND mention.placement_uuid = binding.placement_uuid
     LEFT JOIN messenger_user_message_unreads unread ON unread.project_id = binding.project_id AND unread.user_uuid = binding.user_uuid AND unread.placement_uuid = binding.placement_uuid
     LEFT JOIN messenger_user_message_pins pin ON pin.project_id = binding.project_id AND pin.user_uuid = binding.user_uuid AND pin.placement_uuid = binding.placement_uuid
     LEFT JOIN messenger_user_message_stars star ON star.project_id = binding.project_id AND star.user_uuid = binding.user_uuid AND star.placement_uuid = binding.placement_uuid
     JOIN LATERAL ( SELECT messenger_message_placements.uuid,
            messenger_message_placements.project_id,
            messenger_message_placements.legacy_public_uuid,
            messenger_message_placements.message_uuid,
            messenger_message_placements.stream_uuid,
            messenger_message_placements.topic_uuid,
            messenger_message_placements.created_at,
            messenger_message_placements.updated_at
           FROM messenger_message_placements
          WHERE messenger_message_placements.project_id = binding.project_id AND messenger_message_placements.uuid = binding.placement_uuid
         LIMIT 1) placement ON true
     JOIN LATERAL ( SELECT messenger_messages_with_content_v1.uuid,
            messenger_messages_with_content_v1.project_id,
            messenger_messages_with_content_v1.legacy_public_uuid,
            messenger_messages_with_content_v1.author_uuid,
            messenger_messages_with_content_v1.payload,
            messenger_messages_with_content_v1.reactions,
            messenger_messages_with_content_v1.reaction_users,
            messenger_messages_with_content_v1.ingest_sequence,
            messenger_messages_with_content_v1.created_at,
            messenger_messages_with_content_v1.updated_at,
            messenger_messages_with_content_v1.deleted_at,
            messenger_messages_with_content_v1.content_hash,
            messenger_messages_with_content_v1.content_updated_at
           FROM messenger_messages_with_content_v1
          WHERE messenger_messages_with_content_v1.project_id = placement.project_id AND messenger_messages_with_content_v1.uuid = placement.message_uuid
         LIMIT 1) message ON true
     JOIN messenger_stream_bindings membership ON membership.project_id = binding.project_id AND membership.user_uuid = binding.user_uuid AND membership.stream_uuid = placement.stream_uuid AND membership.active
     JOIN messenger_streams stream ON stream.project_id = placement.project_id AND stream.uuid = placement.stream_uuid
     JOIN messenger_topics topic ON topic.project_id = placement.project_id AND topic.uuid = placement.topic_uuid;

CREATE VIEW messenger_api_message_page_candidates_v1 AS
 SELECT binding.uuid AS binding_uuid,
    binding.placement_uuid AS uuid,
    message.uuid AS canonical_message_uuid,
    binding.user_uuid,
    binding.project_id,
    binding.preview_created_at AS created_at,
    message.updated_at,
    binding.preview_stream_uuid AS stream_uuid,
    binding.preview_topic_uuid AS topic_uuid,
    ( SELECT contents.workspace_content
           FROM messenger_message_contents contents
          WHERE contents.uuid = message.content_uuid) AS payload,
    message.author_uuid,
    unread.placement_uuid IS NULL AS read,
    pin.placement_uuid IS NOT NULL AS pinned,
    star.placement_uuid IS NOT NULL AS starred,
    message.author_uuid = binding.user_uuid AS is_own,
    mention.placement_uuid IS NOT NULL AS mentioned,
    message.reactions,
    message.reaction_users,
    COALESCE(message.deleted_at, stream.deleted_at, topic.deleted_at) AS deleted_at,
    COALESCE(message.deleted_at, stream.deleted_at, topic.deleted_at) IS NULL AS visible,
    membership.membership_generation
   FROM messenger_user_message_bindings binding
     LEFT JOIN messenger_user_message_mentions mention ON mention.project_id = binding.project_id AND mention.user_uuid = binding.user_uuid AND mention.placement_uuid = binding.placement_uuid
     LEFT JOIN messenger_user_message_unreads unread ON unread.project_id = binding.project_id AND unread.user_uuid = binding.user_uuid AND unread.placement_uuid = binding.placement_uuid
     LEFT JOIN messenger_user_message_pins pin ON pin.project_id = binding.project_id AND pin.user_uuid = binding.user_uuid AND pin.placement_uuid = binding.placement_uuid
     LEFT JOIN messenger_user_message_stars star ON star.project_id = binding.project_id AND star.user_uuid = binding.user_uuid AND star.placement_uuid = binding.placement_uuid
     JOIN messenger_messages message ON message.uuid = binding.preview_message_uuid AND (message.project_id = ANY (ARRAY[binding.project_id]))
     JOIN messenger_stream_bindings membership ON membership.project_id = binding.project_id AND membership.user_uuid = binding.user_uuid AND membership.stream_uuid = binding.preview_stream_uuid AND membership.active
     JOIN messenger_streams stream ON stream.project_id = binding.project_id AND stream.uuid = binding.preview_stream_uuid
     JOIN messenger_topics topic ON topic.project_id = binding.project_id AND topic.uuid = binding.preview_topic_uuid;

CREATE VIEW messenger_topic_messages_v1 AS
 SELECT placement.uuid,
    placement.project_id,
    placement.stream_uuid,
    placement.topic_uuid,
    message.author_uuid AS user_uuid,
    message.payload,
    message.created_at,
    message.updated_at
   FROM messenger_message_placements placement
     JOIN messenger_messages_with_content_v1 message ON message.project_id = placement.project_id AND message.uuid = placement.message_uuid
     JOIN messenger_topics topic ON topic.project_id = placement.project_id AND topic.uuid = placement.topic_uuid
     JOIN messenger_streams stream ON stream.project_id = placement.project_id AND stream.uuid = placement.stream_uuid
  WHERE NOT placement.restricted_history;

CREATE VIEW m_workspace_visible_files_v1 AS
 SELECT files.uuid,
    files.project_id,
    files.name,
    files.description,
    files.user_uuid,
    files.stream_uuid,
    files.content_type,
    files.size_bytes,
    files.hash,
    files.created_at,
    files.updated_at,
    files.storage_type,
    files.storage_id,
    files.storage_object_id,
    files.acl_mode,
    bindings.user_uuid AS viewer_user_uuid
   FROM m_workspace_files files
     JOIN messenger_stream_bindings bindings ON bindings.project_id = files.project_id AND bindings.stream_uuid = files.stream_uuid
     JOIN messenger_streams stream ON stream.project_id = files.project_id AND stream.uuid = files.stream_uuid
  WHERE files.acl_mode = 'stream'::text AND bindings.active AND stream.deleted_at IS NULL AND (files.access_topic_uuids IS NULL OR (EXISTS ( SELECT 1
           FROM messenger_topics topic
             JOIN messenger_user_topic_bindings member ON member.project_id = topic.project_id AND member.topic_uuid = topic.uuid
          WHERE topic.project_id = files.project_id AND topic.stream_uuid = files.stream_uuid AND (topic.uuid = ANY (files.access_topic_uuids)) AND topic.deleted_at IS NULL AND member.user_uuid = bindings.user_uuid)))
UNION
 SELECT files.uuid,
    files.project_id,
    files.name,
    files.description,
    files.user_uuid,
    files.stream_uuid,
    files.content_type,
    files.size_bytes,
    files.hash,
    files.created_at,
    files.updated_at,
    files.storage_type,
    files.storage_id,
    files.storage_object_id,
    files.acl_mode,
    files.user_uuid AS viewer_user_uuid
   FROM m_workspace_files files
  WHERE files.acl_mode = 'owner'::text
UNION
 SELECT files.uuid,
    files.project_id,
    files.name,
    files.description,
    files.user_uuid,
    files.stream_uuid,
    files.content_type,
    files.size_bytes,
    files.hash,
    files.created_at,
    files.updated_at,
    files.storage_type,
    files.storage_id,
    files.storage_object_id,
    files.acl_mode,
    NULL::uuid AS viewer_user_uuid
   FROM m_workspace_files files
  WHERE files.acl_mode = 'public'::text;
"""

SNAPSHOT_DELETE = """
CREATE OR REPLACE FUNCTION messenger_snapshot_delete()
 RETURNS trigger
 LANGUAGE plpgsql
AS $$
DECLARE
    placement record;
    payload jsonb;
    stream_ uuid;
    kind_ text := TG_ARGV[0];
BEGIN
    IF kind_='message' THEN
        INSERT INTO messenger_message_delete_tombstones(project_id,canonical_message_uuid,ingest_sequence)
        VALUES(OLD.project_id,OLD.uuid,OLD.ingest_sequence) ON CONFLICT DO NOTHING;
        -- Parent deletion already delivers its own control event. The compact
        -- marker still prevents a stale import from recreating the child.
        IF pg_trigger_depth()>1 OR current_setting('workspace.delete_cutover',true)='on' THEN RETURN OLD; END IF;
        FOR placement IN SELECT uuid,stream_uuid,topic_uuid FROM messenger_message_placements
            WHERE project_id=OLD.project_id AND message_uuid=OLD.uuid ORDER BY uuid
        LOOP
            -- Pointer locks precede dirty counter rows, matching placement
            -- cleanup. Read recipients still need summary/cache invalidation.
            PERFORM messenger_repair_last_message(OLD.project_id,placement.stream_uuid,placement.topic_uuid,placement.uuid);
            PERFORM messenger_queue_counters(OLD.project_id,access.user_uuid,placement.stream_uuid,placement.topic_uuid)
            FROM messenger_user_message_bindings access
            WHERE access.project_id=OLD.project_id AND access.placement_uuid=placement.uuid
            ORDER BY access.user_uuid;
            payload := jsonb_build_object('source_kind','message.deleted' ,'placement',to_jsonb(placement),
                'canonical_message_uuid',OLD.uuid,'message_created_at',OLD.created_at,'author_uuid',OLD.author_uuid)
                || messenger_delete_audience(OLD.project_id,placement.stream_uuid,placement.uuid);
            INSERT INTO messenger_domain_outbox_events(uuid,project_id,event_kind,scope_kind,scope_key,payload)
            VALUES(gen_random_uuid(),OLD.project_id,'delivery_snapshot_event','message',OLD.project_id::text||':'||OLD.uuid::text,payload);
        END LOOP;
    ELSE
        stream_ := CASE WHEN kind_='stream' THEN OLD.uuid ELSE (to_jsonb(OLD)->>'stream_uuid')::uuid END;
        IF pg_trigger_depth()=1 AND current_setting('workspace.delete_cutover',true) IS DISTINCT FROM 'on' THEN
            payload := jsonb_build_object('source_kind',kind_||'.deleted','stream_uuid',stream_)
                || messenger_delete_audience(OLD.project_id,stream_);
            IF kind_='topic' THEN payload:=payload||jsonb_build_object('topic_uuid',OLD.uuid); END IF;
            INSERT INTO messenger_domain_outbox_events(uuid,project_id,event_kind,scope_kind,scope_key,payload)
            VALUES(gen_random_uuid(),OLD.project_id,'delivery_snapshot_event',kind_,OLD.project_id::text||':'||OLD.uuid::text,payload);
        END IF;
        IF kind_='stream' AND pg_trigger_depth()=1 THEN
            -- Custom links disappear in the cascade. Queue their final folder
            -- snapshots now, including streams with no remaining topic scopes.
            WITH audience AS (
                SELECT user_uuid FROM messenger_stream_bindings
                WHERE project_id=OLD.project_id AND stream_uuid=OLD.uuid AND active
            ), folders AS (
                SELECT user_uuid,unnest(ARRAY['00000000-0000-0000-0000-000000000000'::uuid,
                    CASE WHEN OLD.private THEN '00000000-0000-0000-0000-000000000001'::uuid
                         ELSE '00000000-0000-0000-0000-000000000002'::uuid END]) AS folder_uuid
                FROM audience
                UNION
                SELECT item.user_uuid,item.folder_uuid FROM messenger_folder_items item
                JOIN audience ON audience.user_uuid=item.user_uuid
                WHERE item.project_id=OLD.project_id AND item.stream_uuid=OLD.uuid
            )
            INSERT INTO messenger_domain_outbox_events(uuid,project_id,event_kind,scope_kind,scope_key,payload)
            SELECT gen_random_uuid(),OLD.project_id,'folder_projection','user-folder',
                OLD.project_id::text||':'||user_uuid::text||':'||folder_uuid::text,
                jsonb_build_object('source_kind','stream.deleted','user_uuid',user_uuid,
                    'stream_uuid',OLD.uuid,'folder_uuid',folder_uuid)
            FROM folders ORDER BY user_uuid,folder_uuid;
        END IF;
    END IF;
    RETURN OLD;
END $$;
"""


class MigrationStep(migrations.AbstractMigrationStep):
    def __init__(self):
        self._depends = ["0319-Store-Messenger-reports-160544.py"]

    @property
    def migration_id(self):
        return "2a4a374a-33a0-4ab7-96f4-0beb84b60cb5"

    @property
    def is_manual(self):
        return False

    def upgrade(self, session):
        session.execute(RETIRE_WRITERS)
        session.execute(NATIVE_FUNCTIONS)
        session.execute(PRESERVE_ACCESS)
        _retire_storage(session)
        session.execute(SNAPSHOT_DELETE)
        session.execute(DROP_VIEWS)
        # Dropping the metadata columns in place keeps UUIDs, content,
        # authors, timestamps, placements, votes and per-user flags intact.
        for table in NATIVE_TABLES:
            session.execute(f"""
                ALTER TABLE {table} DROP COLUMN source_name,
                    DROP COLUMN provider_uuid, DROP COLUMN provider_identity,
                    DROP COLUMN status
            """)
        session.execute(
            "ALTER TABLE workspace_streams DROP COLUMN source_name, DROP COLUMN source"
        )
        session.execute(NATIVE_VIEWS)
        session.execute("""
            UPDATE m_workspace_users SET source='native' WHERE source='zulip';
            DELETE FROM m_external_accounts_v2 WHERE lower(btrim(provider))='zulip';
            ALTER TABLE m_external_accounts_v2 ADD CONSTRAINT retired_chat_provider
                CHECK (lower(btrim(provider)) <> 'zulip');
            -- Already published epochs are fenced by the cursor rotation below.
            -- Clean only unpublished chat envelopes, without touching content or
            -- dropping unrelated fields (e.g. the status of a calendar or user).
            WITH retired(keys) AS (VALUES (ARRAY[
                'source_name','source','provider_uuid','provider_identity','status',
                'old_source_name','old_source','old_provider_uuid','old_provider_identity',
                'delivery','delivery_class','notification_eligible'
            ]))
            UPDATE messenger_publication_outbox o SET
                payload = CASE WHEN kind='stream_bindings.created' THEN
                    jsonb_set(payload,'{items}', COALESCE((
                        SELECT jsonb_agg(item - keys ORDER BY position)
                        FROM jsonb_array_elements(payload->'items') WITH ORDINALITY AS i(item,position)
                    ), '[]'::jsonb)) ELSE payload - keys END,
                recipient_payloads = CASE WHEN jsonb_typeof(recipient_payloads)='object' THEN
                    COALESCE((SELECT jsonb_object_agg(key,value - keys)
                              FROM jsonb_each(recipient_payloads)), '{}'::jsonb)
                    ELSE recipient_payloads END
            FROM retired
            WHERE split_part(o.kind,'.',1) IN (
                'message','message_reaction','stream','stream_binding','stream_bindings','topic','file'
            );
            UPDATE messenger_publication_outbox SET payload=payload || '{"source":"native"}'
            WHERE kind='user.updated' AND payload->>'source'='zulip';
            UPDATE m_workspace_event_cursors SET epoch_generation=gen_random_uuid(),
                pruned_through_epoch_version=current_epoch_version;
        """)

    def downgrade(self, session):
        raise RuntimeError("Restore the pre-cutover backup to resume synchronization")


migration_step = MigrationStep()
