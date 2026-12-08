# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

"""Normalize one history page, then merge its relations with set-based SQL."""

import asyncio
import datetime
import hashlib
import logging
import time
import typing
import urllib.parse
import uuid

from psycopg import sql
from psycopg.types import json as pg_json

from workspace.bridges.zulip import (
    incoming_operations,
    incoming_stickers,
    message_conversion,
    outgoing_operations,
    poll_conversion,
)
from workspace.common import emoji
from workspace.messenger_api import file_storage
from workspace.messenger_api.dm import base

LOG = logging.getLogger(__name__)


async def execute(
    connection: typing.Any, operation: str, query: str, parameters: tuple = ()
) -> None:
    started = time.monotonic()
    cursor = await connection.execute(query, parameters)
    LOG.info(
        "History SQL operation=%s duration_ms=%.1f rows=%s",
        operation,
        1000 * (time.monotonic() - started),
        cursor.rowcount,
    )


REQUEST_SQL = """
    INSERT INTO zulip_history_accounts (
        external_account_uuid,project_id,provider_uuid,cutoff_at,cutoff_id,
        before_id,registration,subscribed_streams
    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
    ON CONFLICT(external_account_uuid) DO UPDATE SET
        registration=EXCLUDED.registration,subscribed_streams=EXCLUDED.subscribed_streams,catalog_position=0,
        cutoff_at=EXCLUDED.cutoff_at,cutoff_id=EXCLUDED.cutoff_id,
        before_id=EXCLUDED.before_id,finished=false,next_attempt_at=now(),error=NULL
"""
# Renewal has its own durable frontier. Reuse committed block receipts for the
# reconciliation pass, without rewinding or clearing the original import.
RENEW_SQL = """
    INSERT INTO zulip_history_recovery_accounts (
        external_account_uuid,project_id,provider_uuid,cutoff_at,cutoff_id,
        before_id,registration,subscribed_streams
    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
    ON CONFLICT(external_account_uuid) DO UPDATE SET
        registration=EXCLUDED.registration,subscribed_streams=EXCLUDED.subscribed_streams,catalog_position=0,
        cutoff_at=EXCLUDED.cutoff_at,cutoff_id=EXCLUDED.cutoff_id,
        before_id=EXCLUDED.before_id,finished=false,next_attempt_at=now(),error=NULL
"""


def account_table(account: dict) -> str:
    return (
        "zulip_history_recovery_accounts"
        if account.get("_recovery")
        else "zulip_history_accounts"
    )


def batch_table(account: dict) -> str:
    return (
        "zulip_history_recovery_batches"
        if account.get("_recovery")
        else "zulip_history_batches"
    )


TRANSACTION_SQL = """
    SELECT set_config('workspace.zulip_incoming','on',true),
           set_config('workspace.zulip_history','on',true),
           set_config('workspace.batch_flags','on',true)
"""
COUNTER_ACCOUNT_SQL = (
    "SELECT set_config('workspace.zulip_history_account',%s::text,true)"
)
PEOPLE_SQL = """
    SELECT account.external_account_id,account.owner_user_uuid,users.first_name
    FROM m_external_accounts_v2 account
    JOIN m_workspace_users users ON users.uuid=account.owner_user_uuid
    WHERE account.project_id=%s AND account.provider_uuid=%s
"""
STREAMS_SQL = """
    SELECT stream.*,member.active,member.membership_generation
    FROM messenger_streams stream
    LEFT JOIN messenger_stream_bindings member
      ON member.project_id=stream.project_id AND member.stream_uuid=stream.uuid
     AND member.user_uuid=%s
    WHERE stream.project_id=%s AND stream.provider_uuid=%s
"""
MESSAGES_SQL = """
    WITH scope(project_id,provider_uuid,identities) AS (
        VALUES (%s::uuid,%s::uuid,%s::text[])
    ), matches AS (
        SELECT message.project_id,message.uuid,message.provider_identity
        FROM scope JOIN messenger_messages message ON message.project_id=scope.project_id
            AND message.provider_uuid=scope.provider_uuid
            AND message.provider_identity=ANY(scope.identities)
        UNION
        -- A sent local message can have a durable delivery receipt before its
        -- realtime echo fills the canonical provider identity.
        SELECT message.project_id,message.uuid,delivery.zulip_message_id::text
        FROM scope JOIN messenger_providers provider ON provider.uuid=scope.provider_uuid
        JOIN bridge_zulip_v5_deliveries delivery ON delivery.project_id=scope.project_id
            AND delivery.hostname=provider.hostname
            AND delivery.zulip_message_id=ANY(scope.identities::bigint[])
        JOIN messenger_messages message ON message.project_id=delivery.project_id
            AND message.uuid=delivery.message_uuid AND message.provider_uuid=scope.provider_uuid
    )
    SELECT matches.provider_identity,matches.uuid,placement.uuid AS placement_uuid,
           placement.stream_uuid
    FROM matches
    LEFT JOIN messenger_message_placements placement
      ON placement.project_id=matches.project_id AND placement.message_uuid=matches.uuid
"""
FILES_SQL = """
    SELECT * FROM m_workspace_files WHERE project_id=%s AND provider_uuid=%s
      AND provider_identity=ANY(%s::text[])
"""


def catalog_events(registration: dict) -> list[dict]:
    return (
        [
            {"type": "realm_user", "op": "add", "person": item}
            for key in ("realm_users", "realm_non_active_users", "cross_realm_bots")
            for item in registration.get(key, [])
        ]
        + [
            {"type": "subscription", "op": "add", "subscriptions": [item]}
            for item in registration.get("subscriptions", [])
        ]
        + [
            {"type": "user_topic", **item}
            for item in registration.get("user_topics", [])
        ]
    )


