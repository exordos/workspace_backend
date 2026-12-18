# Copyright 2026 Genesis Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

"""Messenger v2 store behind the unchanged Workspace v1 HTTP contract."""

import contextlib
import datetime
import hashlib
import json
import logging
import typing
import uuid as sys_uuid

from restalchemy.common import contexts
from restalchemy.common import exceptions as ra_exceptions
from restalchemy.dm import filters as dm_filters
from restalchemy.storage.sql import filters as sql_filters

from workspace.common import emoji, mutation_journal_opts
from workspace.messenger_api import events as messenger_events
from workspace.messenger_api import exceptions as messenger_exceptions
from workspace.messenger_api import file_storage, message_flags
from workspace.messenger_api.api import (
    poll_reads,
    poll_store,
    resource_projection,
    sql_canonical_store,
)
from workspace.messenger_api.api import store as api_store
from workspace.messenger_api.dm import (
    base,
    helpers,
    message_payloads,
    models,
    polls,
    v2_models,
)

LOG = logging.getLogger(__name__)


SELECT_MESSAGE_PAGE_SQL = f"""
WITH page AS MATERIALIZED (
    SELECT uuid,created_at FROM messenger_api_message_page_candidates_v1
    WHERE {{predicate}}
    ORDER BY created_at {{direction}},uuid {{direction}} LIMIT %s
)
SELECT message.*, {poll_reads.PAGE_SNAPSHOT_SQL} FROM page
CROSS JOIN LATERAL (
    SELECT * FROM messenger_api_user_messages_v1
    WHERE uuid=page.uuid AND {{predicate}} LIMIT 1
) message
ORDER BY page.created_at {{direction}},page.uuid {{direction}}
"""


CORE_RESOURCE_MODELS: dict[str, typing.Any] = {
    "folders": v2_models.WorkspaceUserFolder,
    "folder_items": v2_models.WorkspaceUserFolderItem,
    "streams": v2_models.WorkspaceUserStream,
    "stream_bindings": v2_models.WorkspaceStreamBindingView,
    "stream_topics": v2_models.WorkspaceUserTopic,
    "messages": v2_models.WorkspaceUserMessage,
    "message_reactions": v2_models.WorkspaceMessageReactionView,
}
CORE_RESOURCES = frozenset(CORE_RESOURCE_MODELS)
_INTERNAL_FIELDS = {
    "membership_generation",
    "binding_uuid",
    "canonical_message_uuid",
    "viewer_user_uuid",
    "private_index",
    "deleted_at",
    "visible",
}


def _public_fields(row: typing.Any, resource: str) -> dict[str, typing.Any]:
    result = resource_projection.as_dict(row, resource)
    for name in _INTERNAL_FIELDS:
        result.pop(name, None)
    if resource == "streams":
        result.setdefault("current_encryption_key_uuid", None)
    return result


def _public_rows(
    rows: typing.Iterable[typing.Any], resource: str
) -> list[dict[str, typing.Any]]:
    values = [_public_fields(row, resource) for row in rows]
    if resource == "messages":
        return poll_reads.hydrate(None, values)
    return values


def _public(row: typing.Any, resource: str) -> dict[str, typing.Any]:
    values = _public_rows([row], resource)
    if not values:
        raise ra_exceptions.ResourceNotFoundError(resource=resource, path=str(row.uuid))
    return values[0]


