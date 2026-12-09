# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

"""Reconcile topics created from Zulip's legacy empty-subject label."""

import datetime
import typing
import uuid

import psycopg

from workspace.bridges.zulip import incoming_operations
from workspace.bridges.zulip import outgoing_operations
from workspace.services import zulip_incoming
from workspace.services import zulip_outgoing


PAGE_SIZE = 100
EMPTY_TOPIC_FEATURE_LEVEL = 334
SELECT_PAIRS_SQL = """
    SELECT stream.uuid AS stream_uuid,stream.provider_uuid,stream.provider_identity AS channel,
           alias.uuid AS alias_uuid, canonical.uuid AS canonical_uuid
    FROM messenger_streams stream
    JOIN messenger_topics canonical
      ON (canonical.project_id,canonical.stream_uuid,canonical.uuid,canonical.provider_uuid)=
         (stream.project_id,stream.uuid,stream.default_topic_uuid,stream.provider_uuid)
     AND canonical.source_name='zulip' AND canonical.provider_identity=stream.provider_identity||':'
    JOIN messenger_topics alias
      ON (alias.project_id,alias.stream_uuid,alias.provider_uuid)=(stream.project_id,stream.uuid,stream.provider_uuid)
     AND alias.source_name='zulip' AND alias.provider_identity=stream.provider_identity||':general chat'
    WHERE stream.project_id=%s AND stream.source_name='zulip' AND NOT stream.private
      AND stream.provider_identity ~ '^[0-9]+$'
"""
SELECT_ACCOUNTS_SQL = """
    SELECT account.* FROM m_external_accounts_v2 account
    JOIN messenger_stream_bindings member
      ON (member.project_id,member.user_uuid)=(account.project_id,account.owner_user_uuid)
    WHERE account.project_id=%s AND account.provider_uuid=%s AND account.provider='zulip'
      AND NOT account.disabled AND account.status<>'new' AND account.settings->>'api_key'<>''
      AND member.stream_uuid=%s AND member.active
    ORDER BY member.created_at,account.uuid
"""
SELECT_PLACEMENTS_SQL = """
    SELECT placement.uuid,placement.created_at,placement.updated_at,
           CASE WHEN message.source_name='zulip' AND message.provider_uuid=%s
                  AND message.provider_identity ~ '^[0-9]+$'
                THEN message.provider_identity END AS provider_id
    FROM messenger_message_placements placement
    JOIN messenger_messages message
      ON (message.project_id,message.uuid)=(placement.project_id,placement.message_uuid)
    WHERE placement.project_id=%s AND placement.topic_uuid=%s
      AND (placement.created_at,placement.uuid)>(%s,%s)
    ORDER BY placement.created_at,placement.uuid LIMIT %s
"""
MOVE_PLACEMENTS_SQL = """
    UPDATE messenger_message_placements AS placement
    SET topic_uuid=%s,updated_at=now()
    FROM unnest(%s::uuid[],%s::timestamp[]) AS confirmed(uuid,updated_at)
    WHERE placement.project_id=%s AND placement.topic_uuid=%s
      AND placement.uuid=confirmed.uuid AND placement.updated_at=confirmed.updated_at
    RETURNING placement.uuid
"""
SELECT_REMAINING_SQL = """
    SELECT count(*) AS count FROM messenger_message_placements
    WHERE project_id=%s AND topic_uuid=%s
"""
SELECT_PENDING_SQL = """
    SELECT 1 FROM zulip_outgoing_intents WHERE project_id=%s AND status IN ('new','checking')
      AND (entity_uuid=%s OR data->>'topic_uuid'=%s) LIMIT 1
"""