async def create_stages(connection: typing.Any, batch: dict) -> None:
    """Prepare private relations before fencing any working rows."""
    for table in batch:
        if table == "_context":
            continue
        started = time.monotonic()
        await connection.execute(
            sql.SQL(
                "CREATE TEMP TABLE {} (LIKE {} INCLUDING DEFAULTS INCLUDING GENERATED) ON COMMIT DROP"
            ).format(sql.Identifier("history_" + table), sql.Identifier(table))
        )
        LOG.info(
            "History stage create table=%s create_ms=%.1f",
            table,
            1000 * (time.monotonic() - started),
        )


async def stage(connection: typing.Any, table: str, values: list[dict]) -> None:
    """Fill a private relation after validating memberships and tombstones."""
    started = time.monotonic()
    if not values:
        LOG.info(
            "History stage table=%s rows=0 copy_ms=0",
            table,
        )
        return
    columns = list(values[0])
    query = sql.SQL("COPY {} ({}) FROM STDIN").format(
        sql.Identifier("history_" + table),
        sql.SQL(",").join(map(sql.Identifier, columns)),
    )
    async with connection.cursor().copy(query) as copy:
        for value in values:
            await copy.write_row(
                tuple(
                    pg_json.Jsonb(value[key])
                    if isinstance(value[key], (dict, list))
                    else value[key]
                    for key in columns
                )
            )

    LOG.info(
        "History stage table=%s rows=%s copy_ms=%.1f",
        table,
        len(values),
        1000 * (time.monotonic() - started),
    )


async def merge(
    connection: typing.Any,
    table: str,
    columns: list[str],
    update: typing.Sequence[str] = (),
    key: tuple[str, ...] = ("project_id", "uuid"),
) -> None:
    # Names are internal constants, never provider input.
    names = ",".join(columns)
    match = " AND ".join(f"dst.{name}=src.{name}" for name in key)
    await execute(
        connection,
        "insert." + table,
        f"""
        INSERT INTO {table} ({names}) SELECT {",".join("src." + c for c in columns)}
        FROM history_{table} src LEFT JOIN {table} dst ON {match}
        WHERE dst.{key[0]} IS NULL ON CONFLICT DO NOTHING
    """,
    )
    if update:
        await execute(
            connection,
            "update." + table,
            f"""
            UPDATE {table} dst SET {",".join(c + "=src." + c for c in update)},updated_at=now()
            FROM history_{table} src WHERE {match}
              AND ({",".join("dst." + c for c in update)}) IS DISTINCT FROM
                  ({",".join("src." + c for c in update)})
        """,
        )


async def lock_memberships(
    connection: typing.Any, project: object, user: object, expected: dict
) -> None:
    """Fence the prepared audience until its facts have committed."""
    streams = sorted(expected, key=str)
    await connection.execute(
        "SELECT uuid FROM messenger_streams WHERE project_id=%s AND uuid=ANY(%s::uuid[]) ORDER BY uuid FOR KEY SHARE",
        (project, streams),
    )
    current = {
        row["stream_uuid"]: row["membership_generation"]
        for row in await incoming_operations.rows(
            connection,
            "SELECT stream_uuid,membership_generation FROM messenger_stream_bindings "
            "WHERE project_id=%s AND user_uuid=%s AND stream_uuid=ANY(%s::uuid[]) AND active "
            "ORDER BY stream_uuid FOR KEY SHARE",
            (project, user, streams),
        )
    }
    if current != expected:
        raise outgoing_operations.Pending(
            "Membership changed while preparing history; prepare the page again"
        )