class MessengerV2Store(sql_canonical_store.SQLCanonicalMessengerStore):
    """Use the v2 canonical schema for native Messenger resources."""

    def _canonical_direct_stream(self, stream_uuid: object) -> object:
        row = (
            contexts.Context()
            .get_session()
            .execute(
                "SELECT stream_uuid FROM messenger_direct_stream_aliases "
                "WHERE project_id=%s AND old_uuid=%s",
                (self.project_uuid, stream_uuid),
            )
            .fetchone()
        )
        return row["stream_uuid"] if row is not None else stream_uuid

    def _v2_scope_filters(
        self,
        resource: str,
        filters: dict[str, typing.Any],
    ) -> typing.Any:
        result = filters.copy()
        stream = result.get("stream_uuid")
        if isinstance(stream, dm_filters.EQ):
            result["stream_uuid"] = dm_filters.EQ(
                self._canonical_direct_stream(stream.value)
            )
        model = CORE_RESOURCE_MODELS[resource]
        properties = model.properties.properties
        if "project_id" in properties:
            result["project_id"] = dm_filters.EQ(self.project_uuid)
        if "visible" in properties:
            result["visible"] = dm_filters.EQ(True)
        if "viewer_user_uuid" in properties:
            result["viewer_user_uuid"] = dm_filters.EQ(self.user_uuid)
        elif resource in resource_projection.USER_SCOPED_RESOURCES:
            result["user_uuid"] = dm_filters.EQ(self.user_uuid)
        return result

    def filter_resources(
        self,
        resource: str,
        filters: dict[str, typing.Any],
        order_by: dict[str, str] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, typing.Any]]:
        if resource not in CORE_RESOURCES:
            return super().filter_resources(resource, filters, order_by, limit)
        rows = CORE_RESOURCE_MODELS[resource].objects.get_all(
            filters=self._v2_scope_filters(resource, filters),
            order_by=order_by,
            limit=limit,
        )
        return _public_rows(rows, resource)

    def filter_message_page(
        self,
        filters: dict[str, typing.Any],
        marker_uuid: sys_uuid.UUID | None,
        sort_direction: str,
        limit: int | None,
    ) -> list[dict[str, typing.Any]]:
        scoped_filters = self._v2_scope_filters("messages", filters)
        marker = None
        if marker_uuid is not None:
            marker = self._message(marker_uuid)
        if marker is not None:
            compare = dm_filters.GT if sort_direction == "asc" else dm_filters.LT
            keyset = dm_filters.OR(
                {"created_at": compare(marker.created_at)},
                dm_filters.AND(
                    {"created_at": dm_filters.EQ(marker.created_at)},
                    {"uuid": compare(marker.uuid)},
                ),
            )
            scoped_filters = dm_filters.AND(scoped_filters, keyset)
        if limit is None:
            rows = v2_models.WorkspaceUserMessage.objects.get_all(
                filters=scoped_filters,
                order_by={"created_at": sort_direction, "uuid": sort_direction},
            )
            return _public_rows(rows, "messages")
        session = contexts.Context().get_session()
        predicate = sql_filters.convert_filters(
            v2_models.WorkspaceUserMessage, scoped_filters, session=session
        )
        direction = {"asc": "ASC", "desc": "DESC"}[sort_direction]
        statement = SELECT_MESSAGE_PAGE_SQL.format(
            predicate=predicate.construct_expression(), direction=direction
        )
        values = [*predicate.value, limit, *predicate.value]
        result = session.execute(statement, values).fetchall()
        snapshots = [row.pop("poll_snapshot") for row in result]
        rows = v2_models.WorkspaceUserMessage.restore_many_from_storage(
            result, session=session
        )
        messages = [_public_fields(row, "messages") for row in rows]
        for message, snapshot in zip(messages, snapshots, strict=False):
            poll_reads.apply_page_snapshot(message, snapshot)
        return messages

    def resolve_message_reference(
        self, message_uuid: sys_uuid.UUID
    ) -> dict[str, typing.Any]:
        message = self._message(message_uuid)
        return {"uuid": message.uuid, "created_at": message.created_at}

    def get_resource(
        self,
        resource: str,
        resource_uuid: sys_uuid.UUID,
    ) -> dict[str, typing.Any]:
        if resource not in CORE_RESOURCES:
            return super().get_resource(resource, resource_uuid)
        if resource == "messages":
            return _public(self._message(resource_uuid), resource)
        if resource == "streams":
            visible = v2_models.WorkspaceUserStream.objects.get_one_or_none(
                filters=self._v2_scope_filters(
                    "streams", {"uuid": dm_filters.EQ(resource_uuid)}
                )
            )
            if visible is None:
                visible = self._stream(self._canonical_direct_stream(resource_uuid))
            return _public(visible, resource)
        row = CORE_RESOURCE_MODELS[resource].objects.get_one(
            filters=self._v2_scope_filters(
                resource,
                {"uuid": dm_filters.EQ(resource_uuid)},
            )
        )
        return _public(row, resource)

    def _enqueue(
        self,
        event_kind: str,
        scope_kind: str,
        scope_key: str,
        payload: dict[str, typing.Any],
    ) -> sys_uuid.UUID:
        event_uuid = sys_uuid.uuid4()
        contexts.Context().get_session().execute(
            """
            INSERT INTO messenger_domain_outbox_events (
                uuid, project_id, event_kind, scope_kind, scope_key, payload
            ) VALUES (%s, %s, %s, %s, %s, %s::jsonb)
            """,
            (
                event_uuid,
                self.project_uuid,
                event_kind,
                scope_kind,
                scope_key,
                json.dumps(resource_projection.simple(payload)),
            ),
        )
        return event_uuid

    def _enqueue_stream_snapshot(
        self,
        stream_uuid: object,
        *,
        source_kind: str,
    ) -> None:
        self._enqueue(
            "delivery_snapshot_event",
            "resource",
            f"{self.project_uuid}:stream:{stream_uuid}",
            {
                "source_kind": source_kind,
                "resource_kind": "stream",
                "resource_uuid": stream_uuid,
                "stream_uuid": stream_uuid,
            },
        )

    def _enqueue_folder_projections(
        self,
        *,
        user_uuid: object,
        stream_uuid: object,
        private: bool,
        source_kind: str,
    ) -> None:
        session = contexts.Context().get_session()
        folder_uuids = {
            helpers.ALL_CHATS_FOLDER_UUID,
            helpers.PERSONAL_FOLDER_UUID if private else helpers.CHANNELS_FOLDER_UUID,
        }
        folder_uuids.update(
            row["folder_uuid"]
            for row in session.execute(
                """
                SELECT DISTINCT folder_uuid
                FROM messenger_folder_items
                WHERE project_id = %s AND user_uuid = %s AND stream_uuid = %s
                """,
                (self.project_uuid, user_uuid, stream_uuid),
            ).fetchall()
        )
        for folder_uuid in sorted(folder_uuids, key=str):
            self._enqueue_folder_projection(
                user_uuid=user_uuid,
                folder_uuid=folder_uuid,
                source_kind=source_kind,
                stream_uuid=stream_uuid,
            )

    def _enqueue_folder_projection(
        self,
        *,
        user_uuid: object,
        folder_uuid: object,
        source_kind: str,
        stream_uuid: object | None = None,
        item_uuid: object | None = None,
    ) -> None:
        payload = {
            "source_kind": source_kind,
            "user_uuid": user_uuid,
            "folder_uuid": folder_uuid,
        }
        if stream_uuid is not None:
            payload["stream_uuid"] = stream_uuid
        if item_uuid is not None:
            payload["item_uuid"] = item_uuid
        self._enqueue(
            "folder_projection",
            "user-folder",
            f"{self.project_uuid}:{user_uuid}:{folder_uuid}",
            payload,
        )

    def _enqueue_counter_projections(
        self,
        *,
        source_kind: str,
        user_uuid: object,
        stream_uuid: object,
        topic_uuid: object,
        placement_uuid: object | None = None,
        emit_message_read: bool = False,
    ) -> None:
        session = contexts.Context().get_session()
        session.execute(
            "SELECT messenger_queue_counters(%s,%s,%s,%s)",
            (self.project_uuid, user_uuid, stream_uuid, topic_uuid),
        )
        if emit_message_read:
            messenger_events.create_message_read_event(
                self._message(placement_uuid), session=session
            )

    def _require_project_user(self, user_uuid: object) -> sys_uuid.UUID:
        value = sys_uuid.UUID(str(user_uuid))
        session = contexts.Context().get_session()
        row = session.execute(
            """
            SELECT 1 FROM messenger_project_users
            WHERE project_id = %s AND user_uuid = %s
            FOR KEY SHARE
            """,
            (self.project_uuid, value),
        ).fetchone()
        if row is None:
            raise ra_exceptions.ValidationErrorException()
        return value

    def _ensure_project_user(self, user_uuid: object) -> None:
        value = sys_uuid.UUID(str(user_uuid))
        session = contexts.Context().get_session()
        session.execute(
            """
            SELECT messenger_v2_register_project_user(%s, %s)
            """,
            (self.project_uuid, value),
        )

    def sync_iam_identity(
        self,
        values: dict[str, typing.Any],
    ) -> dict[str, typing.Any]:
        result = super().sync_iam_identity(values)
        self._ensure_project_user(values["user_uuid"])
        return result

    def _message(self, message_uuid: object) -> v2_models.WorkspaceUserMessage:
        exact = v2_models.WorkspaceUserMessage.objects.get_one_or_none(
            filters=self._v2_scope_filters(
                "messages",
                {"uuid": dm_filters.EQ(message_uuid)},
            )
        )
        if exact is not None:
            return exact
        session = contexts.Context().get_session()
        legacy_placements = session.execute(
            """
            SELECT placement.uuid
            FROM messenger_message_placements AS placement
            WHERE placement.project_id = %s AND placement.legacy_public_uuid = %s
            ORDER BY placement.uuid
            LIMIT 2
            """,
            (self.project_uuid, message_uuid),
        ).fetchall()
        if len(legacy_placements) == 1:
            mapped = v2_models.WorkspaceUserMessage.objects.get_one_or_none(
                filters=self._v2_scope_filters(
                    "messages",
                    {"uuid": dm_filters.EQ(legacy_placements[0]["uuid"])},
                )
            )
            if mapped is not None:
                return mapped
        return v2_models.WorkspaceUserMessage.objects.get_one(
            filters=self._v2_scope_filters(
                "messages",
                {"uuid": dm_filters.EQ(message_uuid)},
            )
        )

    def _stream(self, stream_uuid: object) -> v2_models.WorkspaceUserStream:
        return v2_models.WorkspaceUserStream.objects.get_one(
            filters=self._v2_scope_filters(
                "streams",
                {"uuid": dm_filters.EQ(stream_uuid)},
            )
        )

    def _topic(self, topic_uuid: object) -> v2_models.WorkspaceUserTopic:
        return v2_models.WorkspaceUserTopic.objects.get_one(
            filters=self._v2_scope_filters(
                "stream_topics",
                {"uuid": dm_filters.EQ(topic_uuid)},
            )
        )

    def _folder(self, folder_uuid: object) -> v2_models.WorkspaceUserFolder:
        return v2_models.WorkspaceUserFolder.objects.get_one(
            filters=self._v2_scope_filters(
                "folders", {"uuid": dm_filters.EQ(folder_uuid)}
            )
        )

    def _folder_item(self, item_uuid: object) -> v2_models.WorkspaceUserFolderItem:
        return v2_models.WorkspaceUserFolderItem.objects.get_one(
            filters=self._v2_scope_filters(
                "folder_items", {"uuid": dm_filters.EQ(item_uuid)}
            )
        )

    def _lock_direct_pair(self, peer_uuid: sys_uuid.UUID) -> sys_uuid.UUID:
        # Imported chats may have a different stored UUID. Lock by pair in both paths.
        key = helpers.deterministic_direct_stream_uuid(
            self.project_uuid, self.user_uuid, peer_uuid
        )
        contexts.Context().get_session().execute(helpers.LOCK_DIRECT_STREAM_SQL, (key,))
        return key

    def _create_stream(
        self,
        values: dict[str, typing.Any],
    ) -> dict[str, typing.Any]:
        session = contexts.Context().get_session()
        encryption = base.WorkspaceStreamEncryptionCreation(
            encryption=values.get("encryption", False),
            current_encryption_key_uuid=values.get("current_encryption_key_uuid"),
        )
        direct_user_uuid = values.get("direct_user_uuid")
        direct_user = (
            None if direct_user_uuid is None else sys_uuid.UUID(str(direct_user_uuid))
        )
        if direct_user is not None:
            direct_user = self._require_project_user(direct_user)
        private = bool(values.get("private", False) or direct_user is not None)
        base.WorkspaceStreamBase.validate_private_identity(private, direct_user)
        if direct_user is not None and values.get("private") is False:
            raise ra_exceptions.ValidationErrorException()
        if direct_user is not None:
            stream_uuid = self._lock_direct_pair(direct_user)
            pair = sorted((self.user_uuid, direct_user))
            private_index = ":".join(map(str, pair))
            participants = tuple(dict.fromkeys(pair))
            existing = None
            if not encryption.encryption:
                existing = session.execute(
                    helpers.SELECT_DIRECT_STREAMS_SQL
                    + " ORDER BY (uuid=%s) DESC, is_archived, created_at, uuid LIMIT 1",
                    (self.project_uuid, *pair, stream_uuid),
                ).fetchone()
            if existing is None:
                existing = session.execute(
                    "SELECT * FROM messenger_streams WHERE project_id=%s AND uuid=%s",
                    (self.project_uuid, stream_uuid),
                ).fetchone()
            if existing is not None:
                if (
                    not existing["private"]
                    or {existing["owner_uuid"], existing["direct_user_uuid"]}
                    != set(pair)
                    or existing["encryption"] != encryption.encryption
                    or existing["current_encryption_key_uuid"]
                    != encryption.current_encryption_key_uuid
                ):
                    raise ra_exceptions.ValidationErrorException()
                return self._reopen_direct_stream(existing["uuid"])
        else:
            stream_uuid = sys_uuid.UUID(str(values.get("uuid") or sys_uuid.uuid4()))
            session.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s::text, 0))",
                (stream_uuid,),
            )
            private_index = None
            participants = (self.user_uuid,)
            existing_row = session.execute(
                """
                SELECT project_id, owner_uuid, private,
                       direct_user_uuid, name, description,
                       encryption, current_encryption_key_uuid
                FROM messenger_streams
                WHERE uuid = %s
                """,
                (stream_uuid,),
            ).fetchone()
            if existing_row is not None:
                expected_description = values.get("description") or ""
                if (
                    existing_row["project_id"] != self.project_uuid
                    or existing_row["owner_uuid"] != self.user_uuid
                    or existing_row["private"] != private
                    or existing_row["direct_user_uuid"] is not None
                    or existing_row["name"] != values["name"]
                    or existing_row["description"] != expected_description
                    or existing_row["encryption"] != encryption.encryption
                    or existing_row["current_encryption_key_uuid"]
                    != encryption.current_encryption_key_uuid
                ):
                    raise ra_exceptions.ValidationErrorException()
                return _public(self._stream(stream_uuid), "streams")
        topic_uuid = sys_uuid.uuid4()
        stream_model = v2_models.WorkspaceStream(
            uuid=stream_uuid,
            project_id=self.project_uuid,
            owner_uuid=self.user_uuid,
            name=values["name"],
            description=values.get("description", ""),
            invite_only=values.get("invite_only", False),
            announce=values.get("announce", False),
            direct_user_uuid=direct_user,
            private=private,
            private_index=private_index,
            color=values.get("color", base.random_color()),
            default_topic_uuid=topic_uuid,
            encryption=encryption.encryption,
            current_encryption_key_uuid=encryption.current_encryption_key_uuid,
        )
        now = session.execute("SELECT NOW() AS value", ()).fetchone()["value"]
        session.execute(
            """
            INSERT INTO messenger_streams (
                uuid, project_id, name, description, owner_uuid,
                invite_only, announce,
                direct_user_uuid, private, private_index, color,
                default_topic_uuid, created_at, updated_at,
                encryption, current_encryption_key_uuid
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s
            )
            """,
            (
                stream_uuid,
                self.project_uuid,
                stream_model.name,
                stream_model.description,
                self.user_uuid,
                stream_model.invite_only,
                stream_model.announce,
                direct_user,
                private,
                private_index,
                stream_model.color,
                topic_uuid,
                now,
                now,
                encryption.encryption,
                encryption.current_encryption_key_uuid,
            ),
        )
        for participant in participants:
            session.execute(
                """
                INSERT INTO messenger_stream_bindings (
                    uuid, project_id, stream_uuid, user_uuid, who_uuid,
                    active, membership_generation, role,
                    notification_mode, notification_updated_at,
                    created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, true, 1, 'owner',
                          'all_messages', %s, %s, %s)
                """,
                (
                    sys_uuid.uuid4(),
                    self.project_uuid,
                    stream_uuid,
                    participant,
                    self.user_uuid,
                    now,
                    now,
                    now,
                ),
            )
        session.execute(
            """
            INSERT INTO messenger_topics (
                uuid, project_id, stream_uuid, name, color,
                created_at, updated_at
            ) VALUES (%s, %s, %s, 'General Topic', %s,
                      %s, %s)
            """,
            (
                topic_uuid,
                self.project_uuid,
                stream_uuid,
                base.random_color(),
                now,
                now,
            ),
        )
        for participant in participants:
            session.execute(
                """
                INSERT INTO messenger_user_topic_bindings (
                    uuid, project_id, user_uuid, topic_uuid,
                    notification_mode, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, 'default', %s, %s)
                """,
                (
                    sys_uuid.uuid5(topic_uuid, str(participant)),
                    self.project_uuid,
                    participant,
                    topic_uuid,
                    now,
                    now,
                ),
            )
        self._enqueue(
            "delivery_snapshot_event",
            "resource",
            f"{self.project_uuid}:stream:{stream_uuid}",
            {
                "source_kind": "stream.created",
                "resource_kind": "stream",
                "resource_uuid": stream_uuid,
                "recipients": participants,
            },
        )
        self._enqueue(
            "topic_state_projection",
            "topic",
            f"{self.project_uuid}:{topic_uuid}",
            {
                "source_kind": "topic.created",
                "topic_uuid": topic_uuid,
            },
        )
        for participant in participants:
            self._enqueue_folder_projections(
                user_uuid=participant,
                stream_uuid=stream_uuid,
                private=private,
                source_kind="stream.created",
            )
        return _public(self._stream(stream_uuid), "streams")

    def _reopen_direct_stream(
        self, stream_uuid: sys_uuid.UUID
    ) -> dict[str, typing.Any]:
        session = contexts.Context().get_session()
        # The pair lock is held. Only the caller can resume their own membership.
        restored = session.execute(
            """
            UPDATE messenger_stream_bindings
            SET active=true, membership_generation=membership_generation+1,
                membership_started_at=NOW(), updated_at=NOW()
            WHERE project_id=%s AND stream_uuid=%s AND user_uuid=%s AND NOT active
            RETURNING uuid, membership_generation, membership_started_at
            """,
            (self.project_uuid, stream_uuid, self.user_uuid),
        ).fetchone()
        stream = self._stream(stream_uuid)
        if restored:
            self._initialize_stream_membership(
                stream,
                self.user_uuid,
                restored["membership_generation"],
                restored["membership_started_at"],
            )
            self._enqueue_stream_bindings_created(stream_uuid, [restored["uuid"]])

        topic = session.execute(
            """
            SELECT uuid FROM messenger_shared_direct_topics_v1
            WHERE project_id=%s AND stream_uuid=%s
            ORDER BY (uuid=%s) DESC, created_at, uuid LIMIT 1
            """,
            (self.project_uuid, stream_uuid, stream.default_topic_uuid),
        ).fetchone()
        if topic is None:
            topic = self._create_topic(
                {"stream_uuid": stream_uuid, "name": "General Topic"}
            )
        if topic["uuid"] != stream.default_topic_uuid:
            self._set_default_topic(stream_uuid, topic["uuid"])
            stream = self._stream(stream_uuid)
        return _public(stream, "streams")

    def _set_default_topic(
        self, stream_uuid: sys_uuid.UUID, topic_uuid: sys_uuid.UUID
    ) -> None:
        session = contexts.Context().get_session()
        updated = session.execute(
            """
            UPDATE messenger_streams s
            SET default_topic_uuid = %s, updated_at = NOW()
            WHERE project_id = %s AND uuid = %s
              AND (NOT s.private OR EXISTS (
                  SELECT FROM messenger_shared_direct_topics_v1 t
                  WHERE t.project_id=s.project_id AND t.stream_uuid=s.uuid AND t.uuid=%s
              ))
            RETURNING uuid
            """,
            (topic_uuid, self.project_uuid, stream_uuid, topic_uuid),
        ).fetchone()
        if updated is None:
            raise ra_exceptions.ValidationErrorException()
        self._enqueue_stream_snapshot(stream_uuid, source_kind="stream.updated")

    def _create_topic(
        self,
        values: dict[str, typing.Any],
    ) -> dict[str, typing.Any]:
        session = contexts.Context().get_session()
        stream = self._stream(values["stream_uuid"])
        topic_uuid = sys_uuid.UUID(str(values.get("uuid") or sys_uuid.uuid4()))
        now = session.execute("SELECT NOW() AS value", ()).fetchone()["value"]
        session.execute(
            """
            INSERT INTO messenger_topics (
                uuid, project_id, stream_uuid, name, color,
                created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                topic_uuid,
                self.project_uuid,
                stream.uuid,
                values["name"],
                values.get("color", base.random_color()),
                now,
                now,
            ),
        )
        session.execute(
            """
            INSERT INTO messenger_user_topic_bindings (
                uuid, project_id, user_uuid, topic_uuid,
                notification_mode, created_at, updated_at
            )
            SELECT messenger_uuid_v5(%s, binding.user_uuid::text),
                   %s, binding.user_uuid, %s, 'default', %s, %s
            FROM messenger_stream_bindings AS binding
            WHERE binding.project_id = %s
              AND binding.stream_uuid = %s
              AND binding.active
            ON CONFLICT (project_id, user_uuid, topic_uuid) DO NOTHING
            """,
            (
                topic_uuid,
                self.project_uuid,
                topic_uuid,
                now,
                now,
                self.project_uuid,
                stream.uuid,
            ),
        )
        self._enqueue(
            "topic_state_projection",
            "topic",
            f"{self.project_uuid}:{topic_uuid}",
            {"source_kind": "topic.created", "topic_uuid": topic_uuid},
        )
        return _public(self._topic(topic_uuid), "stream_topics")

    def _create_folder(
        self,
        values: dict[str, typing.Any],
    ) -> dict[str, typing.Any]:
        session = contexts.Context().get_session()
        folder_uuid = sys_uuid.UUID(str(values.get("uuid") or sys_uuid.uuid4()))
        session.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s::text, 0))",
            (f"{self.project_uuid}:{folder_uuid}",),
        )
        existing = v2_models.WorkspaceUserFolder.objects.get_one_or_none(
            filters=self._v2_scope_filters(
                "folders", {"uuid": dm_filters.EQ(folder_uuid)}
            )
        )
        if existing is not None:
            rule = session.execute(
                """
                SELECT rule FROM messenger_user_folder_bindings
                WHERE project_id = %s AND user_uuid = %s AND folder_uuid = %s
                """,
                (self.project_uuid, self.user_uuid, folder_uuid),
            ).fetchone()["rule"]
            if (
                rule != "custom"
                or existing.title != values["title"]
                or existing.background_color_value
                != values.get("background_color_value")
            ):
                raise ra_exceptions.ValidationErrorException()
            return _public(existing, "folders")
        now = session.execute("SELECT NOW() AS value", ()).fetchone()["value"]
        session.execute(
            """
            INSERT INTO messenger_folders (
                uuid, project_id, title, background_color_value,
                system_type, created_at, updated_at
            ) VALUES (%s, %s, %s, %s, 'created', %s, %s)
            """,
            (
                folder_uuid,
                self.project_uuid,
                values["title"],
                values.get("background_color_value"),
                now,
                now,
            ),
        )
        session.execute(
            """
            INSERT INTO messenger_user_folder_bindings (
                uuid, project_id, user_uuid, folder_uuid, rule,
                created_at, updated_at, snapshot_updated_at
            ) VALUES (
                messenger_uuid_v5(%s, %s), %s, %s, %s, 'custom', %s, %s, %s
            )
            """,
            (
                folder_uuid,
                str(self.user_uuid),
                self.project_uuid,
                self.user_uuid,
                folder_uuid,
                now,
                now,
                now,
            ),
        )
        self._enqueue_folder_projection(
            user_uuid=self.user_uuid,
            folder_uuid=folder_uuid,
            source_kind="folder.created",
        )
        return _public(self._folder(folder_uuid), "folders")

    def _create_folder_item(
        self,
        values: dict[str, typing.Any],
    ) -> dict[str, typing.Any]:
        session = contexts.Context().get_session()
        folder = self._folder(values["folder_uuid"])
        stream = self._stream(values["stream_uuid"])
        rule = session.execute(
            """
            SELECT rule FROM messenger_user_folder_bindings
            WHERE project_id = %s AND user_uuid = %s AND folder_uuid = %s
            FOR UPDATE
            """,
            (self.project_uuid, self.user_uuid, folder.uuid),
        ).fetchone()["rule"]
        if rule != "custom":
            raise ra_exceptions.ValidationErrorException()
        item_uuid = sys_uuid.UUID(str(values.get("uuid") or sys_uuid.uuid4()))
        now = session.execute("SELECT NOW() AS value", ()).fetchone()["value"]
        inserted = session.execute(
            """
            INSERT INTO messenger_folder_items (
                uuid, project_id, user_uuid, folder_uuid, stream_uuid,
                order_index, pinned_at, chat_type, automatic,
                created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, false, %s, %s)
            ON CONFLICT (project_id, user_uuid, folder_uuid, stream_uuid)
            DO NOTHING
            RETURNING uuid
            """,
            (
                item_uuid,
                self.project_uuid,
                self.user_uuid,
                folder.uuid,
                stream.uuid,
                values.get("order_index"),
                values.get("pinned_at"),
                values["chat_type"],
                now,
                now,
            ),
        ).fetchone()
        if inserted is None:
            existing = session.execute(
                """
                SELECT uuid FROM messenger_folder_items
                WHERE project_id = %s AND user_uuid = %s
                  AND folder_uuid = %s AND stream_uuid = %s
                """,
                (self.project_uuid, self.user_uuid, folder.uuid, stream.uuid),
            ).fetchone()
            item_uuid = existing["uuid"]
        self._enqueue_folder_projection(
            user_uuid=self.user_uuid,
            folder_uuid=folder.uuid,
            stream_uuid=stream.uuid,
            item_uuid=item_uuid,
            source_kind="folder_item.created",
        )
        return _public(self._folder_item(item_uuid), "folder_items")

    def create_resource(
        self,
        resource: str,
        values: dict[str, typing.Any],
    ) -> dict[str, typing.Any]:
        if resource == "folders":
            return self._create_folder(values)
        if resource == "folder_items":
            return self._create_folder_item(values)
        if resource == "streams":
            return self._create_stream(values)
        if resource == "stream_topics":
            row = self._create_topic(values)
            return row
        if resource == "message_reactions":
            self._message(values["message_uuid"])
            row = self._create_reaction(values)
            return row
        return super().create_resource(resource, values)

    def _lock_key_announcement(self, stream_uuid: object, session: typing.Any) -> None:
        session.execute(
            """
            SELECT stream.uuid
            FROM messenger_streams AS stream
            JOIN messenger_stream_bindings AS binding
              ON binding.project_id = stream.project_id
             AND binding.stream_uuid = stream.uuid
            WHERE stream.project_id = %s AND stream.uuid = %s
              AND binding.user_uuid = %s AND binding.active
            FOR NO KEY UPDATE OF stream, binding
            """,
            (self.project_uuid, stream_uuid, self.user_uuid),
        )

    def _apply_key_announcement(
        self,
        stream_uuid: object,
        canonical_uuid: object,
        placement_uuid: object,
        key_uuid: object,
        session: typing.Any,
    ) -> None:
        previous = session.execute(
            """
            SELECT 1 FROM messenger_message_placements
            WHERE project_id = %s AND stream_uuid = %s
              AND message_uuid = %s AND uuid <> %s
            LIMIT 1
            """,
            (self.project_uuid, stream_uuid, canonical_uuid, placement_uuid),
        ).fetchone()
        if previous is not None:
            raise ra_exceptions.ValidationErrorException()
        session.execute(
            """
            UPDATE messenger_streams
            SET current_encryption_key_uuid = %s, updated_at = NOW()
            WHERE project_id = %s AND uuid = %s
            """,
            (key_uuid, self.project_uuid, stream_uuid),
        )

    def create_message(
        self,
        values: dict[str, typing.Any],
    ) -> dict[str, typing.Any]:
        session = contexts.Context().get_session()
        payload = values["payload"]
        kind = payload["kind"]
        poll = kind == polls.PollPayload.KIND
        announced = kind == message_payloads.KeyAnnouncedPayload.KIND
        if announced:
            self._lock_key_announcement(values["stream_uuid"], session)
        stream = self._stream(values["stream_uuid"])
        stream.validate_message_creation(kind)
        topic_uuid = values.get("topic_uuid") or stream.default_topic_uuid
        if topic_uuid is None:
            raise ra_exceptions.ValidationErrorException()
        topic = self._topic(topic_uuid)
        if topic.stream_uuid != stream.uuid:
            raise ra_exceptions.ValidationErrorException()
        canonical_uuid = sys_uuid.UUID(str(values.get("uuid") or sys_uuid.uuid4()))
        session.execute(
            "SELECT messenger_lock_message(%s,%s)", (self.project_uuid, canonical_uuid)
        )
        if (
            session.execute(
                "SELECT 1 FROM messenger_message_delete_tombstones WHERE project_id=%s AND canonical_message_uuid=%s LIMIT 1",
                (self.project_uuid, canonical_uuid),
            ).fetchone()
            is not None
        ):
            raise ra_exceptions.ValidationErrorException()
        placement_uuid = sys_uuid.uuid5(topic.uuid, str(canonical_uuid))
        existing_placement = session.execute(
            """
            SELECT message.author_uuid,
                   CASE WHEN %s THEN (
                       SELECT contents.workspace_content
                       FROM messenger_message_content_versions version
                       JOIN messenger_message_contents contents ON contents.uuid=version.content_uuid
                       WHERE version.project_id=message.project_id AND version.message_uuid=message.uuid
                         AND version.revision=1
                   ) ELSE message.payload END AS payload
            FROM messenger_message_placements AS placement
            JOIN messenger_messages_with_content_v1 AS message
              ON message.project_id = placement.project_id
             AND message.uuid = placement.message_uuid
            WHERE placement.project_id = %s AND placement.uuid = %s
            """,
            (poll, self.project_uuid, placement_uuid),
        ).fetchone()
        # An identical resend still identifies the original poll after its
        # options, settings, deadline, or creation limits change.
        canonical_payload = (
            polls.normalize_create(payload, retry=existing_placement is not None)
            if poll
            else resource_projection.simple(payload)
        )
        if existing_placement is not None and (
            existing_placement["author_uuid"] != self.user_uuid
            or existing_placement["payload"] != canonical_payload
        ):
            raise ra_exceptions.ValidationErrorException()
        if existing_placement is not None:
            row = _public(self._message(placement_uuid), "messages")
            return row
        existing_canonical = session.execute(
            """
            SELECT message.author_uuid, contents.workspace_content AS payload
            FROM messenger_messages message
            JOIN messenger_message_contents contents ON contents.uuid=message.content_uuid
            WHERE message.project_id = %s AND message.uuid = %s
            FOR UPDATE OF message
            """,
            (self.project_uuid, canonical_uuid),
        ).fetchone()
        if existing_canonical is not None and (
            existing_canonical["author_uuid"] != self.user_uuid
            or existing_canonical["payload"] != canonical_payload
        ):
            raise ra_exceptions.ValidationErrorException()
        now = session.execute("SELECT NOW() AS value", ()).fetchone()["value"]
        if existing_canonical is None:
            inserted = session.execute(
                """
                INSERT INTO messenger_messages (
                    uuid, project_id, author_uuid, content_uuid, poll_state_revision,
                    created_at, updated_at
                ) VALUES (%s, %s, %s, messenger_resolve_message_content(%s::jsonb,NULL), %s,
                          %s, %s)
                ON CONFLICT (project_id, uuid) DO NOTHING
                RETURNING uuid
                """,
                (
                    canonical_uuid,
                    self.project_uuid,
                    self.user_uuid,
                    json.dumps(canonical_payload),
                    int(poll),
                    now,
                    now,
                ),
            ).fetchone()
            if inserted is None:
                existing_canonical = session.execute(
                    """
                    SELECT message.author_uuid, contents.workspace_content AS payload
                    FROM messenger_messages message
                    JOIN messenger_message_contents contents ON contents.uuid=message.content_uuid
                    WHERE message.project_id = %s AND message.uuid = %s
                    FOR UPDATE OF message
                    """,
                    (self.project_uuid, canonical_uuid),
                ).fetchone()
                if existing_canonical is None or (
                    existing_canonical["author_uuid"] != self.user_uuid
                    or existing_canonical["payload"] != canonical_payload
                ):
                    raise ra_exceptions.ValidationErrorException()
        if (
            session.execute(
                "SELECT 1 FROM messenger_message_placements WHERE project_id=%s AND message_uuid=%s LIMIT 1",
                (self.project_uuid, canonical_uuid),
            ).fetchone()
            is not None
        ):
            raise ra_exceptions.ValidationErrorException()
        inserted_placement = session.execute(
            """
            INSERT INTO messenger_message_placements (
                uuid, project_id, message_uuid, stream_uuid, topic_uuid,
                created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (project_id, message_uuid, stream_uuid, topic_uuid)
            DO NOTHING
            RETURNING uuid
            """,
            (
                placement_uuid,
                self.project_uuid,
                canonical_uuid,
                stream.uuid,
                topic.uuid,
                now,
                now,
            ),
        ).fetchone()
        if inserted_placement is None:
            row = _public(self._message(placement_uuid), "messages")
            return row
        if announced:
            self._apply_key_announcement(
                stream.uuid,
                canonical_uuid,
                placement_uuid,
                canonical_payload["key_uuid"],
                session,
            )
            self._enqueue_stream_snapshot(stream.uuid, source_kind="stream.updated")
        session.execute(
            """INSERT INTO messenger_user_message_bindings(uuid,project_id,placement_uuid,user_uuid)
               VALUES(%s,%s,%s,%s) ON CONFLICT(project_id,placement_uuid,user_uuid) DO NOTHING""",
            (
                sys_uuid.uuid5(placement_uuid, str(self.user_uuid)),
                self.project_uuid,
                placement_uuid,
                self.user_uuid,
            ),
        )
        self._enqueue(
            "fanout",
            "topic",
            f"{self.project_uuid}:{topic.uuid}",
            {
                "source_kind": "message.created",
                "placement_uuid": placement_uuid,
                "canonical_message_uuid": canonical_uuid,
                "audience_created_before": now,
            },
        )
        self._enqueue(
            "content_mentions",
            "topic",
            f"{self.project_uuid}:{topic.uuid}",
            {
                "source_kind": "message.created",
                "placement_uuid": placement_uuid,
                "message_created_at": now,
            },
        )
        row = _public(self._message(placement_uuid), "messages")
        return row

    def update_message(
        self,
        message_uuid: sys_uuid.UUID,
        values: dict[str, typing.Any],
    ) -> dict[str, typing.Any]:
        session = contexts.Context().get_session()
        message = self._message(message_uuid)
        if message.author_uuid != self.user_uuid:
            raise ra_exceptions.ValidationErrorException()
        canonical_payload = resource_projection.simple(values["payload"])
        message.validate_payload_update(canonical_payload)
        payload = json.dumps(canonical_payload)
        changed = session.execute(
            """
            UPDATE messenger_messages
            SET content_uuid = messenger_resolve_message_content(%s::jsonb,NULL),
                updated_at = NOW()
            WHERE project_id = %s AND uuid = %s
              AND (SELECT workspace_content FROM messenger_message_contents
                   WHERE uuid=messenger_messages.content_uuid) IS DISTINCT FROM %s::jsonb
            RETURNING uuid
            """,
            (
                payload,
                self.project_uuid,
                message.canonical_message_uuid,
                payload,
            ),
        ).fetchone()
        if changed is None:
            return _public(self._message(message_uuid), "messages")
        placements = session.execute(
            """
            SELECT uuid, topic_uuid
            FROM messenger_message_placements
            WHERE project_id = %s AND message_uuid = %s
            ORDER BY topic_uuid, uuid
            """,
            (self.project_uuid, message.canonical_message_uuid),
        ).fetchall()
        for placement in placements:
            self._enqueue(
                "content_mentions",
                "topic",
                f"{self.project_uuid}:{placement['topic_uuid']}",
                {
                    "source_kind": "message.updated",
                    "placement_uuid": placement["uuid"],
                    "canonical_message_uuid": message.canonical_message_uuid,
                    "message_created_at": message.created_at,
                },
            )
        row = _public(self._message(message_uuid), "messages")
        return row

    def delete_message(
        self,
        message_uuid: sys_uuid.UUID,
    ) -> dict[str, typing.Any] | None:
        message = self._message(message_uuid)
        if message.author_uuid != self.user_uuid:
            raise ra_exceptions.ValidationErrorException()
        session = contexts.Context().get_session()
        session.execute(
            "SELECT messenger_delete_message(%s,%s)",
            (self.project_uuid, message.canonical_message_uuid),
        )
        return None

    def _create_reaction(
        self,
        values: dict[str, typing.Any],
    ) -> dict[str, typing.Any]:
        values = {**values, "emoji_name": emoji.normalize_name(values["emoji_name"])}
        message = self._message(values["message_uuid"])
        reaction_uuid = sys_uuid.UUID(str(values.get("uuid") or sys_uuid.uuid4()))
        session = contexts.Context().get_session()
        existing = session.execute(
            """
            SELECT uuid, canonical_message_uuid, placement_uuid,
                   user_uuid, emoji_name
            FROM messenger_message_reaction_facts
            WHERE project_id = %s AND uuid = %s
            """,
            (self.project_uuid, reaction_uuid),
        ).fetchone()
        if existing is not None:
            if (
                existing["canonical_message_uuid"] != message.canonical_message_uuid
                or existing["placement_uuid"] != message.uuid
                or existing["user_uuid"] != self.user_uuid
                or existing["emoji_name"] != values["emoji_name"]
            ):
                raise ra_exceptions.ValidationErrorException()
            return self.get_resource("message_reactions", reaction_uuid)
        inserted = session.execute(
            """
            INSERT INTO messenger_message_reaction_facts (
                uuid, project_id, canonical_message_uuid, placement_uuid,
                user_uuid, emoji_name
            ) VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            RETURNING uuid
            """,
            (
                reaction_uuid,
                self.project_uuid,
                message.canonical_message_uuid,
                message.uuid,
                self.user_uuid,
                values["emoji_name"],
            ),
        ).fetchone()
        if inserted is None:
            reaction_uuid = session.execute(
                """
                SELECT uuid FROM messenger_message_reaction_facts
                WHERE project_id = %s AND canonical_message_uuid = %s
                  AND user_uuid = %s AND emoji_name = %s
                """,
                (
                    self.project_uuid,
                    message.canonical_message_uuid,
                    self.user_uuid,
                    values["emoji_name"],
                ),
            ).fetchone()["uuid"]
            return self.get_resource("message_reactions", reaction_uuid)
        reaction = self.get_resource("message_reactions", reaction_uuid)
        self._enqueue(
            "reaction_snapshot",
            "message",
            f"{self.project_uuid}:{message.canonical_message_uuid}",
            {
                "source_kind": "message_reaction.created",
                "reaction_uuid": reaction_uuid,
                "placement_uuid": message.uuid,
                "reaction": reaction,
                "emit_reaction_event": True,
            },
        )
        return reaction

    def update_resource(
        self,
        resource: str,
        resource_uuid: sys_uuid.UUID,
        values: dict[str, typing.Any],
    ) -> dict[str, typing.Any]:
        session = contexts.Context().get_session()
        if resource == "folders":
            folder = self._folder(resource_uuid)
            rule = session.execute(
                """
                SELECT rule FROM messenger_user_folder_bindings
                WHERE project_id = %s AND user_uuid = %s AND folder_uuid = %s
                FOR UPDATE
                """,
                (self.project_uuid, self.user_uuid, folder.uuid),
            ).fetchone()["rule"]
            if rule != "custom":
                raise ra_exceptions.ValidationErrorException()
            allowed = {"title", "background_color_value"}
            updates = {name: values[name] for name in allowed if name in values}
            if not updates or set(values) - allowed:
                raise ra_exceptions.ValidationErrorException()
            assignments = ", ".join(f'"{name}" = %s' for name in updates)
            session.execute(
                f"UPDATE messenger_folders SET {assignments}, updated_at = NOW() "
                "WHERE project_id = %s AND uuid = %s",
                (*updates.values(), self.project_uuid, folder.uuid),
            )
            self._enqueue_folder_projection(
                user_uuid=self.user_uuid,
                folder_uuid=folder.uuid,
                source_kind="folder.updated",
            )
            return _public(self._folder(folder.uuid), "folders")
        if resource == "streams":
            stream = self._stream(resource_uuid)
            stream.validate_encryption_update(values)
            if (
                "allow_key_sharing_by_holders" in values
                and stream.owner != self.user_uuid
            ):
                raise messenger_exceptions.StreamKeySharingUpdateForbiddenError()
            forbidden = {
                "direct_user_uuid",
                "private_index",
                "private",
            }
            if forbidden.intersection(values):
                raise ra_exceptions.ValidationErrorException()
            allowed = {
                "name",
                "description",
                "invite_only",
                "announce",
                "color",
                "allow_key_sharing_by_holders",
            }
            updates = {name: values[name] for name in allowed if name in values}
            if not updates:
                raise ra_exceptions.ValidationErrorException()
            stream.update_dm(values=updates)
            updates = {name: getattr(stream, name) for name in updates}
            assignments = ", ".join(f'"{name}" = %s' for name in updates)
            session.execute(
                f"UPDATE messenger_streams SET {assignments}, updated_at = NOW() "
                "WHERE project_id = %s AND uuid = %s",
                (*updates.values(), self.project_uuid, stream.uuid),
            )
            self._enqueue_stream_snapshot(
                stream.uuid,
                source_kind="stream.updated",
            )
            row = _public(self._stream(stream.uuid), "streams")
            return row
        if resource == "stream_topics":
            topic = self._topic(resource_uuid)
            allowed = {"name", "color"}
            updates = {name: values[name] for name in allowed if name in values}
            if not updates or set(values) - allowed:
                raise ra_exceptions.ValidationErrorException()
            assignments = ", ".join(f'"{name}" = %s' for name in updates)
            session.execute(
                f"UPDATE messenger_topics SET {assignments}, updated_at = NOW() "
                "WHERE project_id = %s AND uuid = %s",
                (*updates.values(), self.project_uuid, topic.uuid),
            )
            self._enqueue(
                "topic_state_projection",
                "topic",
                f"{self.project_uuid}:{topic.uuid}",
                {"source_kind": "topic.updated", "topic_uuid": topic.uuid},
            )
            row = _public(self._topic(topic.uuid), "stream_topics")
            return row
        if resource == "message_reactions":
            raise ra_exceptions.ValidationErrorException()
        if resource == "stream_bindings":
            binding = v2_models.WorkspaceStreamBindingView.objects.get_one(
                filters=self._v2_scope_filters(
                    resource, {"uuid": dm_filters.EQ(resource_uuid)}
                )
            )
            stream = self._stream(binding.stream_uuid)
            if stream.private:
                raise ra_exceptions.ValidationErrorException()
            allowed = {"role", "notification_mode"}
            updates = {name: values[name] for name in allowed if name in values}
            assignments = ", ".join(f'"{name}" = %s' for name in updates)
            if not assignments:
                raise ra_exceptions.ValidationErrorException()
            session.execute(
                f"UPDATE messenger_stream_bindings SET {assignments}, "
                "notification_updated_at = NOW(), updated_at = NOW() "
                "WHERE project_id = %s AND uuid = %s",
                (*updates.values(), self.project_uuid, binding.uuid),
            )
            self._enqueue(
                "delivery_snapshot_event",
                "resource",
                f"{self.project_uuid}:stream-binding:{binding.uuid}",
                {
                    "source_kind": "stream_binding.updated",
                    "binding_uuid": binding.uuid,
                    "stream_uuid": binding.stream_uuid,
                },
            )
            return self.get_resource(resource, binding.uuid)
        return super().update_resource(resource, resource_uuid, values)

    def delete_resource(
        self,
        resource: str,
        resource_uuid: sys_uuid.UUID,
    ) -> dict[str, typing.Any] | None:
        session = contexts.Context().get_session()
        if resource == "folder_items":
            item = self._folder_item(resource_uuid)
            deleted = session.execute(
                """
                DELETE FROM messenger_folder_items
                WHERE project_id = %s AND user_uuid = %s AND uuid = %s
                  AND NOT automatic
                RETURNING uuid
                """,
                (self.project_uuid, self.user_uuid, item.uuid),
            ).fetchone()
            if deleted is None:
                raise ra_exceptions.ValidationErrorException()
            self._enqueue_folder_projection(
                user_uuid=self.user_uuid,
                folder_uuid=item.folder_uuid,
                stream_uuid=item.stream_uuid,
                item_uuid=item.uuid,
                source_kind="folder_item.deleted",
            )
            return None
        if resource == "folders":
            folder = self._folder(resource_uuid)
            binding = session.execute(
                """
                SELECT rule FROM messenger_user_folder_bindings
                WHERE project_id = %s AND user_uuid = %s AND folder_uuid = %s
                FOR UPDATE
                """,
                (self.project_uuid, self.user_uuid, folder.uuid),
            ).fetchone()
            if binding["rule"] != "custom":
                raise ra_exceptions.ValidationErrorException()
            self._enqueue_folder_projection(
                user_uuid=self.user_uuid,
                folder_uuid=folder.uuid,
                source_kind="folder.deleted",
            )
            session.execute(
                """
                DELETE FROM messenger_user_folder_bindings
                WHERE project_id = %s AND user_uuid = %s AND folder_uuid = %s
                """,
                (self.project_uuid, self.user_uuid, folder.uuid),
            )
            session.execute(
                """
                DELETE FROM messenger_folders AS folder
                WHERE folder.project_id = %s AND folder.uuid = %s
                  AND NOT EXISTS (
                      SELECT 1 FROM messenger_user_folder_bindings AS binding
                      WHERE binding.project_id = folder.project_id
                        AND binding.folder_uuid = folder.uuid
                  )
                """,
                (self.project_uuid, folder.uuid),
            )
            return None
        if resource == "message_reactions":
            reaction = v2_models.WorkspaceMessageReactionView.objects.get_one(
                filters=self._v2_scope_filters(
                    resource, {"uuid": dm_filters.EQ(resource_uuid)}
                )
            )
            if reaction.user_uuid != self.user_uuid:
                raise ra_exceptions.ValidationErrorException()
            self._message(reaction.message_uuid)
            canonical = session.execute(
                """
                SELECT canonical_message_uuid
                FROM messenger_message_reaction_facts
                WHERE project_id = %s AND uuid = %s
                """,
                (self.project_uuid, reaction.uuid),
            ).fetchone()["canonical_message_uuid"]
            session.execute(
                """
                DELETE FROM messenger_message_reaction_facts
                WHERE project_id = %s AND uuid = %s
                """,
                (self.project_uuid, reaction.uuid),
            )
            self._enqueue(
                "reaction_snapshot",
                "message",
                f"{self.project_uuid}:{canonical}",
                {
                    "source_kind": "message_reaction.deleted",
                    "reaction_uuid": reaction.uuid,
                    "placement_uuid": reaction.message_uuid,
                    "reaction": _public(reaction, resource),
                    "emit_reaction_event": True,
                },
            )
            return None
        if resource == "stream_bindings":
            binding = v2_models.WorkspaceStreamBindingView.objects.get_one(
                filters=self._v2_scope_filters(
                    resource, {"uuid": dm_filters.EQ(resource_uuid)}
                )
            )
            stream = self._stream(binding.stream_uuid)
            if stream.private:
                raise ra_exceptions.ValidationErrorException()
            remaining = tuple(
                participant
                for participant in self._stream_participants(binding.stream_uuid)
                if participant != binding.user_uuid
            )
            self._validate_stream_participants(binding.stream_uuid, remaining)
            binding_snapshot = _public(binding, resource)
            generation = session.execute(
                """
                SELECT membership_generation
                FROM messenger_stream_bindings
                WHERE project_id = %s AND uuid = %s
                """,
                (self.project_uuid, binding.uuid),
            ).fetchone()
            binding_snapshot["membership_generation"] = int(
                generation["membership_generation"]
            )
            self._enqueue(
                "delivery_snapshot_event",
                "resource",
                f"{self.project_uuid}:stream:{stream.uuid}:{binding.user_uuid}",
                {
                    "source_kind": "stream.deleted",
                    "stream_uuid": stream.uuid,
                    "recipients": [binding.user_uuid],
                },
            )
            self._enqueue(
                "delivery_snapshot_event",
                "resource",
                f"{self.project_uuid}:stream-binding:{binding.uuid}",
                {
                    "source_kind": "stream_binding.deleted",
                    "binding": binding_snapshot,
                    "stream_uuid": binding.stream_uuid,
                    "exclude_user_uuid": binding.user_uuid,
                },
            )
            self._enqueue_folder_projections(
                user_uuid=binding.user_uuid,
                stream_uuid=stream.uuid,
                private=stream.private,
                source_kind="stream.deleted",
            )
            session.execute(
                """
                UPDATE messenger_stream_bindings
                SET active = false,
                    membership_generation = membership_generation + 1,
                    updated_at = NOW()
                WHERE project_id = %s AND uuid = %s
                """,
                (self.project_uuid, binding.uuid),
            )
            return None
        if resource == "stream_topics":
            topic = self._topic(resource_uuid)
            cleared_default = session.execute(
                """
                UPDATE messenger_streams
                SET default_topic_uuid = NULL, updated_at = NOW()
                WHERE project_id = %s AND uuid = %s
                  AND default_topic_uuid = %s
                RETURNING uuid
                """,
                (self.project_uuid, topic.stream_uuid, topic.uuid),
            ).fetchone()
            if cleared_default is not None:
                self._enqueue_stream_snapshot(
                    topic.stream_uuid,
                    source_kind="stream.updated",
                )
            session.execute(
                "DELETE FROM messenger_topics WHERE project_id = %s AND uuid = %s",
                (self.project_uuid, topic.uuid),
            )
            return None
        if resource == "streams":
            stream = self._stream(resource_uuid)
            if stream.direct_user_uuid is not None:
                raise ra_exceptions.ValidationErrorException()
            self._cleanup_stream_avatar(session, stream, delete_file=False)
            session.execute(
                "DELETE FROM messenger_streams WHERE project_id = %s AND uuid = %s",
                (self.project_uuid, stream.uuid),
            )
            return None
        return super().delete_resource(resource, resource_uuid)

    def _mark_message_state(
        self, message_uuid: object, field: str, value: bool
    ) -> dict[str, typing.Any]:
        message = self._message(message_uuid)
        session = contexts.Context().get_session()
        if message_flags.set_flag(session, message, field, value):
            self._enqueue(
                "delivery_snapshot_event",
                "message",
                f"{self.project_uuid}:{message.canonical_message_uuid}",
                {
                    "source_kind": "message.updated",
                    "placement_uuid": message.uuid,
                    "recipient_uuid": self.user_uuid,
                },
            )
        return _public(self._message(message.uuid), "messages")

    def poll_voters(
        self,
        message_uuid: sys_uuid.UUID,
        question_uuid: sys_uuid.UUID,
        option_uuid: sys_uuid.UUID,
        marker: sys_uuid.UUID | None,
        limit: int,
    ) -> list[dict[str, typing.Any]]:
        return poll_reads.voters(
            contexts.Context().get_session(),
            self.project_uuid,
            self.user_uuid,
            message_uuid,
            question_uuid,
            option_uuid,
            marker,
            limit,
        )

    def _set_stream_avatar(
        self,
        stream_uuid: sys_uuid.UUID,
        image: dict[str, typing.Any] | None,
    ) -> dict[str, typing.Any]:
        session = contexts.Context().get_session()
        stream = self._stream(stream_uuid)
        if (
            stream.role
            not in {
                base.WorkspaceStreamRole.OWNER.value,
                base.WorkspaceStreamRole.ADMINISTRATOR.value,
            }
            or stream.is_archived
            or stream.private
            or stream.direct_user_uuid is not None
        ):
            raise messenger_exceptions.StreamAvatarForbiddenError()

        if image is None and stream.avatar is None:
            return _public(stream, "streams")

        file_uuid = None
        storage = None
        try:
            if image is not None:
                file_uuid = sys_uuid.uuid4()
                data = image["data"]
                sha256 = hashlib.sha256(data).hexdigest()
                storage = file_storage.save_workspace_file(
                    file_uuid,
                    data,
                    storage_object_id=file_storage.get_stream_avatar_object_id(
                        file_uuid
                    ),
                )
                file_storage.save_workspace_file_metadata(
                    file_storage.WorkspaceFileMetadata(
                        uuid=file_uuid,
                        project_id=self.project_uuid,
                        owner_uuid=self.user_uuid,
                        stream_uuid=stream.uuid,
                        name=image["name"],
                        description="Workspace channel avatar",
                        content_type=image["content_type"],
                        size_bytes=len(data),
                        sha256=sha256,
                        created_at=datetime.datetime.now(datetime.timezone.utc),
                        acl_mode="stream_members",
                    ),
                    storage_type=storage.storage_type,
                )
                helpers.create_workspace_file(
                    project_id=self.project_uuid,
                    user_uuid=self.user_uuid,
                    uuid=file_uuid,
                    session=session,
                    emit_events=False,
                    stream_uuid=stream.uuid,
                    acl_mode="stream",
                    name=image["name"],
                    description="Workspace channel avatar",
                    content_type=image["content_type"],
                    size_bytes=len(data),
                    hash=sha256,
                    storage_type=storage.storage_type,
                    storage_id=storage.storage_id,
                    storage_object_id=storage.storage_object_id,
                )
            session.execute(
                """
                UPDATE messenger_streams SET avatar = %s, updated_at = NOW()
                 WHERE project_id = %s AND uuid = %s
                """,
                (
                    f"urn:image:{file_uuid}" if file_uuid is not None else None,
                    self.project_uuid,
                    stream.uuid,
                ),
            )
            self._cleanup_stream_avatar(session, stream)
            self._enqueue_stream_snapshot(stream.uuid, source_kind="stream.updated")
            return _public(self._stream(stream.uuid), "streams")
        except Exception:
            if storage is not None and file_uuid is not None:
                try:
                    file_storage.delete_workspace_file_and_metadata(
                        file_uuid, storage.storage_type, storage.storage_object_id
                    )
                except Exception:
                    LOG.exception("Failed to remove a rolled-back channel avatar")
            raise

    def _cleanup_stream_avatar(
        self,
        session: typing.Any,
        stream: v2_models.WorkspaceUserStream,
        *,
        delete_file: bool = True,
    ) -> None:
        avatar = stream.avatar
        if avatar is None or not avatar.startswith("urn:image:"):
            return
        try:
            file_uuid = sys_uuid.UUID(avatar.removeprefix("urn:image:"))
        except ValueError:
            return
        file = models.WorkspaceFile.objects.get_one_or_none(
            filters={
                "uuid": dm_filters.EQ(file_uuid),
                "project_id": dm_filters.EQ(self.project_uuid),
                "stream_uuid": dm_filters.EQ(stream.uuid),
                "storage_object_id": dm_filters.EQ(
                    file_storage.get_stream_avatar_object_id(file_uuid)
                ),
            },
            session=session,
        )
        if file is None:
            return
        if delete_file:
            file.delete(session=session)
        self._enqueue(
            "delivery_snapshot_event",
            "file",
            str(file_uuid),
            {
                "source_kind": "file.storage_cleanup",
                "file_uuid": file_uuid,
                "storage_type": file.storage_type,
                "storage_object_id": file.storage_object_id,
            },
        )

    def _initialize_stream_membership(
        self,
        stream: v2_models.WorkspaceUserStream,
        user_uuid: sys_uuid.UUID,
        membership_generation: int,
        now: datetime.datetime,
    ) -> None:
        session = contexts.Context().get_session()
        topics = session.execute(
            """
            WITH topics AS (
                SELECT uuid, project_id, created_at, %s::uuid AS user_uuid, %s::timestamp AS joined_at
                FROM messenger_topics
                WHERE project_id=%s AND stream_uuid=%s AND NOT restricted_history
            ), added AS (
                INSERT INTO messenger_user_topic_bindings (
                    uuid, project_id, user_uuid, topic_uuid, notification_mode, created_at, updated_at
                )
                SELECT messenger_uuid_v5(uuid,user_uuid::text),project_id,user_uuid,uuid,'default',joined_at,joined_at
                FROM topics
                ON CONFLICT (project_id,user_uuid,topic_uuid) DO NOTHING
            )
            SELECT uuid FROM topics ORDER BY created_at,uuid
            """,
            (
                user_uuid,
                now,
                self.project_uuid,
                stream.uuid,
            ),
        ).fetchall()
        self._enqueue(
            "delivery_snapshot_event",
            "resource",
            f"{self.project_uuid}:stream:{stream.uuid}:{user_uuid}",
            {
                "source_kind": "stream.created",
                "resource_kind": "stream",
                "resource_uuid": stream.uuid,
                "recipients": [user_uuid],
            },
        )
        for topic in topics:
            self._enqueue(
                "topic_state_projection",
                "topic",
                f"{self.project_uuid}:{topic['uuid']}:{user_uuid}",
                {
                    "source_kind": "topic.created",
                    "topic_uuid": topic["uuid"],
                    "recipient_uuid": user_uuid,
                },
            )
            self._enqueue(
                "topic_membership_policy_rebuild",
                "topic",
                f"{self.project_uuid}:{topic['uuid']}",
                {
                    "source_kind": "stream_binding.created",
                    "user_uuid": user_uuid,
                    "membership_generation": membership_generation,
                    "membership_started_at": now,
                    "stream_uuid": stream.uuid,
                    "topic_uuid": topic["uuid"],
                },
            )
        self._enqueue_folder_projections(
            user_uuid=user_uuid,
            stream_uuid=stream.uuid,
            private=stream.private,
            source_kind="stream.created",
        )

    def _enqueue_stream_bindings_created(
        self, stream_uuid: sys_uuid.UUID, binding_uuids: list[sys_uuid.UUID]
    ) -> None:
        if binding_uuids:
            self._enqueue(
                "delivery_snapshot_event",
                "resource",
                f"{self.project_uuid}:stream-bindings:{stream_uuid}",
                {
                    "source_kind": "stream_bindings.created",
                    "binding_uuids": binding_uuids,
                    "stream_uuid": stream_uuid,
                    "exclude_binding_uuids": binding_uuids,
                },
            )

    def perform_action(
        self,
        resource: str,
        resource_uuid: sys_uuid.UUID,
        action: str,
        values: dict[str, typing.Any],
    ) -> dict[str, typing.Any] | list[dict[str, typing.Any]]:
        resource_uuid = sys_uuid.UUID(str(resource_uuid))
        session = contexts.Context().get_session()
        if resource == "streams" and action in {"avatar_upload", "avatar_reset"}:
            return self._set_stream_avatar(
                resource_uuid, values if action == "avatar_upload" else None
            )
        if resource == "messages" and action in polls.ACTION_BODIES:
            message = self._message(resource_uuid)
            poll_store.mutate(
                session,
                self.project_uuid,
                self.user_uuid,
                message.uuid,
                message.canonical_message_uuid,
                action,
                values,
            )
            return self.get_resource("messages", message.uuid)
        if resource == "folder_items" and action in {"pin", "unpin"}:
            item = self._folder_item(resource_uuid)
            session.execute(
                """
                UPDATE messenger_folder_items
                SET pinned_at = CASE WHEN %s THEN NOW() ELSE NULL END,
                    updated_at = NOW()
                WHERE project_id = %s AND user_uuid = %s AND uuid = %s
                """,
                (
                    action == "pin",
                    self.project_uuid,
                    self.user_uuid,
                    item.uuid,
                ),
            )
            self._enqueue_folder_projection(
                user_uuid=self.user_uuid,
                folder_uuid=item.folder_uuid,
                stream_uuid=item.stream_uuid,
                item_uuid=item.uuid,
                source_kind="folder_item.updated",
            )
            return _public(self._folder_item(item.uuid), "folder_items")
        if resource == "stream_bindings" and action == "add_users":
            stream = self._stream(resource_uuid)
            if stream.private:
                raise ra_exceptions.ValidationErrorException()
            role_user_uuids = {
                role: [self._require_project_user(value) for value in user_uuids]
                for role, user_uuids in values.items()
            }
            current_participants = set(self._stream_participants(stream.uuid))
            participants = current_participants | {
                user_uuid
                for user_uuids in role_user_uuids.values()
                for user_uuid in user_uuids
            }
            self._validate_stream_participants(stream.uuid, tuple(participants))
            now = session.execute("SELECT NOW() AS value", ()).fetchone()["value"]
            created_binding_uuids = []
            changed_binding_uuids = []
            for role, user_uuids in role_user_uuids.items():
                for user_uuid in user_uuids:
                    existing = session.execute(
                        """
                        SELECT uuid, active, membership_generation
                        FROM messenger_stream_bindings
                        WHERE project_id = %s AND stream_uuid = %s
                          AND user_uuid = %s
                        FOR UPDATE
                        """,
                        (self.project_uuid, stream.uuid, user_uuid),
                    ).fetchone()
                    if existing is None:
                        binding_uuid = sys_uuid.uuid4()
                        membership_generation = 1
                        session.execute(
                            """
                            INSERT INTO messenger_stream_bindings (
                                uuid, project_id, stream_uuid, user_uuid,
                                who_uuid, active, membership_generation, role,
                                notification_mode, notification_updated_at,
                                created_at, updated_at
                            ) VALUES (
                                %s, %s, %s, %s, %s, true, 1, %s,
                                'all_messages', %s, %s, %s
                            )
                            """,
                            (
                                binding_uuid,
                                self.project_uuid,
                                stream.uuid,
                                user_uuid,
                                self.user_uuid,
                                role,
                                now,
                                now,
                                now,
                            ),
                        )
                    else:
                        binding_uuid = existing["uuid"]
                        if existing["active"]:
                            created_binding_uuids.append(binding_uuid)
                            continue
                        membership_generation = existing["membership_generation"] + 1
                        session.execute(
                            """
                            UPDATE messenger_stream_bindings
                            SET active = true,
                                membership_generation = membership_generation + 1,
                                membership_started_at = NOW(),
                                role = %s, who_uuid = %s, updated_at = NOW()
                            WHERE project_id = %s AND uuid = %s
                            """,
                            (
                                role,
                                self.user_uuid,
                                self.project_uuid,
                                binding_uuid,
                            ),
                        )
                    created_binding_uuids.append(binding_uuid)
                    changed_binding_uuids.append(binding_uuid)
                    self._initialize_stream_membership(
                        stream, user_uuid, membership_generation, now
                    )
            self._enqueue_stream_bindings_created(stream.uuid, changed_binding_uuids)
            return [
                self.get_resource("stream_bindings", binding_uuid)
                for binding_uuid in created_binding_uuids
            ]
        if resource == "messages" and action == "read":
            message = self._message(resource_uuid)
            changed = message_flags.mark_read(
                session, self.project_uuid, self.user_uuid, placement_uuid=message.uuid
            )
            self._enqueue_counter_projections(
                source_kind="message.read",
                placement_uuid=message.uuid,
                user_uuid=self.user_uuid,
                stream_uuid=message.stream_uuid,
                topic_uuid=message.topic_uuid,
                emit_message_read=bool(changed),
            )
            return _public(self._message(message.uuid), "messages")
        if resource == "messages" and action == "read_up_to":
            message = self._message(resource_uuid)
            changed = message_flags.mark_read(
                session,
                self.project_uuid,
                self.user_uuid,
                topic_uuid=message.topic_uuid,
                boundary=(message.created_at, message.uuid),
            )
            self._enqueue_counter_projections(
                source_kind="messages.read",
                placement_uuid=message.uuid,
                user_uuid=self.user_uuid,
                stream_uuid=message.stream_uuid,
                topic_uuid=message.topic_uuid,
                emit_message_read=bool(changed),
            )
            return _public(self._message(message.uuid), "messages")
        if resource == "messages" and action in {"star", "unstar"}:
            return self._mark_message_state(
                resource_uuid,
                "starred",
                action == "star",
            )
        if resource == "messages" and action in {"pin", "unpin"}:
            return self._mark_message_state(
                resource_uuid,
                "pinned",
                action == "pin",
            )
        if resource == "streams" and action in {"archive", "unarchive"}:
            stream = self._stream(resource_uuid)
            session.execute(
                """
                UPDATE messenger_streams
                SET is_archived = %s, updated_at = NOW()
                WHERE project_id = %s AND uuid = %s
                """,
                (action == "archive", self.project_uuid, stream.uuid),
            )
            self._enqueue_stream_snapshot(
                stream.uuid,
                source_kind="stream.updated",
            )
            self._enqueue(
                "folder_projection",
                "stream-folders",
                f"{self.project_uuid}:{stream.uuid}",
                {
                    "source_kind": "stream.updated",
                    "stream_uuid": stream.uuid,
                    "private": stream.private,
                },
            )
            return _public(self._stream(stream.uuid), "streams")
        if resource == "streams" and action == "read":
            stream = self._stream(resource_uuid)
            message_flags.mark_read(
                session, self.project_uuid, self.user_uuid, stream_uuid=stream.uuid
            )
            session.execute(
                """INSERT INTO messenger_counter_updates(project_id,user_uuid,stream_uuid,topic_uuid)
                   SELECT project_id,%s,stream_uuid,uuid FROM messenger_topics WHERE project_id=%s AND stream_uuid=%s
                   ON CONFLICT(project_id,user_uuid,topic_uuid) DO UPDATE SET revision=EXCLUDED.revision,publish_updates=messenger_counter_updates.publish_updates OR EXCLUDED.publish_updates,next_retry_at=NULL""",
                (self.user_uuid, self.project_uuid, stream.uuid),
            )
            return _public(self._stream(stream.uuid), "streams")
        if resource == "streams" and action == "notifications":
            stream = self._stream(resource_uuid)
            session.execute(
                """
                UPDATE messenger_stream_bindings
                SET notification_mode = %s,
                    notification_updated_at = NOW(), updated_at = NOW()
                WHERE project_id = %s AND stream_uuid = %s AND user_uuid = %s
                  AND active
                """,
                (
                    values["notification_mode"],
                    self.project_uuid,
                    stream.uuid,
                    self.user_uuid,
                ),
            )
            session.execute(
                """
                SELECT notification_mode, notification_updated_at
                FROM messenger_stream_bindings
                WHERE project_id = %s AND stream_uuid = %s AND user_uuid = %s
                  AND active
                """,
                (self.project_uuid, stream.uuid, self.user_uuid),
            ).fetchone()
            row = _public(self._stream(stream.uuid), "streams")
            return row
        if resource == "stream_topics" and action == "toggle_done":
            topic = self._topic(resource_uuid)
            session.execute(
                """
                UPDATE messenger_topics
                SET is_done = NOT is_done, version = version + 1,
                    updated_at = NOW()
                WHERE project_id = %s AND uuid = %s
                """,
                (self.project_uuid, topic.uuid),
            )
            self._enqueue(
                "topic_state_projection",
                "topic",
                f"{self.project_uuid}:{topic.uuid}",
                {"source_kind": "topic.updated", "topic_uuid": topic.uuid},
            )
            return _public(self._topic(topic.uuid), "stream_topics")
        if resource == "stream_topics" and action == "read":
            topic = self._topic(resource_uuid)
            message_flags.mark_read(
                session, self.project_uuid, self.user_uuid, topic_uuid=topic.uuid
            )
            self._enqueue_counter_projections(
                source_kind="topic.read",
                user_uuid=self.user_uuid,
                stream_uuid=topic.stream_uuid,
                topic_uuid=topic.uuid,
            )
            return _public(self._topic(topic.uuid), "stream_topics")
        if resource == "stream_topics" and action == "set_default":
            topic = self._topic(resource_uuid)
            stream = self._stream(topic.stream_uuid)
            if stream.direct_user_uuid is not None:
                self._lock_direct_pair(stream.direct_user_uuid)
            self._set_default_topic(topic.stream_uuid, topic.uuid)
            return _public(self._topic(topic.uuid), "stream_topics")
        if resource == "stream_topics" and action == "set_summary_prompt":
            helpers._lock_workspace_topic(self.project_uuid, resource_uuid, session)
            topic = self._topic(resource_uuid)
            topic.validate_summary_prompt_update(session)
            allowed = {
                "summary_system_prompt",
                "summary_reasoning_effort",
                "summary_enabled",
            }
            updates = {name: values[name] for name in allowed if name in values}
            if not updates:
                raise ra_exceptions.ValidationErrorException()
            assignments = ", ".join(f'"{name}" = %s' for name in updates)
            session.execute(
                f"UPDATE messenger_topics SET {assignments}, updated_at = NOW() "
                "WHERE project_id = %s AND uuid = %s",
                (*updates.values(), self.project_uuid, topic.uuid),
            )
            self._enqueue(
                "topic_state_projection",
                "topic",
                f"{self.project_uuid}:{topic.uuid}",
                {"source_kind": "topic.updated", "topic_uuid": topic.uuid},
            )
            return _public(self._topic(topic.uuid), "stream_topics")
        if resource == "stream_topics" and action == "notifications":
            topic = self._topic(resource_uuid)
            stream = self._stream(topic.stream_uuid)
            helpers._validate_topic_notification_mode(
                stream_notification_mode=stream.notification_mode,
                notification_mode=values["notification_mode"],
            )
            session.execute(
                """
                UPDATE messenger_user_topic_bindings
                SET notification_mode = %s, updated_at = NOW()
                WHERE project_id = %s AND topic_uuid = %s AND user_uuid = %s
                """,
                (
                    values["notification_mode"],
                    self.project_uuid,
                    topic.uuid,
                    self.user_uuid,
                ),
            )
            session.execute(
                """
                SELECT notification_mode, updated_at
                FROM messenger_user_topic_bindings
                WHERE project_id = %s AND topic_uuid = %s AND user_uuid = %s
                """,
                (self.project_uuid, topic.uuid, self.user_uuid),
            ).fetchone()
            self._enqueue_counter_projections(
                source_kind="topic.updated",
                user_uuid=self.user_uuid,
                stream_uuid=topic.stream_uuid,
                topic_uuid=topic.uuid,
            )
            row = _public(self._topic(topic.uuid), "stream_topics")
            return row
        return super().perform_action(resource, resource_uuid, action, values)


class MessengerV2StoreFactory(sql_canonical_store.SQLCanonicalMessengerStoreFactory):
    """Open v2 request stores while retaining the shared draft/event stores."""

    @contextlib.contextmanager
    def __call__(
        self,
        project_uuid: str | sys_uuid.UUID,
        user_uuid: str | sys_uuid.UUID,
    ) -> typing.Iterator[api_store.MessengerStore]:
        messenger_store: MessengerV2Store
        if mutation_journal_opts.enabled():
            from workspace.messenger_api.api import journal_store

            messenger_store = journal_store.JournalStore(project_uuid, user_uuid)
        else:
            messenger_store = MessengerV2Store(project_uuid, user_uuid)
        self._sync_request_iam_identity(messenger_store, user_uuid)
        yield typing.cast(
            api_store.MessengerStore,
            messenger_store,
        )