async def provider_read(
    http: zulip_outgoing.Http, account: dict, path: str, query: dict | None = None
) -> dict | None:
    try:
        return await http.request(account, "GET", path, query, timeout=10)
    except outgoing_operations.ApiError as error:
        # Older servers with empty-topic support cannot list archived topics.
        if error.status in (401, 403, 404) or (
            error.status == 400 and path.endswith("/topics")
        ):
            return None
        raise RuntimeError(
            f"Zulip returned HTTP {error.status} during topic repair"
        ) from None


async def supported_accounts(
    db: zulip_outgoing.Database,
    http: zulip_outgoing.Http,
    project_id: uuid.UUID,
    pair: dict,
    features: dict[str, int],
) -> list[dict]:
    accounts = []
    for account in await db.sql(
        SELECT_ACCOUNTS_SQL, (project_id, pair["provider_uuid"], pair["stream_uuid"])
    ):
        origin = account["settings"]["server_url"]
        if origin not in features:
            response = await provider_read(http, account, "/server_settings")
            if response is None:
                continue
            features[origin] = response.get("zulip_feature_level", 0)
        if features[origin] >= EMPTY_TOPIC_FEATURE_LEVEL:
            accounts.append(account)
    return accounts


async def confirm_placements(
    http: zulip_outgoing.Http,
    accounts: list[dict],
    channel: int,
    placements: list[dict],
) -> list[dict]:
    pending = {int(row["provider_id"]): row for row in placements if row["provider_id"]}
    confirmed = []
    for account in accounts:
        if not pending:
            break
        response = await provider_read(
            http,
            account,
            "/messages",
            {"message_ids": sorted(pending), "apply_markdown": False},
        )
        if response is None:
            continue
        for item in response["messages"]:
            placement = pending.pop(item["id"], None)
            if (
                placement is not None
                and item["type"] == "stream"
                and item["stream_id"] == channel
                and item["subject"] == ""
            ):
                confirmed.append(placement)
    return confirmed


async def confirm_alias(
    http: zulip_outgoing.Http, accounts: list[dict], channel: int
) -> bool:
    unnamed = False
    for account in accounts:
        response = await provider_read(
            http,
            account,
            f"/users/me/{channel}/topics",
            {"allow_empty_topic_name": True},
        )
        if response is None:
            continue
        names = {topic["name"].casefold() for topic in response["topics"]}
        if "general chat" in names:
            return False
        unnamed = unnamed or "" in names
    return unnamed


async def lock_pair(connection: typing.Any, project_id: uuid.UUID, pair: dict) -> bool:
    matches = await incoming_operations.rows(
        connection,
        SELECT_PAIRS_SQL
        + """
            AND stream.uuid=%s AND stream.provider_uuid=%s AND stream.provider_identity=%s
            AND alias.uuid=%s AND canonical.uuid=%s
            FOR NO KEY UPDATE OF stream NOWAIT FOR UPDATE OF alias,canonical NOWAIT
        """,
        (
            project_id,
            pair["stream_uuid"],
            pair["provider_uuid"],
            pair["channel"],
            pair["alias_uuid"],
            pair["canonical_uuid"],
        ),
    )
    return bool(matches)


async def move_batch(
    db: zulip_outgoing.Database,
    operations: incoming_operations.Operations,
    project_id: uuid.UUID,
    pair: dict,
    confirmed: list[dict],
) -> int:
    async with db.transaction() as connection:
        if not await lock_pair(connection, project_id, pair):
            return 0
        await connection.execute(zulip_incoming.INCOMING_TRANSACTION_SQL)
        moved = await incoming_operations.rows(
            connection,
            MOVE_PLACEMENTS_SQL,
            (
                pair["canonical_uuid"],
                [row["uuid"] for row in confirmed],
                [row["updated_at"] for row in confirmed],
                project_id,
                pair["alias_uuid"],
            ),
        )
        for placement in moved:
            await operations.snapshot(
                connection,
                {"project_id": project_id},
                "message",
                placement["uuid"],
                "updated",
                pair["stream_uuid"],
            )
        if moved:
            for topic_uuid in (pair["alias_uuid"], pair["canonical_uuid"]):
                await operations.counters(
                    connection,
                    {"project_id": project_id},
                    {"stream_uuid": pair["stream_uuid"], "topic_uuid": topic_uuid},
                )
        return len(moved)