class Operations(incoming_operations.Operations):
    emit_public_event = False

    async def current(self, connection: typing.Any, account: dict) -> bool:
        # A single history task owns each provider scope. Generation predicates
        # fence durable progress; membership fences protect the materialization.
        return bool(
            await incoming_operations.rows(
                connection,
                f"""
                SELECT 1 FROM m_external_accounts_v2 account
                JOIN {account_table(account)} job ON job.external_account_uuid=account.uuid
                WHERE account.uuid=%s AND account.project_id=%s AND account.provider_uuid=%s
                  AND account.owner_user_uuid=%s AND account.external_account_id=%s
                  AND NOT account.disabled AND account.settings=%s AND job.cutoff_at=%s
                  AND job.registration IS NOT DISTINCT FROM %s::jsonb
                """,
                (
                    account["uuid"],
                    account["project_id"],
                    account["provider_uuid"],
                    account["owner_user_uuid"],
                    account["external_account_id"],
                    pg_json.Jsonb(account["settings"]),
                    account["cutoff_at"],
                    pg_json.Jsonb(account["registration"])
                    if account.get("registration") is not None
                    else None,
                ),
            )
        )

    async def ensure(self, account: dict, spec: dict) -> None:
        try:
            prepared = await self.prepare_dependency(account, spec)
        except incoming_operations.MissingDependency as missing:
            await self.ensure(account, missing.spec)
            return await self.ensure(account, spec)
        async with self.db.transaction() as connection:
            if not await self.current(connection, account):
                raise asyncio.CancelledError
            await connection.execute(COUNTER_ACCOUNT_SQL, (account["uuid"],))
            await connection.execute(TRANSACTION_SQL)
            await self.ensure_dependency(connection, account, prepared)

    async def prepare_batch(self, account: dict, messages: list[dict]) -> dict:
        subscriptions = account["subscribed_streams"]
        if subscriptions is not None:
            messages = [
                item
                for item in messages
                if item["type"] != "stream" or item["stream_id"] in subscriptions
            ]
        scope = (account["project_id"], account["provider_uuid"])
        uuid_strings: dict = {}
        owner = incoming_operations._uuid_text(uuid_strings, account["owner_user_uuid"])
        provider = incoming_operations._uuid_text(
            uuid_strings, account["provider_uuid"]
        )
        people = await self.db.sql(PEOPLE_SQL, scope)
        users = {row["external_account_id"]: row["owner_user_uuid"] for row in people}
        needed = {str(item["sender_id"]) for item in messages}
        for item in messages:
            needed.update(str(r["user_id"]) for r in item.get("reactions", []))
            if item["type"] != "stream":
                needed.update(str(r["id"]) for r in item["display_recipient"])
        refs = incoming_operations.references(messages)
        needed.update(refs["people"])
        for remote in sorted(needed - users.keys()):
            await self.ensure(account, {"kind": "user", "identity": remote})
        if needed - users.keys():
            people = await self.db.sql(PEOPLE_SQL, scope)
            users = {
                row["external_account_id"]: row["owner_user_uuid"] for row in people
            }
        streams = await self.db.sql(STREAMS_SQL, (account["owner_user_uuid"], *scope))
        stream_map = {row["provider_identity"]: row for row in streams}
        for item in messages:
            remote = incoming_operations.stream_identity(account, item)
            if remote in stream_map and (
                item["type"] == "stream" or stream_map[remote]["active"] is not None
            ):
                continue
            spec = {
                "kind": "stream_binding",
                "identity": remote,
                "stream_identity": remote,
                "user": account["external_account_id"],
            }
            if item["type"] != "stream":
                spec["recipients"] = item["display_recipient"]
            await self.ensure(account, spec)
            streams = await self.db.sql(
                STREAMS_SQL, (account["owner_user_uuid"], *scope)
            )
            stream_map = {row["provider_identity"]: row for row in streams}
        # An unsubscribed account must not regain access from old history.
        messages = [
            item
            for item in messages
            if stream_map[incoming_operations.stream_identity(account, item)]["active"]
        ]
        topics = await self.db.sql(
            """
            SELECT topic.*,stream.name AS stream_name FROM messenger_topics topic
            JOIN messenger_streams stream ON stream.uuid=topic.stream_uuid AND stream.project_id=topic.project_id
            WHERE topic.project_id=%s AND topic.provider_uuid=%s AND topic.stream_uuid=ANY(%s::uuid[])
        """,
            (*scope, [row["uuid"] for row in streams]),
        )
        known = await self.db.sql(
            MESSAGES_SQL, (*scope, [str(m["id"]) for m in messages])
        )
        identities = {row["provider_identity"]: row["uuid"] for row in known}
        placements = {
            (row["uuid"], row["stream_uuid"]): row["placement_uuid"] for row in known
        }
        public_ids = {}
        for item in messages:
            remote = str(item["id"])
            identifier = identities.setdefault(
                remote,
                uuid.uuid5(
                    account["project_id"],
                    f"{provider}:message:{remote}",
                ),
            )
            stream_uuid = stream_map[
                incoming_operations.stream_identity(account, item)
            ]["uuid"]
            public_ids[remote] = placements.get(
                (identifier, stream_uuid)
            ) or uuid.uuid5(
                identifier, incoming_operations._uuid_text(uuid_strings, stream_uuid)
            )
        prepared = {"catalog": people, "streams": streams, "topics": topics}
        stickers = await incoming_stickers.catalog(self.db.sql, account, messages)
        files, context_files = await self.prepare_files(
            account, messages, stream_map, users, stickers
        )
        context_base = incoming_operations.conversion_context_base(
            account, prepared, uuid_strings=uuid_strings
        )
        batch: dict = {
            table: []
            for table in (
                "messenger_topics",
                "messenger_user_topic_bindings",
                "messenger_message_contents",
                "messenger_messages",
                "messenger_message_placements",
                "messenger_user_message_bindings",
                "messenger_user_message_unreads",
                "messenger_user_message_stars",
                "messenger_user_message_mentions",
                "messenger_message_reaction_facts",
                "m_workspace_files",
                "zulip_entity_links",
            )
        }
        topic_map = {row["provider_identity"]: row for row in topics}
        named_topics: dict[tuple, dict] = {}
        for row in topics:
            if row["provider_identity"] is not None:
                continue
            named_topics.setdefault(
                (row["stream_uuid"], row["name"], row["is_done"]), row
            )
        new_topics: dict[str, dict] = {}
        personal_topics: dict[object, dict] = {}
        content_pages: dict[tuple, dict] = {}
        snapshots = await self.db.sql(
            """
            SELECT DISTINCT ON (delivery.message_uuid,contents.provider_content)
                delivery.message_uuid,contents.provider_content,contents.workspace_content
            FROM bridge_zulip_v5_deliveries delivery
            JOIN bridge_zulip_v5_content_snapshots snapshot ON snapshot.delivery_uuid=delivery.uuid
            JOIN messenger_message_contents contents ON contents.uuid=snapshot.content_uuid
            WHERE delivery.project_id=%s AND delivery.message_uuid=ANY(%s::uuid[])
            ORDER BY delivery.message_uuid,contents.provider_content,snapshot.created_at DESC
        """,
            (account["project_id"], list(identities.values())),
        )
        original = {
            (r["message_uuid"], r["provider_content"]): r["workspace_content"]
            for r in snapshots
        }
        for item in messages:
            remote = incoming_operations.stream_identity(account, item)
            stream = stream_map[remote]
            subject = item["subject"] if item["type"] == "stream" else ""
            topic_identity = f"{remote}:{subject}"
            topic = topic_map.get(topic_identity)
            if topic is None:
                topic = named_topics.get(
                    (
                        stream["uuid"],
                        incoming_operations.topic_name(stream, subject),
                        subject.startswith("✔ "),
                    )
                )
            if topic is None:
                topic = new_topics.setdefault(
                    topic_identity,
                    {
                        "uuid": uuid.uuid5(stream["uuid"], subject.lower()),
                        "project_id": account["project_id"],
                        "stream_uuid": stream["uuid"],
                        "name": incoming_operations.topic_name(stream, subject),
                        "is_done": subject.startswith("✔ "),
                        **incoming_operations.origin(account, topic_identity),
                    },
                )
            personal_topics[topic["uuid"]] = {
                "uuid": uuid.uuid5(topic["uuid"], owner),
                "project_id": account["project_id"],
                "user_uuid": account["owner_user_uuid"],
                "topic_uuid": topic["uuid"],
                **incoming_operations.origin(
                    account, f"{topic_identity}:{account['external_account_id']}"
                ),
            }
            identifier = identities[str(item["id"])]
            placement = public_ids[str(item["id"])]
            context = incoming_operations.conversion_context(
                account, item, stream, topic, placement, prepared, base=context_base
            )
            context["stickers"] = item.get("_stickers", {})
            for target, path in item.get("_files", []):
                record = files[(stream["uuid"], path)]
                if "missing" in record:
                    reason = {
                        404: "deleted_files",
                        "path_too_long": "oversized_file_paths",
                    }.get(record["missing"], "inaccessible_files")
                    context.setdefault(reason, set()).add(target)
                else:
                    context["files"][target] = message_conversion.file_urn(
                        incoming_operations._uuid_text(uuid_strings, record["uuid"]),
                        record["content_type"],
                    )
            payload = original.get((identifier, item["content"]))
            if payload is None:
                payload = message_conversion.zulip_to_workspace_cached(item, context)[0]
            content_key = (str(payload), item["content"])
            page = content_pages.setdefault(
                content_key,
                {
                    "uuid": uuid.uuid4(),
                    "workspace_content": payload,
                    "provider_content": item["content"],
                },
            )
            created = datetime.datetime.fromtimestamp(
                item["timestamp"], datetime.timezone.utc
            )
            edited = datetime.datetime.fromtimestamp(
                item.get("last_edit_timestamp") or item["timestamp"],
                datetime.timezone.utc,
            )
            reactions: dict[str, int] = {}
            reaction_users: dict[str, list] = {}
            for reaction in item.get("reactions", []):
                name = (
                    emoji.name_for_code(reaction["emoji_code"], reaction["emoji_name"])
                    if reaction["reaction_type"] == "unicode_emoji"
                    else reaction["emoji_name"]
                )
                identity = f"{item['id']}:{reaction['user_id']}:{reaction['reaction_type']}:{reaction['emoji_code']}"
                actor = users[str(reaction["user_id"])]
                fact = {
                    "uuid": uuid.uuid5(identifier, identity),
                    "project_id": account["project_id"],
                    "canonical_message_uuid": identifier,
                    "placement_uuid": placement,
                    "user_uuid": actor,
                    "emoji_name": name,
                    **incoming_operations.origin(account, identity),
                }
                batch["messenger_message_reaction_facts"].append(fact)
                reactions[name] = reactions.get(name, 0) + 1
                reaction_users.setdefault(name, []).append(
                    incoming_operations._uuid_text(uuid_strings, actor)
                )
                batch["zulip_entity_links"].append(
                    {
                        "project_id": account["project_id"],
                        "entity_type": "reaction",
                        "entity_uuid": fact["uuid"],
                        "provider_uuid": account["provider_uuid"],
                        "external_account_uuid": account["uuid"],
                        "provider_identity": identity,
                        "data": {
                            k: reaction[k]
                            for k in ("emoji_name", "emoji_code", "reaction_type")
                        },
                    }
                )
            batch["messenger_messages"].append(
                {
                    "uuid": identifier,
                    "project_id": account["project_id"],
                    "author_uuid": users[str(item["sender_id"])],
                    "content_uuid": page["uuid"],
                    "created_at": created.replace(tzinfo=None),
                    "content_updated_at": edited.replace(tzinfo=None),
                    "reactions": reactions,
                    "reaction_users": {
                        k: v
                        for k, v in reaction_users.items()
                        if len(v) <= self.reaction_user_limit
                    },
                    **incoming_operations.origin(account, str(item["id"])),
                }
            )
            batch["messenger_message_placements"].append(
                {
                    "uuid": placement,
                    "project_id": account["project_id"],
                    "message_uuid": identifier,
                    "stream_uuid": stream["uuid"],
                    "topic_uuid": topic["uuid"],
                    "created_at": created.replace(tzinfo=None),
                }
            )
            batch["messenger_user_message_bindings"].append(
                {
                    "uuid": uuid.uuid5(placement, owner),
                    "project_id": account["project_id"],
                    "placement_uuid": placement,
                    "user_uuid": account["owner_user_uuid"],
                }
            )
            flag = {
                "project_id": account["project_id"],
                "user_uuid": account["owner_user_uuid"],
                "placement_uuid": placement,
                "stream_uuid": stream["uuid"],
                "topic_uuid": topic["uuid"],
            }
            if "read" not in item["flags"]:
                batch["messenger_user_message_unreads"].append(flag)
            if "starred" in item["flags"]:
                batch["messenger_user_message_stars"].append(flag)
            if f"](urn:user:{owner})" in payload.get("content", "").lower():
                batch["messenger_user_message_mentions"].append(flag)
        batch["messenger_topics"] = list(new_topics.values())
        batch["messenger_user_topic_bindings"] = list(personal_topics.values())
        batch["messenger_message_contents"] = list(content_pages.values())
        for (stream_uuid, path), record in files.items():
            if "missing" in record:
                continue
            batch["m_workspace_files"].append(record)
            batch["zulip_entity_links"].append(
                {
                    "project_id": account["project_id"],
                    "entity_type": "file",
                    "entity_uuid": record["uuid"],
                    "provider_uuid": account["provider_uuid"],
                    "external_account_uuid": account["uuid"],
                    "provider_identity": path,
                    "data": {"account_identity": account["external_account_id"]},
                }
            )
        # Keep the exact resolver snapshot used above. Reading a newer catalog
        # after merge could otherwise certify a payload prepared with old mappings.
        batch["_context"] = {
            "poll_refresh": [
                (identities[str(item["id"])], item["id"], poll.revision)
                for item in messages
                if (poll := poll_conversion.read(item)) is not None
            ],
            "catalog": people,
            "streams": streams,
            # New topics are used for their own placements, but cross-message
            # references were converted with the pre-merge resolver snapshot.
            "topics": topics,
            "files": context_files,
            "stickers": stickers,
            "edited": {
                str(row["uuid"]): row["content_updated_at"]
                for row in batch["messenger_messages"]
            },
        }
        return batch

    async def prepare_files(
        self, account: dict, messages: list, streams: dict, users: dict, stickers: dict
    ) -> tuple[dict[tuple, dict], list[dict]]:
        targets: dict[tuple, list[tuple[dict, str, str | None]]] = {}
        for item in messages:
            stream = streams[incoming_operations.stream_identity(account, item)]["uuid"]
            item["_files"] = []
            item.pop("_stickers", None)
            for target, label in message_conversion.get_zulip_file_links(item, {}):
                endpoint = message_conversion.parse_url(
                    target, account["settings"]["server_url"]
                )
                if endpoint is None or endpoint.hostname != account["hostname"]:
                    continue
                path = message_conversion.zulip_upload_path(endpoint.path)
                if path is None:
                    continue
                identifier = (
                    incoming_stickers.marker(account, target, label)
                    if stickers
                    else None
                )
                targets.setdefault((stream, path), []).append(
                    (item, target, identifier)
                )
        existing = await self.db.sql(
            FILES_SQL,
            (
                account["project_id"],
                account["provider_uuid"],
                list({path for _, path in targets}),
            ),
        )
        by_path = {
            (row["stream_uuid"], row["provider_identity"]): row
            for row in existing
            if (row["stream_uuid"], row["provider_identity"]) in targets
        }
        files: dict[tuple, dict] = {}
        blobs: dict[tuple, dict] = {}
        downloaded: dict[str, dict] = {}
        for (stream, path), links in targets.items():
            decisions, upload = await incoming_stickers.verify(
                self.http,
                account,
                path,
                (identifier for _, _, identifier in links),
                stickers,
            )
            file_item = None
            for item, target, identifier in links:
                if identifier is not None and identifier in decisions:
                    item.setdefault("_stickers", {}).setdefault(target, {})[
                        identifier
                    ] = decisions[identifier]
                else:
                    item["_files"].append((target, path))
                    file_item = item
            if file_item is None:
                continue
            item = file_item
            if not base.FileProviderIdentity().validate(path):
                files[(stream, path)] = {"missing": "path_too_long"}
                continue
            known = by_path.get((stream, path))
            if known is None:
                if path not in downloaded:
                    if upload is None:
                        upload = await incoming_stickers.download(
                            self.http, account, path
                        )
                    if isinstance(upload, int):
                        downloaded[path] = {"missing": upload}
                    else:
                        content, content_type = upload
                        digest = hashlib.sha256(content).hexdigest()
                        key = (digest, len(content))
                        if key not in blobs:
                            found = await self.db.sql(
                                """
                                SELECT storage_type,storage_id,storage_object_id
                                FROM m_workspace_files WHERE project_id=%s AND hash=%s
                                  AND size_bytes=%s AND storage_type='s3' LIMIT 1
                            """,
                                (account["project_id"], *key),
                            )
                            if found:
                                blobs[key] = found[0]
                            else:
                                object_id = (
                                    f"history/sha256/{account['project_id']}/{digest}"
                                )
                                stored = await asyncio.to_thread(
                                    file_storage.save_workspace_file,
                                    uuid.uuid4(),
                                    content,
                                    storage_object_id=object_id,
                                )
                                blobs[key] = {
                                    "storage_type": stored.storage_type,
                                    "storage_id": stored.storage_id,
                                    "storage_object_id": stored.storage_object_id,
                                }
                        downloaded[path] = {
                            "hash": digest,
                            "size_bytes": len(content),
                            "content_type": content_type,
                            **blobs[key],
                        }
                if "missing" in downloaded[path]:
                    files[(stream, path)] = downloaded[path]
                    continue
                known = {
                    "uuid": uuid.uuid5(
                        stream, f"{account['provider_uuid']}:file:{path}"
                    ),
                    "project_id": account["project_id"],
                    "stream_uuid": stream,
                    "user_uuid": users[str(item["sender_id"])],
                    "name": urllib.parse.unquote(path.rsplit("/", 1)[1]),
                    "created_at": datetime.datetime.fromtimestamp(
                        item["timestamp"], datetime.timezone.utc
                    ),
                    **downloaded[path],
                    **incoming_operations.origin(account, path),
                }
                await asyncio.to_thread(
                    file_storage.save_workspace_file_metadata,
                    file_storage.WorkspaceFileMetadata(
                        uuid=known["uuid"],
                        project_id=known["project_id"],
                        stream_uuid=stream,
                        owner_uuid=known["user_uuid"],
                        name=known["name"],
                        description="",
                        content_type=known["content_type"],
                        size_bytes=known["size_bytes"],
                        sha256=known["hash"],
                        created_at=known["created_at"],
                    ),
                    known["storage_type"],
                )
            columns = (
                "uuid",
                "project_id",
                "stream_uuid",
                "user_uuid",
                "name",
                "created_at",
                "hash",
                "size_bytes",
                "content_type",
                "storage_type",
                "storage_id",
                "storage_object_id",
                "source_name",
                "provider_uuid",
                "provider_identity",
                "status",
            )
            files[(stream, path)] = {key: known[key] for key in columns}
        # A previously imported file may still exist for a path we now
        # recognize as a sticker. Keep it in the receipt context without
        # relinking it as a regular attachment.
        by_path.update((key, row) for key, row in files.items() if "missing" not in row)
        return files, list(by_path.values())

    async def merge_batch(
        self, connection: typing.Any, account: dict, batch: dict
    ) -> None:
        await execute(connection, "setup", TRANSACTION_SQL)
        await create_stages(connection, batch)
        streams = {row["stream_uuid"] for row in batch["messenger_message_placements"]}
        await lock_memberships(
            connection,
            account["project_id"],
            account["owner_user_uuid"],
            {
                row["uuid"]: row["membership_generation"]
                for row in batch["_context"]["streams"]
                if row["uuid"] in streams
            },
        )
        await connection.execute(
            "SELECT uuid FROM messenger_topics WHERE project_id=%s AND uuid=ANY(%s::uuid[]) ORDER BY uuid FOR KEY SHARE",
            (
                account["project_id"],
                list(
                    {row["topic_uuid"] for row in batch["messenger_message_placements"]}
                ),
            ),
        )
        identifiers = sorted(
            (row["uuid"] for row in batch["messenger_messages"]), key=str
        )
        await connection.execute(
            "SELECT messenger_lock_message(%s,identifier) FROM unnest(%s::uuid[]) identifier ORDER BY identifier",
            (account["project_id"], identifiers),
        )
        deleted = {
            row["canonical_message_uuid"]
            for row in await incoming_operations.rows(
                connection,
                "SELECT canonical_message_uuid FROM messenger_message_delete_tombstones "
                "WHERE project_id=%s AND canonical_message_uuid=ANY(%s::uuid[])",
                (account["project_id"], identifiers),
            )
        }
        if deleted:
            batch = {**batch}
            batch["messenger_messages"] = [
                row for row in batch["messenger_messages"] if row["uuid"] not in deleted
            ]
            batch["messenger_message_placements"] = [
                row
                for row in batch["messenger_message_placements"]
                if row["message_uuid"] not in deleted
            ]
            placements = {row["uuid"] for row in batch["messenger_message_placements"]}
            for table in (
                "messenger_user_message_bindings",
                "messenger_user_message_unreads",
                "messenger_user_message_stars",
                "messenger_user_message_mentions",
            ):
                batch[table] = [
                    row for row in batch[table] if row["placement_uuid"] in placements
                ]
            batch["messenger_message_reaction_facts"] = [
                row
                for row in batch["messenger_message_reaction_facts"]
                if row["canonical_message_uuid"] not in deleted
            ]
            batch["zulip_entity_links"] = [
                row
                for row in batch["zulip_entity_links"]
                if row["entity_uuid"] not in deleted
            ]
        for table, values in batch.items():
            if table != "_context":
                await stage(connection, table, values)
        for table in (
            "messenger_topics",
            "messenger_user_topic_bindings",
            "m_workspace_files",
        ):
            if batch[table]:
                await merge(
                    connection,
                    table,
                    list(batch[table][0]),
                    key=("uuid",)
                    if table == "m_workspace_files"
                    else ("project_id", "uuid"),
                )
        await execute(
            connection,
            "insert.contents",
            """
            INSERT INTO messenger_message_contents(uuid,workspace_content,provider_content)
            SELECT DISTINCT ON (src.workspace_content_hash,src.provider_content_hash)
                   src.uuid,src.workspace_content,src.provider_content
            FROM history_messenger_message_contents src
            LEFT JOIN messenger_message_contents dst
              ON dst.workspace_content_hash=src.workspace_content_hash
             AND dst.provider_content_hash IS NOT DISTINCT FROM src.provider_content_hash
            WHERE dst.uuid IS NULL ON CONFLICT DO NOTHING
        """,
        )
        await execute(
            connection,
            "remap.contents",
            """
            UPDATE history_messenger_messages message SET content_uuid=dst.uuid
            FROM history_messenger_message_contents src
            JOIN messenger_message_contents dst
              ON dst.workspace_content_hash=src.workspace_content_hash
             AND dst.provider_content_hash IS NOT DISTINCT FROM src.provider_content_hash
            WHERE message.content_uuid=src.uuid
        """,
        )
        # History can be prepared before a newer realtime poll observation.
        # Keep that interactive payload under the root lock; the durable inbox
        # refresh below fetches current provider votes after this merge commits.
        await execute(
            connection,
            "preserve.polls",
            """
            UPDATE history_messenger_messages src SET content_uuid=dst.content_uuid
            FROM messenger_messages dst
            JOIN messenger_message_contents contents ON contents.uuid=dst.content_uuid
            WHERE dst.project_id=src.project_id AND dst.uuid=src.uuid
              AND contents.workspace_content->>'kind'='poll'
            """,
        )
        if batch["messenger_messages"]:
            await merge(
                connection,
                "messenger_messages",
                list(batch["messenger_messages"][0]),
                [
                    "author_uuid",
                    "content_uuid",
                    "content_updated_at",
                    "provider_identity",
                ],
            )
        # A canonical provider message has one destination; removing its old
        # placement lets the database cascade dependent rows.
        await execute(
            connection,
            "delete.placements",
            """
            DELETE FROM messenger_message_placements dst
            USING history_messenger_message_placements src,messenger_streams stream
            WHERE dst.project_id=src.project_id AND dst.message_uuid=src.message_uuid
              AND dst.stream_uuid<>src.stream_uuid AND stream.project_id=dst.project_id
              AND stream.uuid=dst.stream_uuid AND stream.provider_uuid=%s AND stream.source_name='zulip'
        """,
            (account["provider_uuid"],),
        )
        for table, updates in (
            ("messenger_message_placements", ["topic_uuid"]),
            ("messenger_user_message_bindings", []),
        ):
            if batch[table]:
                await merge(connection, table, list(batch[table][0]), updates)
        await self.merge_flags(connection)
        await execute(
            connection,
            "delete.reactions",
            """
            DELETE FROM messenger_message_reaction_facts dst USING history_messenger_messages message
            WHERE dst.project_id=message.project_id AND dst.canonical_message_uuid=message.uuid
              AND dst.source_name='zulip' AND dst.provider_uuid=%s AND NOT EXISTS (
                SELECT 1 FROM history_messenger_message_reaction_facts src
                WHERE src.project_id=dst.project_id AND src.canonical_message_uuid=dst.canonical_message_uuid
                  AND src.user_uuid=dst.user_uuid AND src.emoji_name=dst.emoji_name)
        """,
            (account["provider_uuid"],),
        )
        if batch["messenger_message_reaction_facts"]:
            await merge(
                connection,
                "messenger_message_reaction_facts",
                list(batch["messenger_message_reaction_facts"][0]),
                key=("project_id", "canonical_message_uuid", "user_uuid", "emoji_name"),
            )
        await execute(
            connection,
            "update.reaction_snapshot",
            """
            WITH counts AS (
                SELECT message.project_id,message.uuid,fact.emoji_name,count(*) AS total,
                       array_agg(fact.user_uuid ORDER BY fact.user_uuid) AS users
                FROM history_messenger_messages message
                JOIN messenger_message_reaction_facts fact ON fact.project_id=message.project_id
                    AND fact.canonical_message_uuid=message.uuid
                GROUP BY message.project_id,message.uuid,fact.emoji_name
            ), snapshots AS (
                SELECT message.project_id,message.uuid,
                       COALESCE(jsonb_object_agg(counts.emoji_name,counts.total)
                           FILTER(WHERE counts.emoji_name IS NOT NULL),'{}') AS reactions,
                       COALESCE(jsonb_object_agg(counts.emoji_name,counts.users)
                           FILTER(WHERE counts.total<=%s),'{}') AS reaction_users
                FROM history_messenger_messages message
                LEFT JOIN counts ON counts.project_id=message.project_id AND counts.uuid=message.uuid
                GROUP BY message.project_id,message.uuid
            )
            UPDATE messenger_messages dst SET reactions=src.reactions,
                reaction_users=src.reaction_users,updated_at=now()
            FROM snapshots src WHERE dst.project_id=src.project_id AND dst.uuid=src.uuid
              AND (dst.reactions,dst.reaction_users) IS DISTINCT FROM (src.reactions,src.reaction_users)
        """,
            (self.reaction_user_limit,),
        )
        # Existing native/provider facts can already own this user/emoji key.
        await execute(
            connection,
            "remap.reactions",
            """
            UPDATE history_zulip_entity_links link SET entity_uuid=dst.uuid
            FROM history_messenger_message_reaction_facts src
            JOIN messenger_message_reaction_facts dst ON dst.project_id=src.project_id
                AND dst.canonical_message_uuid=src.canonical_message_uuid
                AND dst.user_uuid=src.user_uuid AND dst.emoji_name=src.emoji_name
            WHERE link.entity_type='reaction' AND link.entity_uuid=src.uuid
        """,
        )
        if batch["zulip_entity_links"]:
            await merge(
                connection,
                "zulip_entity_links",
                list(batch["zulip_entity_links"][0]),
                key=(
                    "entity_type",
                    "entity_uuid",
                    "provider_uuid",
                    "external_account_uuid",
                ),
            )
        polls = batch["_context"].get("poll_refresh", [])
        if polls:
            await execute(
                connection,
                "refresh.polls",
                """INSERT INTO zulip_incoming_events
                (project_id,external_account_uuid,provider_uuid,owner_user_uuid,
                 account_identity,queue_id,event_id,payload,ordering_keys)
                SELECT %s,%s,%s,%s,%s,
                       'history-poll:'||src.remote_id||':'||src.revision,0,
                       jsonb_build_object('type','poll_refresh','message_id',src.remote_id),
                       ARRAY['message:'||src.remote_id]
                FROM unnest(%s::uuid[],%s::bigint[],%s::bigint[])
                    src(message_uuid,remote_id,revision)
                JOIN messenger_messages message
                  ON message.project_id=%s AND message.uuid=src.message_uuid
                ON CONFLICT(external_account_uuid,queue_id,event_id) DO NOTHING""",
                (
                    account["project_id"],
                    account["uuid"],
                    account["provider_uuid"],
                    account["owner_user_uuid"],
                    account["external_account_id"],
                    [p[0] for p in polls],
                    [p[1] for p in polls],
                    [p[2] for p in polls],
                    account["project_id"],
                ),
            )
        await self.queue_counters(connection)

    async def merge_flags(
        self,
        connection: typing.Any,
        suffixes: tuple[str, ...] = ("unreads", "stars", "mentions"),
    ) -> None:
        for suffix in suffixes:
            table = "messenger_user_message_" + suffix
            await execute(
                connection,
                "delete." + table,
                f"""
                DELETE FROM {table} dst USING history_messenger_user_message_bindings access
                WHERE dst.project_id=access.project_id AND dst.user_uuid=access.user_uuid
                  AND dst.placement_uuid=access.placement_uuid AND NOT EXISTS (
                    SELECT 1 FROM history_{table} src
                    WHERE (src.project_id,src.user_uuid,src.placement_uuid)=
                          (dst.project_id,dst.user_uuid,dst.placement_uuid))
            """,
            )
            await merge(
                connection,
                table,
                [
                    "project_id",
                    "user_uuid",
                    "placement_uuid",
                    "stream_uuid",
                    "topic_uuid",
                ],
                key=("project_id", "user_uuid", "placement_uuid"),
            )

    async def queue_counters(self, connection: typing.Any) -> None:
        # Keep one dirty scope per topic until the account's history completes.
        await execute(
            connection,
            "queue.counters",
            """
            INSERT INTO messenger_counter_updates(project_id,user_uuid,stream_uuid,topic_uuid,publish_updates)
            SELECT DISTINCT access.project_id,access.user_uuid,placement.stream_uuid,placement.topic_uuid,false
            FROM history_messenger_user_message_bindings access
            JOIN history_messenger_message_placements placement ON placement.project_id=access.project_id
                AND placement.uuid=access.placement_uuid
            ORDER BY 1,2,4
            ON CONFLICT(project_id,user_uuid,topic_uuid) DO UPDATE
                SET revision=EXCLUDED.revision,next_retry_at=NULL
        """,
        )
        await execute(
            connection, "notify.counters", "SELECT pg_notify('workspace_counters','')"
        )

    async def prepare_flags(self, account: dict, messages: list[dict]) -> dict | None:
        records = await self.db.sql(
            """
            SELECT message.provider_identity,access.*,placement.message_uuid,placement.stream_uuid,placement.topic_uuid,member.membership_generation
            FROM messenger_messages message
            JOIN LATERAL (
                SELECT * FROM messenger_message_placements
                WHERE project_id=message.project_id AND message_uuid=message.uuid OFFSET 0
            ) placement ON true
            JOIN LATERAL (
                SELECT * FROM messenger_user_message_bindings
                WHERE project_id=placement.project_id AND placement_uuid=placement.uuid AND user_uuid=%s LIMIT 1
            ) access ON true
            JOIN LATERAL (
                SELECT membership_generation FROM messenger_stream_bindings
                WHERE project_id=placement.project_id AND stream_uuid=placement.stream_uuid
                  AND user_uuid=access.user_uuid AND active LIMIT 1
            ) member ON true
            WHERE message.project_id=%s AND message.provider_uuid=%s
                AND message.provider_identity=ANY(%s::text[])
        """,
            (
                account["owner_user_uuid"],
                account["project_id"],
                account["provider_uuid"],
                [str(item["id"]) for item in messages],
            ),
        )
        if len(records) != len(messages):
            return None
        by_id = {row["provider_identity"]: row for row in records}
        batch: dict = {
            table: []
            for table in (
                "messenger_message_placements",
                "messenger_user_message_bindings",
                "messenger_user_message_unreads",
                "messenger_user_message_stars",
            )
        }
        for item in messages:
            record = by_id[str(item["id"])]
            batch["messenger_message_placements"].append(
                {
                    key: record[key]
                    for key in (
                        "project_id",
                        "message_uuid",
                        "stream_uuid",
                        "topic_uuid",
                    )
                }
                | {"uuid": record["placement_uuid"]}
            )
            batch["messenger_user_message_bindings"].append(
                {
                    key: record[key]
                    for key in ("uuid", "project_id", "placement_uuid", "user_uuid")
                }
            )
            flag = {
                key: record[key]
                for key in (
                    "project_id",
                    "placement_uuid",
                    "user_uuid",
                    "stream_uuid",
                    "topic_uuid",
                )
            }
            if "read" not in item["flags"]:
                batch["messenger_user_message_unreads"].append(flag)
            if "starred" in item["flags"]:
                batch["messenger_user_message_stars"].append(flag)
        batch["_context"] = {
            "memberships": {
                row["stream_uuid"]: row["membership_generation"] for row in records
            }
        }
        return batch

    async def merge_personal_flags(self, connection: typing.Any, batch: dict) -> None:
        await execute(connection, "setup", TRANSACTION_SQL)
        placements = batch["messenger_message_placements"]
        if not placements:
            return
        await create_stages(connection, batch)
        project = placements[0]["project_id"]
        await lock_memberships(
            connection,
            project,
            batch["messenger_user_message_bindings"][0]["user_uuid"],
            batch["_context"]["memberships"],
        )
        identifiers = sorted({row["message_uuid"] for row in placements}, key=str)
        await connection.execute(
            "SELECT messenger_lock_message(%s,identifier) FROM unnest(%s::uuid[]) identifier ORDER BY identifier",
            (project, identifiers),
        )
        deleted = {
            row["canonical_message_uuid"]
            for row in await incoming_operations.rows(
                connection,
                "SELECT canonical_message_uuid FROM messenger_message_delete_tombstones "
                "WHERE project_id=%s AND canonical_message_uuid=ANY(%s::uuid[])",
                (project, identifiers),
            )
        }
        live = {row["uuid"] for row in placements if row["message_uuid"] not in deleted}
        batch = {
            **batch,
            "messenger_message_placements": [
                row for row in placements if row["uuid"] in live
            ],
        }
        for table in (
            "messenger_user_message_bindings",
            "messenger_user_message_unreads",
            "messenger_user_message_stars",
        ):
            batch[table] = [
                row for row in batch[table] if row["placement_uuid"] in live
            ]
        for table, values in batch.items():
            if table != "_context":
                await stage(connection, table, values)
        await self.merge_flags(connection, ("unreads", "stars"))
        await self.queue_counters(connection)