async def remove_empty_alias(
    db: zulip_outgoing.Database,
    operations: incoming_operations.Operations,
    project_id: uuid.UUID,
    pair: dict,
) -> bool:
    async with db.transaction() as connection:
        if not await lock_pair(connection, project_id, pair):
            return False
        alias_uuid, canonical_uuid = pair["alias_uuid"], pair["canonical_uuid"]
        remaining = await incoming_operations.rows(
            connection, SELECT_REMAINING_SQL, (project_id, alias_uuid)
        )
        if remaining[0]["count"] or await incoming_operations.rows(
            connection, SELECT_PENDING_SQL, (project_id, alias_uuid, str(alias_uuid))
        ):
            return False
        await connection.execute(zulip_incoming.INCOMING_TRANSACTION_SQL)
        await connection.execute(
            "UPDATE m_workspace_drafts SET topic_uuid=%s,revision=revision+1,updated_at=now() "
            "WHERE project_id=%s AND stream_uuid=%s AND topic_uuid=%s",
            (canonical_uuid, project_id, pair["stream_uuid"], alias_uuid),
        )
        account = {"project_id": project_id}
        await operations.merge_topic_bindings(
            connection,
            account,
            {"uuid": alias_uuid},
            {"uuid": canonical_uuid, "provider_identity": pair["channel"] + ":"},
            False,
        )
        await operations.empty_topic(connection, account, alias_uuid)
        await operations.snapshot(
            connection, account, "topic", canonical_uuid, "updated", pair["stream_uuid"]
        )
        return True


async def reconcile(
    db: zulip_outgoing.Database,
    http: zulip_outgoing.Http,
    project_id: uuid.UUID,
    stream_uuid: uuid.UUID | None = None,
    *,
    apply: bool = False,
) -> list[dict]:
    pairs = await db.sql(
        SELECT_PAIRS_SQL
        + " AND (%s::uuid IS NULL OR stream.uuid=%s) ORDER BY stream.uuid,alias.uuid",
        (project_id, stream_uuid, stream_uuid),
    )
    operations = incoming_operations.Operations(db, http)
    features: dict[str, int] = {}
    results = []
    for pair in pairs:
        result: dict = {
            "stream_uuid": str(pair["stream_uuid"]),
            "checked": 0,
            "confirmed": 0,
            "moved": 0,
            "alias_confirmed": False,
            "removed": False,
        }
        try:
            accounts = await supported_accounts(db, http, project_id, pair, features)
            channel = int(pair["channel"])
            cursor = (datetime.datetime.min, uuid.UUID(int=0))
            while placements := await db.sql(
                SELECT_PLACEMENTS_SQL,
                (
                    pair["provider_uuid"],
                    project_id,
                    pair["alias_uuid"],
                    *cursor,
                    PAGE_SIZE,
                ),
            ):
                cursor = (placements[-1]["created_at"], placements[-1]["uuid"])
                result["checked"] += len(placements)
                confirmed = await confirm_placements(
                    http, accounts, channel, placements
                )
                result["confirmed"] += len(confirmed)
                if apply and confirmed:
                    result["moved"] += await move_batch(
                        db, operations, project_id, pair, confirmed
                    )
            accounted_for = result["moved"] if apply else result["confirmed"]
            if result["checked"] == accounted_for:
                result["alias_confirmed"] = await confirm_alias(http, accounts, channel)
            if apply and result["alias_confirmed"]:
                result["removed"] = await remove_empty_alias(
                    db, operations, project_id, pair
                )
        except psycopg.errors.LockNotAvailable:
            result["retry"] = "topic changed concurrently"
        results.append(result)
    return results
