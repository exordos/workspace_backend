# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import asyncio
import concurrent.futures
import contextlib
import datetime
import hashlib
import importlib.util
import json
import os
import pathlib
import socket
import threading
import time
import uuid
from unittest import mock

import psycopg
import pytest
from oslo_config import cfg
from psycopg import rows
from restalchemy.common import contexts
from restalchemy.storage.sql import migrations, sessions

from workspace.bridges.zulip import (
    content_cache,
    incoming_operations,
    message_conversion,
)
from workspace.cmd import messenger_worker
from workspace.common import mutation_journal_opts
from workspace.messenger_api import file_storage, publication, websocket_service
from workspace.messenger_api.dm import external_models, helpers
from workspace.services import zulip_history, zulip_incoming, zulip_outgoing
from workspace.services.messenger_workers import (
    counters,
    mutation_runtime,
    v2_projection,
)
from workspace.tests.integration import conftest
from workspace.tests.integration import test_mutation_journal as journal_tests


@pytest.fixture
def incoming(api, db, _test_database_url):
    conftest.seed_workspace_user(db, uuid.UUID(api.user_uuid), f"user-{api.user_uuid}")
    account = external_models.ExternalAccount(
        project_id=uuid.UUID(api.project_id),
        owner_user_uuid=uuid.UUID(api.user_uuid),
        provider="zulip",
        external_account_id="7",
        status="active",
        settings={
            "server_url": "https://zulip.example.com",
            "email": "user@example.com",
            "api_key": "test-key",
        },
    )
    account.insert()
    db.execute(
        incoming_operations.REGISTER_USER_SQL,
        (account.project_id, account.owner_user_uuid),
    )
    with db.cursor(row_factory=rows.dict_row) as cursor:
        cursor.execute(zulip_incoming.SELECT_ACCOUNTS_SQL)
        data = next(row for row in cursor.fetchall() if row["uuid"] == account.uuid)
    http = mock.Mock(request=mock.AsyncMock())
    http.request.return_value = {
        "stream": {"stream_id": 42, "name": "Channel", "description": ""}
    }
    yield api, db, data, http, _test_database_url
    db.execute("DELETE FROM m_external_accounts_v2 WHERE uuid=%s", (account.uuid,))


def event(content="Hello", identifier=101):
    return {
        "type": "message",
        "message": {
            "id": identifier,
            "sender_id": 7,
            "content": content,
            "type": "stream",
            "stream_id": 42,
            "subject": "General",
            "flags": [],
            "timestamp": int(datetime.datetime.now(datetime.timezone.utc).timestamp()),
        },
    }


def direct_event(content="Hello", identifier=101, *, sender=7, peer=8):
    value = event(content, identifier)
    message = value["message"]
    message.update(
        type="private",
        sender_id=sender,
        recipient_id=1,
        display_recipient=[
            {"id": sender, "full_name": "Sender"},
            {"id": peer, "full_name": "Peer"},
        ],
    )
    message.pop("stream_id")
    message.pop("subject")
    return value


def test_poll_import_is_interactive_without_reusing_another_messages_votes(incoming):
    api, *_ = incoming
    first = event("/poll Deployment?\nMonday\nTuesday", 721)
    first["message"]["submessages"] = [
        {
            "sender_id": 7,
            "msg_type": "widget",
            "content": json.dumps(
                {
                    "widget_type": "poll",
                    "extra_data": {
                        "question": "Deployment?",
                        "options": ["Monday", "Tuesday"],
                    },
                }
            ),
        },
        {
            "sender_id": 8,
            "msg_type": "widget",
            "content": json.dumps(
                {
                    "type": "vote",
                    "key": "canned,1",
                    "vote": 1,
                }
            ),
        },
    ]
    second = event(first["message"]["content"], 722)
    second["message"]["submessages"] = first["message"]["submessages"][:1]
    apply(
        incoming,
        {
            "type": "realm_user",
            "op": "add",
            "person": {
                "user_id": 8,
                "full_name": "Voter",
                "email": "voter@example.test",
            },
        },
        first,
        second,
    )
    messages = api.get("/v1/messenger/messages/").json()
    assert len(messages) == 2
    assert all(m["payload"]["kind"] == "poll" for m in messages)
    assert all(m["payload"]["questions"][0]["text"] == "Deployment?" for m in messages)
    assert sorted(m["poll_state"]["voter_count"] for m in messages) == [0, 1]


def test_repeated_incoming_content_reuses_conversion_and_page(incoming):
    api, db, *_ = incoming
    with mock.patch.object(
        message_conversion,
        "zulip_to_workspace_cached",
        wraps=message_conversion.zulip_to_workspace_cached,
    ) as convert:
        apply(
            incoming, event("Reusable **text**", 701), event("Reusable **text**", 702)
        )
    assert convert.call_count == 1
    messages = api.get("/v1/messenger/messages/").json()
    assert len(messages) == 2
    assert len({message["uuid"] for message in messages}) == 2
    assert db.execute(
        "SELECT count(DISTINCT content_uuid) FROM messenger_messages WHERE uuid IN "
        "(SELECT message_uuid FROM messenger_message_placements WHERE uuid=ANY(%s))",
        ([uuid.UUID(message["uuid"]) for message in messages],),
    ).fetchone() == (1,)


@pytest.mark.parametrize("text", ["> Quoted text", "```math\nx+y\n```"])
def test_identity_dependent_incoming_content_keeps_each_message_reference(
    incoming, text
):
    api, db, *_ = incoming
    with mock.patch.object(
        message_conversion,
        "zulip_to_workspace_cached",
        wraps=message_conversion.zulip_to_workspace_cached,
    ) as convert:
        apply(incoming, event(text, 711), event(text, 712))
    assert convert.call_count == 2
    messages = api.get("/v1/messenger/messages/").json()
    assert len(messages) == 2
    assert messages[0]["payload"] != messages[1]["payload"]
    assert db.execute(
        "SELECT count(*) FROM bridge_zulip_v5_content_snapshots cache "
        "JOIN messenger_message_contents contents ON contents.uuid=cache.content_uuid "
        "WHERE cache.direction='incoming' AND cache.delivery_uuid IS NULL "
        "AND contents.provider_content=%s",
        (text,),
    ).fetchone() == (0,)


def test_conversion_cache_collision_cannot_reuse_another_source(incoming):
    api, _db, account, *_ = incoming
    fixed_key = content_cache.key(account["provider_uuid"], "incoming", "fixed", {})
    with mock.patch.object(content_cache, "key", return_value=fixed_key):
        apply(incoming, event("First text", 721), event("Second text", 722))
    messages = api.get("/v1/messenger/messages/").json()
    assert {message["payload"]["content"] for message in messages} == {
        "First text",
        "Second text",
    }


def apply(incoming, *events, reaction_user_limit=5):
    api, db, account, http, database_url = incoming

    async def run():
        database = zulip_outgoing.Database(database_url)
        await database.open()
        operations = incoming_operations.Operations(
            database, http, reaction_user_limit=reaction_user_limit
        )
        try:
            for value in events:
                prepared = await prepare_dependencies(
                    operations, database, account, value
                )
                async with database.transaction() as connection:
                    await connection.execute(zulip_incoming.INCOMING_TRANSACTION_SQL)
                    await operations.apply(connection, account, prepared)
        finally:
            await database.close()

    asyncio.run(run())
    publish()


def publish():
    with contexts.Context().session_manager() as session:
        projects = session.execute(
            "SELECT DISTINCT project_id FROM messenger_publication_outbox", ()
        ).fetchall()
    for row in projects:
        while True:
            with contexts.Context().session_manager() as session:
                count = publication.publish(session, row["project_id"])
            if not count:
                break


async def prepare_dependencies(operations, database, account, value):
    while True:
        try:
            return await operations.prepare(account, value)
        except incoming_operations.MissingDependency as error:
            prepared = await prepare_dependencies(
                operations,
                database,
                account,
                {"type": "ensure_dependency", "dependency": error.spec},
            )
            async with database.transaction() as connection:
                await connection.execute(zulip_incoming.INCOMING_TRANSACTION_SQL)
                await operations.apply(connection, account, prepared)


def drain():
    with contexts.Context().session_manager() as session:
        v2_projection.drain_projection_queue(session, f"incoming-test:{uuid.uuid4()}")
        failures = session.execute(
            "SELECT task_kind,last_error FROM messenger_projection_tasks WHERE status IN ('failed','dead_letter')"
        ).fetchall()
        assert not failures, failures
    # Counter snapshots are committed by a separate worker process.
    for _ in range(1000):
        with contexts.Context().session_manager() as session:
            counted = counters.process_pending(session, limit=100)
        if not counted:
            break
    else:
        raise AssertionError("Counter worker did not converge")
    # The real worker publishes in a separate committed transaction.
    publish()


def test_message_create_edit_delete_produces_client_events(incoming):
    api, db, account, http, database_url = incoming
    apply(incoming, event())
    drain()
    response = api.get("/v1/messenger/messages/")
    assert response.status_code == 200, response.text
    message = response.json()[0]
    assert message["payload"]["content"] == "Hello"
    assert message["provider_identity"] == "101"
    http.request.return_value = {
        "message": {
            **event("Edited")["message"],
            "last_edit_timestamp": int(
                datetime.datetime.now(datetime.timezone.utc).timestamp()
            )
            + 1,
        }
    }
    apply(incoming, {"type": "update_message", "message_id": 101})
    drain()
    assert (
        api.get(f"/v1/messenger/messages/{message['uuid']}").json()["payload"][
            "content"
        ]
        == "Edited"
    )
    apply(incoming, {"type": "delete_message", "message_ids": [101]})
    drain()
    kinds = [
        row[0]
        for row in db.execute(
            "SELECT payload->>'kind' FROM m_workspace_visible_events WHERE project_id=%s AND user_uuid=%s ORDER BY epoch_version",
            (account["project_id"], account["owner_user_uuid"]),
        )
    ]
    assert "message.created" in kinds
    assert "message.updated" in kinds
    assert "message.deleted" in kinds
    assert (
        db.execute(
            "SELECT count(*) FROM zulip_outgoing_intents WHERE project_id=%s",
            (account["project_id"],),
        ).fetchone()[0]
        == 0
    )


@pytest.mark.parametrize("newer_snapshot", [False, True])
def test_edit_event_wins_over_stale_message_detail(incoming, newer_snapshot):
    api, _db, _account, http, _url = incoming
    original = event()
    apply(incoming, original)
    stamp = original["message"]["timestamp"]
    http.request.return_value = {
        "message": {
            **original["message"],
            "content": "Newer detail" if newer_snapshot else "Hello",
            "last_edit_timestamp": stamp + 20 if newer_snapshot else stamp,
        }
    }
    apply(
        incoming,
        {
            "type": "update_message",
            "message_id": 101,
            "content": "Edited event",
            "edit_timestamp": stamp + 10,
        },
    )
    drain()
    assert api.get("/v1/messenger/messages/").json()[0]["payload"]["content"] == (
        "Newer detail" if newer_snapshot else "Edited event"
    )


def client_events(incoming):
    _api, db, account, _http, _url = incoming
    return [
        row[0]
        for row in db.execute(
            "SELECT payload FROM m_workspace_visible_events WHERE project_id=%s AND user_uuid=%s ORDER BY epoch_version",
            (account["project_id"], account["owner_user_uuid"]),
        )
    ]


def test_repeated_events_are_silent_and_old_message_changes_are_published(incoming):
    old = event()
    old["message"]["timestamp"] = 1000000000
    apply(incoming, old)
    drain()
    before = len(client_events(incoming))
    apply(incoming, old)
    drain()
    assert len(client_events(incoming)) == before
    apply(
        incoming,
        {
            "type": "update_message_flags",
            "messages": [101],
            "flag": "read",
            "op": "add",
        },
    )
    drain()
    assert "message.read" in [row["kind"] for row in client_events(incoming)[before:]]


def test_reactions_read_and_starred_flags_update_domain_and_clients(incoming):
    api, db, account, http, _url = incoming
    apply(incoming, event())
    reaction = {
        "type": "reaction",
        "op": "add",
        "message_id": 101,
        "user_id": 7,
        "emoji_name": "+1",
        "emoji_code": "1f44d",
        "reaction_type": "unicode_emoji",
    }
    apply(
        incoming,
        reaction,
        {
            "type": "update_message_flags",
            "messages": [101],
            "flag": "starred",
            "op": "add",
        },
    )
    drain()
    message = api.get("/v1/messenger/messages/").json()[0]
    assert message["starred"] is True
    assert message["reactions"]
    assert (
        db.execute(
            "SELECT count(*) FROM messenger_message_reaction_facts WHERE project_id=%s",
            (account["project_id"],),
        ).fetchone()[0]
        == 1
    )
    apply(incoming, {**reaction, "op": "remove"})
    drain()
    kinds = [item["kind"] for item in client_events(incoming)]
    assert "message_reaction.created" in kinds
    assert "message_reaction.deleted" in kinds
    assert not api.get("/v1/messenger/messages/").json()[0]["reactions"]


def test_channel_avatar_stays_in_workspace_during_zulip_updates(incoming, tmp_path, monkeypatch):
    api, db, account, _http, _url = incoming
    monkeypatch.setenv(file_storage.ENV_STORAGE_PATH, str(tmp_path))
    apply(incoming, event())
    drain()
    stream = api.get("/v1/messenger/streams/").json()[0]
    assert stream["source_name"] == "zulip"
    db.execute(
        """
        UPDATE messenger_stream_bindings SET role = 'administrator'
        WHERE project_id = %s AND stream_uuid = %s AND user_uuid = %s
        """,
        (account["project_id"], stream["uuid"], api.user_uuid),
    )
    path = "/v1/messenger/streams/" + stream["uuid"]
    image = {"file": ("avatar.png", b"\x89PNG\r\n\x1a\ntest-avatar", "image/png")}
    uploaded = api.post(path + "/actions/avatar_upload/invoke", files=image)
    assert uploaded.status_code == 200, uploaded.text
    avatar = uploaded.json()["avatar"]
    file_uuid = avatar.removeprefix("urn:image:")
    assert db.execute(
        "SELECT source_name, provider_uuid FROM m_workspace_files WHERE uuid = %s",
        (file_uuid,),
    ).fetchone() == ("native", None)

    apply(incoming, {
        "type": "stream",
        "op": "update",
        "stream_id": 42,
        "property": "name",
        "value": "Renamed",
    })
    drain()
    renamed = api.get(path).json()
    assert renamed["name"] == "Renamed"
    assert renamed["avatar"] == avatar
    assert api.post(path + "/actions/avatar_reset/invoke", json={}).status_code == 200
    assert not db.execute(
        """
        SELECT 1 FROM zulip_outgoing_intents
        WHERE project_id = %s AND entity_uuid IN (%s, %s)
        """,
        (account["project_id"], stream["uuid"], file_uuid),
    ).fetchall()

    db.execute(
        "UPDATE messenger_streams SET provider_identity = %s WHERE uuid = %s",
        ("dm:" + str(uuid.uuid4()), stream["uuid"]),
    )
    assert api.post(path + "/actions/avatar_upload/invoke", files=image).status_code == 403
    drain()


def test_channel_and_topic_preferences_emit_client_events(incoming):
    api, db, account, _http, _url = incoming
    apply(incoming, event())
    apply(
        incoming,
        {
            "type": "stream",
            "op": "update",
            "stream_id": 42,
            "property": "name",
            "value": "Renamed",
        },
        {
            "type": "subscription",
            "op": "update",
            "stream_id": 42,
            "property": "is_muted",
            "value": True,
        },
        {
            "type": "user_topic",
            "stream_id": 42,
            "topic_name": "General",
            "visibility_policy": 3,
        },
    )
    drain()
    stream = api.get("/v1/messenger/streams/").json()[0]
    assert stream["name"] == "Renamed"
    assert (
        db.execute(
            "SELECT notification_mode FROM messenger_stream_bindings WHERE project_id=%s AND stream_uuid=%s",
            (account["project_id"], uuid.UUID(stream["uuid"])),
        ).fetchone()[0]
        == "mentions_only"
    )
    kinds = [item["kind"] for item in client_events(incoming)]
    assert "stream.updated" in kinds
    assert "stream_binding.updated" in kinds
    assert "topic.updated" in kinds
    apply(incoming, {"type": "subscription", "op": "remove", "stream_ids": [42]})
    drain()
    assert "stream.deleted" in [item["kind"] for item in client_events(incoming)]


@pytest.mark.parametrize("source", ["realtime", "subscription_snapshot"])
def test_zulip_channel_mute_preserves_workspace_muted_mode(incoming, source):
    api, *_ = incoming
    apply(incoming, event())
    stream = api.get("/v1/messenger/streams/").json()[0]
    stream_path = f"/v1/messenger/streams/{stream['uuid']}"

    response = api.post(
        f"{stream_path}/actions/notifications/invoke",
        json={"notification_mode": "muted"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["notification_mode"] == "muted"

    for is_muted, expected in (
        (True, "muted"),
        (False, "all_messages"),
        (True, "mentions_only"),
    ):
        if source == "realtime":
            update = {
                "type": "subscription",
                "op": "update",
                "stream_id": 42,
                "property": "is_muted",
                "value": is_muted,
            }
        else:
            update = {
                "type": "subscription",
                "op": "add",
                "subscriptions": [
                    {"stream_id": 42, "name": "Channel", "is_muted": is_muted}
                ],
            }
        apply(incoming, update)
        drain()

        assert api.get(stream_path).json()["notification_mode"] == expected


def test_downloaded_file_is_visible_and_announced(incoming, monkeypatch, tmp_path):
    api, db, account, http, _url = incoming
    monkeypatch.setenv("WORKSPACE_FILE_STORAGE_PATH", str(tmp_path))
    http.download = mock.AsyncMock(return_value=(b"example file", "text/plain"))
    apply(incoming, event("[file](/user_uploads/1/a/example.txt)"))
    drain()
    message = api.get("/v1/messenger/messages/").json()[0]
    assert "urn:file:" in message["payload"]["content"]
    file = db.execute(
        "SELECT uuid FROM m_workspace_files WHERE project_id=%s",
        (account["project_id"],),
    ).fetchone()[0]
    response = api.get(f"/v1/messenger/files/{file}/actions/download")
    assert response.status_code == 200, response.text
    assert response.content == b"example file"
    assert "file.created" in [item["kind"] for item in client_events(incoming)]


@pytest.mark.parametrize(
    ("content_type", "kind"),
    [("image/png", "image"), ("video/mp4", "video"), ("text/plain", "file")],
)
def test_imported_attachment_urn_uses_mime_for_new_and_existing_files(
    incoming, monkeypatch, tmp_path, content_type, kind
):
    api, db, account, http, _url = incoming
    monkeypatch.setenv("WORKSPACE_FILE_STORAGE_PATH", str(tmp_path))
    http.download = mock.AsyncMock(return_value=(b"attachment bytes", content_type))
    markdown = "![attachment](/user_uploads/1/a/attachment)"
    apply(incoming, event(markdown, 801))
    apply(incoming, event(markdown, 802))
    drain()
    file_uuid = db.execute(
        "SELECT uuid FROM m_workspace_files WHERE project_id=%s",
        (account["project_id"],),
    ).fetchone()[0]
    messages = api.get("/v1/messenger/messages/").json()
    assert len(messages) == 2
    assert all(
        message["payload"]["content"] == f"![attachment](urn:{kind}:{file_uuid})"
        for message in messages
    )
    assert http.download.await_count == 1
    assert db.execute(
        "SELECT count(DISTINCT content_uuid) FROM messenger_messages WHERE project_id=%s",
        (account["project_id"],),
    ).fetchone() == (1,)
    response = api.get(f"/v1/messenger/files/{file_uuid}/actions/download")
    assert response.status_code == 200, response.text
    assert response.content == b"attachment bytes"


def seed_global_sticker(db, content):
    identifier = uuid.uuid4()
    db.execute(
        """
        INSERT INTO m_workspace_stickers (
            uuid,title,alt_text,emoji,tags,search_text,format,size_bytes,sha256,media_object_id
        ) VALUES (%s,'Wave','A wave',ARRAY[]::text[],ARRAY[]::text[],'wave','png',%s,%s,%s)
        """,
        (
            identifier,
            len(content),
            hashlib.sha256(content).hexdigest(),
            str(identifier),
        ),
    )
    return identifier


def test_sticker_import_verifies_bytes_and_preserves_per_link_meaning(
    incoming, monkeypatch, tmp_path
):
    api, db, account, http, _url = incoming
    monkeypatch.setenv("WORKSPACE_FILE_STORAGE_PATH", str(tmp_path))
    sticker_bytes = b"catalog media"
    sticker = seed_global_sticker(db, sticker_bytes)
    forged = uuid.uuid4()
    real_path = "/user_uploads/1/a/sticker.png"
    other_path = "/user_uploads/1/b/image.png"
    unknown_path = "/user_uploads/1/c/image.png"

    async def download(request_account, path):
        assert request_account["uuid"] == account["uuid"]
        data = sticker_bytes if path == real_path else b"image content"
        return data, "image/png"

    http.download = mock.AsyncMock(side_effect=download)
    source = (
        f"First ![workspace-sticker:v1:{sticker}]({real_path}) "
        f"![ordinary]({real_path}) "
        f"![workspace-sticker:v1:{sticker}]({other_path}) "
        f"![workspace-sticker:v1:{forged}]({unknown_path})"
    )
    received = event(source, 804)
    received["message"]["_stickers"] = {other_path: {str(sticker): True}}
    apply(incoming, received)
    drain()
    files = {
        path: file_id
        for path, file_id in db.execute(
            "SELECT provider_identity, uuid FROM m_workspace_files WHERE project_id=%s",
            (account["project_id"],),
        ).fetchall()
    }
    content = api.get("/v1/messenger/messages/").json()[0]["payload"]["content"]
    assert content == (
        f"First ![sticker](urn:sticker:{sticker}) "
        f"![ordinary](urn:image:{files[real_path]}) "
        f"![workspace-sticker:v1:{sticker}](urn:image:{files[other_path]}) "
        f"![workspace-sticker:v1:{forged}](urn:image:{files[unknown_path]})"
    )
    assert [entry.args[1] for entry in http.download.await_args_list] == [
        real_path,
        other_path,
        unknown_path,
    ]

    original = api.get("/v1/messenger/messages/").json()[0]
    http.request.return_value = {
        "message": {
            **event(f"Edited ![workspace-sticker:v1:{sticker}]({real_path})", 804)[
                "message"
            ],
            "last_edit_timestamp": int(
                datetime.datetime.now(datetime.timezone.utc).timestamp()
            )
            + 1,
        }
    }
    apply(incoming, {"type": "update_message", "message_id": 804})
    drain()
    edited = api.get("/v1/messenger/messages/").json()
    assert len(edited) == 1
    assert edited[0]["uuid"] == original["uuid"]
    assert (
        edited[0]["payload"]["content"] == f"Edited ![sticker](urn:sticker:{sticker})"
    )


def test_deleted_sticker_reference_keeps_surrounding_text(
    incoming, tmp_path, monkeypatch
):
    api, db, account, http, _url = incoming
    monkeypatch.setenv("WORKSPACE_FILE_STORAGE_PATH", str(tmp_path))
    original = b"deleted catalog media"
    sticker = seed_global_sticker(db, original)
    deleted = api.delete(
        f"/v1/messenger/stickers/{sticker}",
        permissions=("workspace.sticker_catalog.manage",),
    )
    assert deleted.status_code == 204, deleted.text
    marked = "/user_uploads/1/a/sticker.png"
    spoof = "/user_uploads/1/b/ordinary.png"
    http.download = mock.AsyncMock(
        side_effect=[(original, "image/png"), (b"unrelated image", "image/png")]
    )
    source = (
        f"Before ![workspace-sticker:v1:{sticker}]({marked}) after. "
        f"![workspace-sticker:v1:{sticker}]({spoof})"
    )
    apply(incoming, event(source, 805))
    drain()
    files = db.execute(
        "SELECT provider_identity, uuid FROM m_workspace_files WHERE project_id=%s",
        (account["project_id"],),
    ).fetchall()
    assert len(files) == 1 and files[0][0] == spoof
    content = api.get("/v1/messenger/messages/").json()[0]["payload"]["content"]
    assert content == (
        f"Before ![sticker](urn:sticker:{sticker}) after. "
        f"![workspace-sticker:v1:{sticker}](urn:image:{files[0][1]})"
    )


def test_media_reference_migration_preserves_pages_versions_and_replay(
    incoming, monkeypatch, tmp_path
):
    api, db, account, http, _url = incoming
    monkeypatch.setenv("WORKSPACE_FILE_STORAGE_PATH", str(tmp_path))
    http.download = mock.AsyncMock(return_value=(b"image bytes", "image/png"))
    markdown = "![image](/user_uploads/1/a/image.png)"
    imported = (event(markdown, 811), event(markdown, 812))
    with mock.patch.object(
        message_conversion,
        "file_urn",
        side_effect=lambda identifier, _mime: f"urn:file:{identifier}",
    ):
        apply(incoming, *imported)
    drain()
    file_uuid = db.execute(
        "SELECT uuid FROM m_workspace_files WHERE project_id=%s",
        (account["project_id"],),
    ).fetchone()[0]
    before = db.execute(
        "SELECT uuid,content_uuid,content_revision,content_updated_at "
        "FROM messenger_messages WHERE project_id=%s ORDER BY uuid",
        (account["project_id"],),
    ).fetchall()
    original = db.execute(
        "SELECT workspace_content,provider_content FROM messenger_message_contents WHERE uuid=%s",
        (before[0][1],),
    ).fetchone()
    assert original[0]["content"] == f"![image](urn:file:{file_uuid})"
    outgoing_before = db.execute(
        "SELECT count(*) FROM zulip_outgoing_intents"
    ).fetchone()
    events_before = len(client_events(incoming))
    filename = next(conftest.MIGRATIONS_DIR.glob("0277-*media-reference-types*.py"))
    spec = importlib.util.spec_from_file_location("tested_media_migration", filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with contexts.Context().session_manager() as session:
        module.migration_step.upgrade(session)
    after = db.execute(
        "SELECT uuid,content_uuid,content_revision,content_updated_at "
        "FROM messenger_messages WHERE project_id=%s ORDER BY uuid",
        (account["project_id"],),
    ).fetchall()
    expected = f"![image](urn:image:{file_uuid})"
    assert all(
        message["payload"]["content"] == expected
        for message in api.get("/v1/messenger/messages/").json()
    )
    assert len({row[1] for row in after}) == 1
    for old, new in zip(before, after, strict=True):
        assert new[0] == old[0]
        assert new[1] != old[1]
        assert new[2:] == (old[2] + 1, old[3])
        assert db.execute(
            "SELECT previous_content_uuid FROM messenger_message_content_versions "
            "WHERE project_id=%s AND message_uuid=%s AND revision=%s",
            (account["project_id"], new[0], new[2]),
        ).fetchone() == (old[1],)
    assert (
        db.execute(
            "SELECT workspace_content,provider_content FROM messenger_message_contents WHERE uuid=%s",
            (before[0][1],),
        ).fetchone()
        == original
    )
    assert db.execute(
        "SELECT provider_content FROM messenger_message_contents WHERE uuid=%s",
        (after[0][1],),
    ).fetchone() == (original[1],)
    with contexts.Context().session_manager() as session:
        module.migration_step.upgrade(session)
    apply(incoming, *imported)
    assert (
        db.execute(
            "SELECT uuid,content_uuid,content_revision,content_updated_at "
            "FROM messenger_messages WHERE project_id=%s ORDER BY uuid",
            (account["project_id"],),
        ).fetchall()
        == after
    )
    assert (
        db.execute("SELECT count(*) FROM zulip_outgoing_intents").fetchone()
        == outgoing_before
    )
    assert len(client_events(incoming)) == events_before


def test_receive_cursor_and_inbox_are_atomic_and_deduplicated(incoming):
    _api, db, account, _http, url = incoming

    async def run():
        service = zulip_incoming.ZulipIncomingService(url)
        await service.db.open()
        subscription = {
            "queue_id": "atomic-test",
            "last_event_id": -1,
            "longpoll_timeout": 90,
        }
        try:
            async with service.db.transaction() as connection:
                await connection.execute(
                    zulip_incoming.SAVE_SUBSCRIPTION_SQL,
                    (
                        account["uuid"],
                        account["project_id"],
                        account["provider_uuid"],
                        account["owner_user_uuid"],
                        "7",
                        account["settings"]["server_url"],
                        "atomic-test",
                        -1,
                        90,
                    ),
                )
            with pytest.raises(RuntimeError):
                async with service.db.transaction() as connection:
                    await service.append(
                        connection, account, subscription, [{"id": 2, **event()}]
                    )
                    raise RuntimeError("rollback")
            assert not await service.db.sql(
                "SELECT id FROM zulip_incoming_events WHERE external_account_uuid=%s",
                (account["uuid"],),
            )
            assert (
                await service.db.sql(
                    "SELECT last_event_id FROM zulip_incoming_subscriptions WHERE external_account_uuid=%s",
                    (account["uuid"],),
                )
            )[0]["last_event_id"] == -1
            async with service.db.transaction() as connection:
                await service.append(
                    connection,
                    account,
                    subscription,
                    [{"id": 2, **event()}, {"id": 2, **event()}],
                )
            assert (
                len(
                    await service.db.sql(
                        "SELECT id FROM zulip_incoming_events WHERE external_account_uuid=%s",
                        (account["uuid"],),
                    )
                )
                == 1
            )
            assert (
                await service.db.sql(
                    "SELECT last_event_id FROM zulip_incoming_subscriptions WHERE external_account_uuid=%s",
                    (account["uuid"],),
                )
            )[0]["last_event_id"] == 2
        finally:
            await service.db.close()

    asyncio.run(run())


def test_failed_application_keeps_domain_and_client_events_unchanged(incoming):
    _api, db, account, http, url = incoming

    async def run():
        database = zulip_outgoing.Database(url)
        await database.open()
        operations = incoming_operations.Operations(database, http)
        prepared = await prepare_dependencies(operations, database, account, event())
        try:
            with pytest.raises(RuntimeError):
                async with database.transaction() as connection:
                    await connection.execute(zulip_incoming.INCOMING_TRANSACTION_SQL)
                    await operations.apply(connection, account, prepared)
                    raise RuntimeError("rollback")
        finally:
            await database.close()

    asyncio.run(run())
    assert (
        db.execute(
            "SELECT count(*) FROM messenger_messages WHERE project_id=%s",
            (account["project_id"],),
        ).fetchone()[0]
        == 0
    )
    assert (
        db.execute(
            "SELECT count(*) FROM messenger_domain_outbox_events WHERE project_id=%s",
            (account["project_id"],),
        ).fetchone()[0]
        == 0
    )


def test_pending_zulip_echo_reuses_root_and_fills_canonical_identity(incoming):
    api, db, account, _http, _url = incoming
    apply(incoming, event())
    drain()
    stream = api.get("/v1/messenger/streams/").json()[0]
    response = api.post(
        "/v1/messenger/messages/",
        json={
            "stream_uuid": stream["uuid"],
            "payload": {"kind": "markdown", "content": "**Original**"},
        },
    )
    assert response.status_code == 201, response.text
    placement = response.json()
    canonical = db.execute(
        "SELECT message_uuid FROM messenger_message_placements WHERE uuid=%s",
        (uuid.UUID(placement["uuid"]),),
    ).fetchone()[0]
    delivery = uuid.uuid4()
    db.execute(zulip_incoming.INCOMING_TRANSACTION_SQL)
    db.execute(
        """INSERT INTO bridge_zulip_v5_deliveries
        (uuid,project_id,message_uuid,stream_uuid,external_account_uuid,hostname,external_account_id,recipient,topic_name,sending)
        VALUES (%s,%s,%s,%s,%s,%s,'7','{}','General',true)""",
        (
            delivery,
            account["project_id"],
            canonical,
            uuid.UUID(stream["uuid"]),
            account["uuid"],
            account["hostname"],
        ),
    )
    db.execute(
        incoming_operations.outgoing_operations.INSERT_CONTENT_SNAPSHOT_SQL,
        (
            uuid.uuid4(),
            delivery,
            db.execute(
                "SELECT messenger_resolve_message_content(%s::jsonb,%s)",
                (
                    json.dumps({"kind": "markdown", "content": "**Original**"}),
                    "*Original*",
                ),
            ).fetchone()[0],
            1,
        ),
    )
    db.execute(
        "UPDATE zulip_outgoing_intents SET status='done' WHERE project_id=%s",
        (account["project_id"],),
    )
    echo = event("*Original*", 202)
    echo["local_message_id"] = str(canonical)
    echo["message"]["timestamp"] += 5
    with mock.patch.object(
        message_conversion,
        "zulip_to_workspace_cached",
        side_effect=AssertionError("An exact outgoing snapshot needs no reconversion"),
    ):
        apply(incoming, echo)
    drain()
    root = db.execute(
        "SELECT source_name,provider_uuid,provider_identity,payload FROM messenger_messages_with_content_v1 WHERE project_id=%s AND uuid=%s",
        (account["project_id"], canonical),
    ).fetchone()
    assert root == (
        "zulip",
        account["provider_uuid"],
        "202",
        {"kind": "markdown", "content": "**Original**"},
    )
    assert (
        db.execute(
            "SELECT count(*) FROM messenger_messages WHERE project_id=%s",
            (account["project_id"],),
        ).fetchone()[0]
        == 2
    )
    assert not db.execute(
        "SELECT 1 FROM zulip_entity_links WHERE project_id=%s AND entity_uuid=%s",
        (account["project_id"], canonical),
    ).fetchone()


@pytest.mark.parametrize("missing_binding", [False, True])
@pytest.mark.parametrize("catalog_event", [False, True])
def test_user_topic_and_message_echo_complete_pending_topic_identity(
    incoming, missing_binding, catalog_event
):
    api, db, account, _http, _url = incoming
    apply(incoming, event())
    drain()
    stream = api.get("/v1/messenger/streams/").json()[0]
    response = api.post(
        "/v1/messenger/stream_topics/",
        json={"stream_uuid": stream["uuid"], "name": "Native topic"},
    )
    assert response.status_code == 201, response.text
    topic = response.json()
    if missing_binding:
        db.execute(
            "DELETE FROM messenger_user_topic_bindings "
            "WHERE project_id=%s AND topic_uuid=%s",
            (account["project_id"], uuid.UUID(topic["uuid"])),
        )
    if catalog_event:
        apply(
            incoming,
            {
                "type": "user_topic",
                "stream_id": 42,
                "topic_name": "Native topic",
                "visibility_policy": 0,
            },
        )
    following = event("Following native-topic message", 202)
    following["message"]["subject"] = "Native topic"
    apply(incoming, following)
    drain()
    assert db.execute(
        "SELECT source_name,provider_uuid,provider_identity FROM messenger_topics "
        "WHERE project_id=%s AND uuid=%s",
        (account["project_id"], uuid.UUID(topic["uuid"])),
    ).fetchone() == ("zulip", account["provider_uuid"], "42:Native topic")
    binding = db.execute(
        "SELECT source_name,provider_uuid,provider_identity "
        "FROM messenger_user_topic_bindings WHERE project_id=%s AND topic_uuid=%s",
        (account["project_id"], uuid.UUID(topic["uuid"])),
    ).fetchone()
    assert binding == ("zulip", account["provider_uuid"], "42:Native topic:7")
    received = api.get(
        "/v1/messenger/messages/", params={"topic_uuid": topic["uuid"]}
    ).json()
    assert [item["payload"]["content"] for item in received] == [
        "Following native-topic message"
    ]


def test_default_topic_binding_uses_empty_remote_subject(incoming):
    api, db, account, _http, _url = incoming
    apply(incoming, event())
    topic_uuid = db.execute(
        "SELECT default_topic_uuid FROM messenger_streams WHERE project_id=%s",
        (account["project_id"],),
    ).fetchone()[0]
    db.execute(
        "DELETE FROM messenger_user_topic_bindings WHERE project_id=%s AND topic_uuid=%s",
        (account["project_id"], topic_uuid),
    )
    apply(
        incoming,
        {
            "type": "subscription",
            "op": "update",
            "stream_id": 42,
            "property": "is_muted",
            "value": True,
        },
    )
    assert db.execute(
        "SELECT provider_identity FROM messenger_user_topic_bindings "
        "WHERE project_id=%s AND topic_uuid=%s",
        (account["project_id"], topic_uuid),
    ).fetchone() == ("42::7",)


@pytest.mark.isolated_schema
def test_long_polling_reaches_an_actual_websocket_client(incoming, monkeypatch):
    import contextlib
    import contextvars
    import json
    import socket

    import websockets
    from aiohttp import web

    from workspace.messenger_api import websocket_service

    _api, db, account, _http, url = incoming

    async def run():
        inbox = []
        registrations = []
        acknowledgements = []
        identities = []
        expired = []
        in_transaction = contextvars.ContextVar(
            "incoming-test-transaction", default=False
        )

        async def own_user(request):
            identities.append(request.transport)
            return web.json_response(
                {"user_id": 7, "full_name": "Sender", "email": "user@example.com"}
            )

        async def register(request):
            registrations.append(dict(await request.post()))
            return web.json_response(
                {
                    "queue_id": f"live-queue-{len(registrations)}",
                    "max_message_id": 100,
                    "last_event_id": -1,
                    "event_queue_longpoll_timeout_seconds": 1,
                    "realm_users": [],
                    "subscriptions": [
                        {"stream_id": 42, "name": "Channel", "description": ""}
                    ],
                }
            )

        async def events(request):
            if expired and request.query["queue_id"] == "live-queue-1":
                return web.json_response(
                    {"result": "error", "code": "BAD_EVENT_QUEUE_ID", "msg": "Expired"},
                    status=400,
                )
            cursor = int(request.query["last_event_id"])
            acknowledgements.append(cursor)
            await asyncio.sleep(0.02)
            return web.json_response(
                {"events": [item for item in inbox if item["id"] > cursor]}
            )

        async def channel(request):
            return web.json_response(
                {"stream": {"stream_id": 42, "name": "Channel", "description": ""}}
            )

        app = web.Application()
        app.router.add_get("/api/v1/streams/42", channel)
        app.router.add_get("/api/v1/users/me", own_user)
        app.router.add_post("/api/v1/register", register)
        app.router.add_get("/api/v1/events", events)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        provider = external_models.Provider.register("127.0.0.1")
        settings = {**account["settings"], "server_url": f"http://127.0.0.1:{port}"}
        db.execute(
            "UPDATE m_external_accounts_v2 SET provider_uuid=%s,settings=%s WHERE uuid=%s",
            (provider.uuid, incoming_operations.json_value(settings), account["uuid"]),
        )
        service = zulip_incoming.ZulipIncomingService(url, poll_interval=0.02)
        transaction = service.db.transaction

        @contextlib.asynccontextmanager
        async def checked_transaction():
            async with transaction() as connection:
                token = in_transaction.set(True)
                try:
                    yield connection
                finally:
                    in_transaction.reset(token)

        monkeypatch.setattr(service.db, "transaction", checked_transaction)
        original_request = zulip_outgoing.Http.request

        async def checked_request(self, *args, **kwargs):
            assert not in_transaction.get(), "HTTP request inside a SQL transaction"
            return await original_request(self, *args, **kwargs)

        monkeypatch.setattr(zulip_outgoing.Http, "request", checked_request)
        receiver = asyncio.create_task(service.run())
        socket_probe = socket.socket()
        socket_probe.bind(("127.0.0.1", 0))
        websocket_port = socket_probe.getsockname()[1]
        socket_probe.close()
        server = websocket_service.MessengerEventsWebsocketServer(
            db_url=url,
            iam_engine_driver=mock.Mock(),
            heartbeat_interval=25,
            client_timeout=5,
            catchup_limit=500,
            send_queue_limit=32,
            poll_interval=0.02,
        )
        server._authenticator.authenticate = lambda token: (
            account["owner_user_uuid"],
            account["project_id"],
        )
        websocket_task = asyncio.create_task(server.serve("127.0.0.1", websocket_port))
        try:
            async with asyncio.timeout(10):
                while not registrations:
                    await asyncio.sleep(0.01)
                while (
                    db.execute(
                        "SELECT status FROM m_external_accounts_v2 WHERE uuid=%s",
                        (account["uuid"],),
                    ).fetchone()[0]
                    != "active"
                ):
                    await asyncio.sleep(0.01)
                await asyncio.to_thread(drain)
                async with websockets.connect(
                    f"ws://127.0.0.1:{websocket_port}/v1/events/ws",
                    subprotocols=["workspace.events.v1", "bearer.test"],
                ) as websocket:
                    while json.loads(await websocket.recv()).get("type") != "ready":
                        pass
                    inbox.append({"id": 3, **event("Delivered through long polling")})
                    while not db.execute(
                        "SELECT 1 FROM messenger_messages WHERE project_id=%s AND provider_identity=%s",
                        (account["project_id"], "101"),
                    ).fetchone():
                        await asyncio.sleep(0.01)
                    await asyncio.to_thread(drain)
                    while True:
                        frame = json.loads(await websocket.recv())
                        if (
                            frame.get("object_type") == "message"
                            and frame.get("action") == "created"
                        ):
                            assert (
                                frame["payload"]["payload"]["content"]
                                == "Delivered through long polling"
                            )
                            break
                    while 3 not in acknowledgements:
                        await asyncio.sleep(0.01)
                    assert len(registrations) == 1
                    assert (
                        db.execute(
                            "SELECT count(*) FROM zulip_incoming_events WHERE external_account_uuid=%s AND event_id=3",
                            (account["uuid"],),
                        ).fetchone()[0]
                        == 1
                    )
                    expired.append(True)
                    inbox.append({"id": 4, **event("After queue renewal", 102)})
                    while len(registrations) < 2:
                        await asyncio.sleep(0.01)
                    while not db.execute(
                        "SELECT 1 FROM messenger_messages WHERE project_id=%s AND provider_identity='102'",
                        (account["project_id"],),
                    ).fetchone():
                        await asyncio.sleep(0.01)
                    await asyncio.to_thread(drain)
                    while True:
                        frame = json.loads(await websocket.recv())
                        if (
                            frame.get("object_type") == "message"
                            and frame.get("action") == "created"
                        ):
                            assert (
                                frame["payload"]["payload"]["content"]
                                == "After queue renewal"
                            )
                            break
        finally:
            service.stopping.set()
            service.ready.set()
            server.stop()
            await asyncio.gather(receiver, websocket_task)
            await runner.cleanup()

    asyncio.run(run())


def peer_account(incoming, identifier=8):
    api, db, account, http, url = incoming
    peer = uuid.uuid4()
    conftest.seed_workspace_user(db, peer, f"peer-{peer}")
    db.execute(incoming_operations.REGISTER_USER_SQL, (account["project_id"], peer))
    linked = external_models.ExternalAccount(
        project_id=account["project_id"],
        owner_user_uuid=peer,
        provider="zulip",
        external_account_id=str(identifier),
        status="active",
        settings={**account["settings"], "email": "peer@example.com"},
    )
    linked.insert()
    with db.cursor(row_factory=rows.dict_row) as cursor:
        cursor.execute(zulip_incoming.SELECT_ACCOUNT_SQL, (linked.uuid,))
        data = cursor.fetchone()
    return linked, (api, db, data, http, url)


def test_channel_visibility_loss_preserves_other_members_history_and_delivery(incoming):
    api, _db, _account, http, _url = incoming
    linked, peer = peer_account(incoming)
    subscription = {
        "type": "subscription",
        "op": "add",
        "subscriptions": [{"stream_id": 42, "name": "Channel"}],
    }
    lost_visibility = {
        "type": "stream",
        "op": "delete",
        "streams": [{"stream_id": 42}],
        "stream_ids": [42],
    }
    try:
        apply(incoming, subscription)
        apply(peer, subscription)
        apply(incoming, event("Before access changed"))
        drain()
        original = api.get(
            "/v1/messenger/messages/", user=linked.owner_user_uuid
        ).json()
        assert len(original) == 1
        stream = "/v1/messenger/streams/" + original[0]["stream_uuid"]

        channel = http.request.return_value["stream"]
        http.request.return_value = {"streams": []}
        apply(incoming, lost_visibility, lost_visibility)
        drain()

        assert api.get(stream, user=linked.owner_user_uuid).status_code == 200
        assert api.get(stream).status_code == 404
        assert api.get("/v1/messenger/messages/").json() == []
        retained = api.get(
            "/v1/messenger/messages/", user=linked.owner_user_uuid
        ).json()
        assert [item["uuid"] for item in retained] == [original[0]["uuid"]]

        http.request.return_value = {"stream": channel}
        apply(peer, event("After access changed", identifier=102))
        drain()
        received = api.get(
            "/v1/messenger/messages/", user=linked.owner_user_uuid
        ).json()
        assert {item["payload"]["content"] for item in received} == {
            "Before access changed",
            "After access changed",
        }
        assert api.get("/v1/messenger/messages/").json() == []
    finally:
        linked.delete()


@pytest.mark.parametrize("archived", [False, True])
def test_channel_delete_event_preserves_membership_if_still_visible(incoming, archived):
    api, _db, _account, http, _url = incoming
    apply(incoming, event())
    original = api.get("/v1/messenger/messages/").json()[0]
    channel = http.request.return_value["stream"]
    http.request.return_value = {"streams": [{**channel, "is_archived": archived}]}

    apply(incoming, {"type": "stream", "op": "delete", "stream_ids": [42]})

    stream = api.get("/v1/messenger/streams/" + original["stream_uuid"])
    assert stream.status_code == 200
    assert stream.json()["is_archived"] is archived
    assert [item["uuid"] for item in api.get("/v1/messenger/messages/").json()] == [
        original["uuid"],
    ]


@pytest.mark.parametrize("attachment", [False, True])
def test_first_message_initializes_current_members_and_keeps_personal_flags(
    incoming, attachment, monkeypatch, tmp_path
):
    api, db, account, _http, _url = incoming
    linked, peer = peer_account(incoming)
    if attachment:
        monkeypatch.setenv("WORKSPACE_FILE_STORAGE_PATH", str(tmp_path))
        _http.download = mock.AsyncMock(
            return_value=(b"shared attachment", "text/plain")
        )
    subscription = {
        "type": "subscription",
        "op": "add",
        "subscriptions": [{"stream_id": 42, "name": "Channel"}],
    }
    try:
        apply(incoming, subscription)
        apply(peer, subscription)
        value = {
            **event(
                "[shared](/user_uploads/1/a/shared.txt)" if attachment else "Hello", 201
            ),
            "flags": ["read", "starred"],
        }
        apply(incoming, value)
        own = api.get("/v1/messenger/messages/").json()[0]
        others = api.get("/v1/messenger/messages/", user=linked.owner_user_uuid).json()
        assert len(others) == 1
        assert others[0]["uuid"] == own["uuid"]
        assert own["read"] and own["starred"]
        assert not others[0]["read"] and not others[0]["starred"]
        if attachment:
            file_uuid = db.execute(
                "SELECT uuid FROM m_workspace_files WHERE project_id=%s",
                (account["project_id"],),
            ).fetchone()[0]
            assert (
                api.get(
                    f"/v1/messenger/files/{file_uuid}", user=linked.owner_user_uuid
                ).status_code
                == 200
            )
        assert (
            api.get(
                "/v1/messenger/stream_topics/" + own["topic_uuid"],
                user=linked.owner_user_uuid,
            ).status_code
            == 200
        )
        apply(
            peer,
            {
                "type": "update_message_flags",
                "messages": [201],
                "flag": "starred",
                "op": "add",
            },
        )
        apply(incoming, value)
        other = api.get(
            "/v1/messenger/messages/" + own["uuid"], user=linked.owner_user_uuid
        ).json()
        assert other["starred"] and not other["read"]
        assert (
            db.execute(
                "SELECT count(*) FROM messenger_messages WHERE project_id=%s",
                (account["project_id"],),
            ).fetchone()[0]
            == 1
        )
    finally:
        linked.delete()


def test_incoming_counter_invalidations_are_partitioned_by_recipient(incoming):
    _api, db, account, _http, _url = incoming
    linked, peer = peer_account(incoming)
    subscription = {
        "type": "subscription",
        "op": "add",
        "subscriptions": [{"stream_id": 42, "name": "Channel"}],
    }
    try:
        apply(incoming, subscription)
        apply(peer, subscription)
        drain()
        apply(incoming, *(event(identifier=value) for value in range(201, 205)))
        invalidations = db.execute(
            "SELECT user_uuid,topic_uuid FROM messenger_counter_updates WHERE project_id=%s",
            (account["project_id"],),
        ).fetchall()
        assert len(invalidations) == 2
        assert {row[0] for row in invalidations} == {
            account["owner_user_uuid"],
            linked.owner_user_uuid,
        }
        assert len({row[1] for row in invalidations}) == 1
    finally:
        linked.delete()


@pytest.mark.parametrize("journal", [False, True])
def test_counter_consumers_coalesce_each_recipient_without_losing_updates(
    incoming, journal
):
    api, db, account, _http, _url = incoming
    linked, peer = peer_account(incoming)
    subscription = {
        "type": "subscription",
        "op": "add",
        "subscriptions": [{"stream_id": 42, "name": "Channel"}],
    }
    runtime = mutation_runtime.MutationRuntime() if journal else None
    try:
        apply(incoming, subscription)
        apply(peer, subscription)
        cfg.CONF.set_override("enabled", journal, group=mutation_journal_opts.DOMAIN)
        if runtime is not None:
            journal_tests.drain(runtime, db)
        else:
            drain()
        packets = [event(identifier=value) for value in range(201, 205)]
        for packet in packets:
            packet["message"]["timestamp"] += 2
        apply(incoming, *packets)
        topic_uuid = api.get("/v1/messenger/messages/").json()[0]["topic_uuid"]
        counted = []
        execute = sessions.PgSQLSession.execute

        def record_counts(session, statement, values=()):
            if statement == counters.COUNT_TOPIC_SQL:
                counted.append(values)
            return execute(session, statement, values)

        with mock.patch.object(sessions.PgSQLSession, "execute", record_counts):
            if runtime is not None:
                journal_tests.drain(runtime, db)
            else:
                drain()
        topic_counts = [values for values in counted if str(values[2]) == topic_uuid]
        assert len(topic_counts) == 2
        assert {values[1] for values in topic_counts} == {
            account["owner_user_uuid"],
            linked.owner_user_uuid,
        }
        for user in (account["owner_user_uuid"], linked.owner_user_uuid):
            assert (
                api.get("/v1/messenger/stream_topics/" + topic_uuid, user=user).json()[
                    "unread_count"
                ]
                == 4
            )
        apply(
            incoming,
            {
                "type": "update_message_flags",
                "flag": "read",
                "op": "add",
                "messages": [201],
            },
        )
        if runtime is not None:
            journal_tests.drain(runtime, db)
        else:
            drain()
        assert (
            api.get("/v1/messenger/stream_topics/" + topic_uuid).json()["unread_count"]
            == 3
        )
        assert (
            api.get(
                "/v1/messenger/stream_topics/" + topic_uuid, user=linked.owner_user_uuid
            ).json()["unread_count"]
            == 4
        )
    finally:
        if runtime is not None:
            runtime.close()
        cfg.CONF.clear_override("enabled", group=mutation_journal_opts.DOMAIN)
        linked.delete()


def test_failed_recipient_does_not_block_other_recipient_counters(
    incoming, monkeypatch
):
    api, db, account, _http, _url = incoming
    linked, peer = peer_account(incoming)
    subscription = {
        "type": "subscription",
        "op": "add",
        "subscriptions": [{"stream_id": 42, "name": "Channel"}],
    }
    execute = sessions.PgSQLSession.execute

    def fail_peer(session, statement, values=()):
        if (
            statement == counters.COUNT_TOPIC_SQL
            and values[1] == linked.owner_user_uuid
        ):
            raise RuntimeError("cassi regression: recipient counter failed")
        return execute(session, statement, values)

    try:
        apply(incoming, subscription)
        apply(peer, subscription)
        drain()
        before = len(client_events(incoming))
        apply(incoming, event(identifier=211))
        message = api.get("/v1/messenger/messages/").json()[0]
        # The failing recipient is oldest, so it must not starve a later scope.
        db.execute(
            "UPDATE messenger_counter_updates SET revision=nextval('messenger_counter_update_revision') "
            "WHERE project_id=%s AND user_uuid=%s",
            (api.project_id, account["owner_user_uuid"]),
        )
        monkeypatch.setattr(sessions.PgSQLSession, "execute", fail_peer)
        with contexts.Context().session_manager() as session:
            assert counters.process_pending(session, limit=100) == 2
        failed = db.execute(
            "SELECT user_uuid,next_retry_at>NOW() FROM messenger_counter_updates WHERE project_id=%s",
            (api.project_id,),
        ).fetchall()
        assert failed == [(linked.owner_user_uuid, True)]
        assert db.execute(
            "SELECT unread_count FROM messenger_stream_bindings WHERE project_id=%s AND stream_uuid=%s AND user_uuid=%s",
            (api.project_id, message["stream_uuid"], account["owner_user_uuid"]),
        ).fetchone() == (1,)
        assert db.execute(
            "SELECT unread_count FROM messenger_user_folder_bindings WHERE project_id=%s AND user_uuid=%s "
            "AND folder_uuid='00000000-0000-0000-0000-000000000000'",
            (api.project_id, account["owner_user_uuid"]),
        ).fetchone() == (1,)
        assert (
            api.get("/v1/messenger/stream_topics/" + message["topic_uuid"]).json()[
                "unread_count"
            ]
            == 1
        )
        publish()
        for event_type in ("topic.updated", "stream.updated", "folder.updated"):
            assert any(
                value["kind"] == event_type
                for value in client_events(incoming)[before:]
            )
        # Retry is durable, and no artificial sleep is needed to exercise it.
        monkeypatch.setattr(sessions.PgSQLSession, "execute", execute)
        db.execute(
            "UPDATE messenger_counter_updates SET next_retry_at=NOW() WHERE project_id=%s",
            (api.project_id,),
        )
        drain()
        for user in (account["owner_user_uuid"], linked.owner_user_uuid):
            assert (
                api.get(
                    "/v1/messenger/stream_topics/" + message["topic_uuid"], user=user
                ).json()["unread_count"]
                == 1
            )
            assert (
                api.get(
                    "/v1/messenger/streams/" + message["stream_uuid"], user=user
                ).json()["unread_count"]
                == 1
            )
    finally:
        linked.delete()


def test_first_message_uses_membership_at_observation_not_after_rejoin(incoming):
    api, db, account, http, url = incoming
    linked, peer = peer_account(incoming)
    subscription = {
        "type": "subscription",
        "op": "add",
        "subscriptions": [{"stream_id": 42, "name": "Channel"}],
    }
    try:
        apply(incoming, subscription)
        apply(peer, subscription)

        async def run():
            service = zulip_incoming.ZulipIncomingService(url)
            await service.db.open()
            service.operations = incoming_operations.Operations(service.db, http)
            try:
                async with service.db.transaction() as connection:
                    await service.append(
                        connection,
                        account,
                        {"queue_id": "before-rejoin"},
                        [{"id": 1, **event(identifier=201)}],
                    )
                db.execute(
                    """UPDATE messenger_stream_bindings SET membership_generation=2,
                    membership_started_at=now()+interval '1 hour'
                    WHERE project_id=%s AND user_uuid=%s""",
                    (account["project_id"], linked.owner_user_uuid),
                )
                await drain_incoming(service)
            finally:
                await service.db.close()

        asyncio.run(run())
        assert len(api.get("/v1/messenger/messages/").json()) == 1
        assert (
            api.get("/v1/messenger/messages/", user=linked.owner_user_uuid).json() == []
        )
    finally:
        linked.delete()


def test_workspace_membership_grants_stored_files_before_personal_message_observation(
    incoming, monkeypatch, tmp_path
):
    api, db, account, http, _url = incoming
    monkeypatch.setenv("WORKSPACE_FILE_STORAGE_PATH", str(tmp_path))
    http.download = mock.AsyncMock(return_value=(b"private file", "text/plain"))
    value = event("[private](/user_uploads/1/a/private.txt)")
    apply(incoming, value)
    drain()
    linked, peer = peer_account(incoming)
    try:
        apply(
            peer,
            {
                "type": "subscription",
                "op": "add",
                "subscriptions": [{"stream_id": 42, "name": "Channel"}],
            },
        )
        drain()
        file = db.execute(
            "SELECT uuid FROM m_workspace_files WHERE project_id=%s",
            (account["project_id"],),
        ).fetchone()[0]
        assert (
            api.get("/v1/messenger/messages/", user=linked.owner_user_uuid).json() == []
        )
        response = api.get(
            f"/v1/messenger/files/{file}/actions/download", user=linked.owner_user_uuid
        )
        assert response.status_code == 200, response.text
        assert response.content == b"private file"
        before = sum(
            item["kind"] == "message.created" for item in client_events(incoming)
        )
        apply(peer, value)
        drain()
        assert (
            len(api.get("/v1/messenger/messages/", user=linked.owner_user_uuid).json())
            == 1
        )
        assert (
            api.get(
                f"/v1/messenger/files/{file}", user=linked.owner_user_uuid
            ).status_code
            == 200
        )
        assert (
            db.execute(
                "SELECT count(*) FROM messenger_messages WHERE project_id=%s",
                (account["project_id"],),
            ).fetchone()[0]
            == 1
        )
        assert (
            sum(item["kind"] == "message.created" for item in client_events(incoming))
            == before
        )
    finally:
        linked.delete()


def test_reaction_payload_preserves_its_actor_for_other_recipients(incoming):
    apply(incoming, event())
    linked, _peer = peer_account(incoming)
    try:
        apply(
            incoming,
            {
                "type": "reaction",
                "op": "add",
                "message_id": 101,
                "user_id": 8,
                "emoji_name": "+1",
                "emoji_code": "1f44d",
                "reaction_type": "unicode_emoji",
            },
        )
        drain()
        reaction = next(
            item
            for item in client_events(incoming)
            if item["kind"] == "message_reaction.created"
        )
        assert reaction["user_uuid"] == str(linked.owner_user_uuid)
    finally:
        linked.delete()


def test_topic_rename_preserves_identity_and_last_delete_removes_topic(incoming):
    api, db, account, http, _url = incoming
    apply(incoming, event())
    topic = db.execute(
        "SELECT uuid FROM messenger_topics WHERE project_id=%s AND provider_identity='42:General'",
        (account["project_id"],),
    ).fetchone()[0]
    message = {**event()["message"], "subject": "Renamed topic"}
    http.request.return_value = {"message": message}
    apply(
        incoming,
        {
            "type": "update_message",
            "message_id": 101,
            "message_ids": [101],
            "stream_id": 42,
            "orig_subject": "General",
            "subject": "Renamed topic",
            "propagate_mode": "change_all",
        },
    )
    drain()
    assert (
        db.execute(
            "SELECT name FROM messenger_topics WHERE project_id=%s AND uuid=%s",
            (account["project_id"], topic),
        ).fetchone()[0]
        == "Renamed topic"
    )
    assert (
        uuid.UUID(api.get("/v1/messenger/messages/").json()[0]["topic_uuid"]) == topic
    )
    apply(incoming, {"type": "delete_message", "message_ids": [101]})
    drain()
    assert "topic.deleted" in [item["kind"] for item in client_events(incoming)]


def test_attachment_events_before_message_allow_later_file_removal(
    incoming, monkeypatch, tmp_path
):
    _api, db, account, http, _url = incoming
    monkeypatch.setenv("WORKSPACE_FILE_STORAGE_PATH", str(tmp_path))
    http.download = mock.AsyncMock(return_value=(b"file", "text/plain"))
    apply(
        incoming,
        {
            "type": "attachment",
            "op": "add",
            "attachment": {"id": 55, "path_id": "1/a/file.txt", "name": "file.txt"},
        },
    )
    apply(incoming, event("[file](/user_uploads/1/a/file.txt)"))
    drain()
    apply(incoming, {"type": "attachment", "op": "remove", "attachment": {"id": 55}})
    drain()
    assert (
        db.execute(
            "SELECT count(*) FROM m_workspace_files WHERE project_id=%s",
            (account["project_id"],),
        ).fetchone()[0]
        == 0
    )
    assert "file.deleted" in [item["kind"] for item in client_events(incoming)]


def test_direct_messages_share_one_conversation_in_both_directions(incoming):
    api, db, account, _http, _url = incoming
    linked, peer = peer_account(incoming)
    recipients = [{"id": 7, "full_name": "Sender"}, {"id": 8, "full_name": "Peer"}]
    first = event()
    first["message"].update(
        type="private", recipient_id=1, display_recipient=recipients
    )
    first["message"].pop("stream_id")
    first["message"].pop("subject")
    second = {
        "type": "message",
        "message": {**first["message"], "id": 102, "sender_id": 8, "recipient_id": 2},
    }
    try:
        apply(incoming, first)
        apply(peer, second)
        drain()
        streams = db.execute(
            "SELECT owner_uuid,direct_user_uuid FROM messenger_streams WHERE project_id=%s",
            (account["project_id"],),
        ).fetchall()
        assert len(streams) == 1
        assert streams[0] == (account["owner_user_uuid"], linked.owner_user_uuid)
        assert len(api.get("/v1/messenger/messages/").json()) == 2
        assert (
            len(api.get("/v1/messenger/messages/", user=linked.owner_user_uuid).json())
            == 2
        )
    finally:
        linked.delete()


@pytest.mark.parametrize("order", ["zulip-first", "workspace-first", "concurrent"])
def test_workspace_and_zulip_share_one_direct_stream(incoming, order):
    api, db, account, _http, _url = incoming
    linked, peer = peer_account(incoming)
    streams_url = "/v1/messenger/streams/"
    topics_url = "/v1/messenger/stream_topics/"
    first = direct_event()
    request = {"name": "Direct", "direct_user_uuid": str(linked.owner_user_uuid)}
    try:
        if order == "zulip-first":
            apply(incoming, first)
            drain()
        if order == "concurrent":
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                importing = pool.submit(apply, incoming, first)
                created = api.post(streams_url, json=request)
                importing.result(timeout=15)
        else:
            created = api.post(streams_url, json=request)
        assert created.status_code in (200, 201), created.text
        direct_uuid = created.json()["uuid"]
        topic = api.post(
            topics_url, json={"stream_uuid": direct_uuid, "name": "Workspace topic"}
        )
        assert topic.status_code == 201, topic.text
        assert topic.json()["source_name"] == "native"
        if order == "workspace-first":
            apply(incoming, first)
        apply(peer, first)
        drain()
        reopened = api.post(
            streams_url,
            user=linked.owner_user_uuid,
            json={**request, "direct_user_uuid": str(account["owner_user_uuid"])},
        )
        assert reopened.status_code in (200, 201), reopened.text
        assert reopened.json()["uuid"] == direct_uuid

        stream_origins = db.execute(
            """
            SELECT source_name FROM messenger_streams
            WHERE project_id=%s AND private AND deleted_at IS NULL
            ORDER BY source_name
            """,
            (account["project_id"],),
        ).fetchall()
        assert len(stream_origins) == 1, stream_origins

        for user in (account["owner_user_uuid"], linked.owner_user_uuid):
            streams = api.get(streams_url, user=user).json()
            private_streams = [
                stream["uuid"] for stream in streams if stream["private"]
            ]
            assert private_streams == [direct_uuid]
            topics = api.get(topics_url, user=user).json()
            assert any(row["uuid"] == topic.json()["uuid"] for row in topics)
            messages = api.get("/v1/messenger/messages/", user=user).json()
            assert len(messages) == 1
            assert messages[0]["stream_uuid"] == direct_uuid
            assert messages[0]["topic_uuid"] != topic.json()["uuid"]

        zulip_topic = next(row for row in topics if row["source_name"] == "zulip")
        selected = api.post(
            f"{topics_url}{zulip_topic['uuid']}/actions/set_default/invoke"
        )
        assert selected.status_code == 200, selected.text
        topics_before_reopen = {row["uuid"] for row in api.get(topics_url).json()}
        reopened = api.post(streams_url, json=request)
        assert reopened.status_code in (200, 201), reopened.text
        assert reopened.json()["default_topic_uuid"] == zulip_topic["uuid"]
        assert {row["uuid"] for row in api.get(topics_url).json()} == topics_before_reopen
    finally:
        linked.delete()


@pytest.mark.isolated_schema
@pytest.mark.parametrize("scenario", ["plain", "has-key", "unlinked"])
def test_merge_direct_stream_migration_keeps_history_and_topic_sources(
    incoming, tmp_path, monkeypatch, scenario
):
    monkeypatch.setenv("WORKSPACE_FILE_STORAGE_PATH", str(tmp_path))
    api, db, account, _http, _url = incoming
    linked, peer = peer_account(incoming)
    streams_url = "/v1/messenger/streams/"
    messages_url = "/v1/messenger/messages/"
    incoming_dm = direct_event()
    try:
        apply(incoming, incoming_dm)
        apply(peer, incoming_dm)
        drain()
        zulip_stream = api.get(streams_url).json()[0]
        imported = api.get(messages_url).json()[0]
        with mock.patch.object(
            helpers,
            "SELECT_DIRECT_STREAMS_SQL",
            helpers.SELECT_DIRECT_STREAMS_SQL + " AND false",
        ):
            response = api.post(
                streams_url,
                json={
                    "name": "Direct",
                    "direct_user_uuid": str(linked.owner_user_uuid),
                },
            )
        assert response.status_code == 201, response.text
        native_stream = response.json()
        assert native_stream["uuid"] != zulip_stream["uuid"]
        native_scope = {
            "stream_uuid": native_stream["uuid"],
            "topic_uuid": native_stream["default_topic_uuid"],
        }
        attachment = api.post(
            "/v1/messenger/files/",
            data={"stream_uuid": native_stream["uuid"]},
            files={"file": ("workspace.txt", b"cassi migration fixture", "text/plain")},
        )
        assert attachment.status_code == 201, attachment.text
        file_uuid = attachment.json()["uuid"]
        local = api.post(
            messages_url,
            json={
                **native_scope,
                "payload": {"kind": "markdown", "content": "Local message"},
            },
        )
        assert local.status_code == 201, local.text
        draft = api.post(
            "/v1/messenger/drafts/",
            json={
                **native_scope,
                "uuid": str(uuid.uuid4()),
                "payload": {"kind": "markdown", "content": "Local draft"},
            },
        )
        assert draft.status_code == 201, draft.text
        drain()
        before = db.execute(
            "SELECT count(*) FROM messenger_user_message_unreads WHERE placement_uuid=%s",
            (local.json()["uuid"],),
        ).fetchone()[0]
        assert before > 0
        engine = migrations.MigrationEngine(str(conftest.MIGRATIONS_DIR))
        migration = next(
            conftest.MIGRATIONS_DIR.glob(
                "*-Unify-Workspace-and-Zulip-direct-chats-*.py"
            )
        )
        key = uuid.uuid4()
        if scenario == "has-key":
            db.execute(
                "UPDATE messenger_streams SET current_encryption_key_uuid=%s WHERE uuid=%s",
                (key, native_stream["uuid"]),
            )
        if scenario == "unlinked":
            unlinked = api.delete(
                f"/v1/messenger/external_accounts/{account['uuid']}",
                permissions=("workspace.external_account.delete",),
            )
            assert unlinked.status_code == 204, unlinked.text
            # Keep a historical access row that is hidden by the inactive membership.
            db.execute(
                """
                INSERT INTO messenger_user_message_bindings (uuid,project_id,placement_uuid,user_uuid)
                VALUES (%s,%s,%s,%s)
                """,
                (
                    uuid.uuid4(),
                    account["project_id"],
                    imported["uuid"],
                    account["owner_user_uuid"],
                ),
            )
            assert {row["uuid"] for row in api.get(messages_url).json()} == {
                local.json()["uuid"]
            }
        engine.rollback_migration(migration.name)
        engine.apply_migration(migration.name)
        if scenario == "has-key":
            assert {row["uuid"] for row in api.get(streams_url).json()} == {
                native_stream["uuid"],
                zulip_stream["uuid"],
            }
            assert db.execute(
                "SELECT current_encryption_key_uuid FROM messenger_streams WHERE uuid=%s",
                (native_stream["uuid"],),
            ).fetchone() == (key,)
            return

        for user in (account["owner_user_uuid"], linked.owner_user_uuid):
            streams = api.get(streams_url, user=user).json()
            assert [row["uuid"] for row in streams] == [zulip_stream["uuid"]]
            assert streams[0]["default_topic_uuid"] == native_scope["topic_uuid"]
            topics = api.get("/v1/messenger/stream_topics/", user=user).json()
            expected_topics = {native_scope["topic_uuid"]: "native"}
            expected_messages = {local.json()["uuid"]}
            if scenario != "unlinked" or user != account["owner_user_uuid"]:
                expected_topics[imported["topic_uuid"]] = "zulip"
                expected_messages.add(imported["uuid"])
            assert {
                row["uuid"]: row["source_name"] for row in topics
            } == expected_topics
            messages = api.get(messages_url, user=user).json()
            assert {row["uuid"] for row in messages} == expected_messages
            assert {row["stream_uuid"] for row in messages} == {zulip_stream["uuid"]}
            download = api.get(
                f"/v1/messenger/files/{file_uuid}/actions/download", user=user
            )
            assert download.status_code == 200, download.text
            assert download.content == b"cassi migration fixture"
        old_link = api.get(streams_url + native_stream["uuid"])
        assert old_link.json()["uuid"] == zulip_stream["uuid"]
        assert (
            api.get("/v1/messenger/drafts/" + draft.json()["uuid"]).json()[
                "stream_uuid"
            ]
            == zulip_stream["uuid"]
        )
        assert (
            db.execute(
                "SELECT count(*) FROM messenger_user_message_unreads WHERE placement_uuid=%s",
                (local.json()["uuid"],),
            ).fetchone()[0]
            == before
        )
    finally:
        linked.delete()


@pytest.mark.isolated_schema
def test_merge_keeps_queued_workspace_message_audience(incoming):
    api, db, account, _, _ = incoming
    linked, peer = peer_account(incoming)
    streams_url = "/v1/messenger/streams/"
    messages_url = "/v1/messenger/messages/"
    try:
        opened = api.post(
            streams_url,
            json={"name": "Direct", "direct_user_uuid": str(linked.owner_user_uuid)},
        )
        assert opened.status_code == 201, opened.text
        native = opened.json()
        queued = api.post(
            messages_url,
            json={
                "stream_uuid": native["uuid"],
                "topic_uuid": native["default_topic_uuid"],
                "payload": {"kind": "markdown", "content": "Queued Workspace message"},
            },
        )
        assert queued.status_code == 201, queued.text
        placement_uuid = queued.json()["uuid"]
        with mock.patch.object(
            helpers,
            "SELECT_DIRECT_STREAMS_SQL",
            helpers.SELECT_DIRECT_STREAMS_SQL + " AND false",
        ):
            apply(incoming, direct_event())
            apply(peer, direct_event())
        streams = api.get(streams_url).json()
        zulip = next(row for row in streams if row["source_name"] == "zulip")
        assert zulip["uuid"] != native["uuid"]
        assert (
            api.get(
                messages_url + placement_uuid, user=linked.owner_user_uuid
            ).status_code
            == 404
        )
        assert db.execute(
            """
            SELECT member.membership_started_at > placement.created_at
            FROM messenger_stream_bindings member
            JOIN messenger_message_placements placement ON placement.project_id=member.project_id
            WHERE member.project_id=%s AND member.stream_uuid=%s AND member.user_uuid=%s
              AND placement.uuid=%s
            """,
            (
                account["project_id"],
                zulip["uuid"],
                linked.owner_user_uuid,
                placement_uuid,
            ),
        ).fetchone() == (True,)

        engine = migrations.MigrationEngine(str(conftest.MIGRATIONS_DIR))
        migration = next(
            conftest.MIGRATIONS_DIR.glob(
                "*-Unify-Workspace-and-Zulip-direct-chats-*.py"
            )
        )
        engine.rollback_migration(migration.name)
        engine.apply_migration(migration.name)
        drain()
        delivered = api.get(messages_url + placement_uuid, user=linked.owner_user_uuid)
        assert delivered.status_code == 200, delivered.text
        assert delivered.json()["stream_uuid"] == zulip["uuid"]
    finally:
        linked.delete()


@pytest.mark.isolated_schema
@pytest.mark.parametrize("upgrade", [False, True], ids=["live", "migration"])
def test_two_zulip_providers_share_a_direct_chat_and_keep_separate_routes(
    incoming, upgrade
):
    from workspace.tests.integration import test_zulip_history as history_tests

    api, db, account, http, url = incoming
    linked, peer = peer_account(incoming)
    second_realm = []
    for user, remote in (
        (account["owner_user_uuid"], 17),
        (linked.owner_user_uuid, 18),
    ):
        external = external_models.ExternalAccount(
            project_id=account["project_id"],
            owner_user_uuid=user,
            provider="zulip",
            external_account_id=str(remote),
            status="active",
            settings={
                "server_url": "https://other-zulip.example.test",
                "email": f"member-{remote}@example.test",
                "api_key": "test-key",
            },
        )
        external.insert()
        with db.cursor(row_factory=rows.dict_row) as cursor:
            cursor.execute(zulip_incoming.SELECT_ACCOUNT_SQL, (external.uuid,))
            second_realm.append((external, (api, db, cursor.fetchone(), http, url)))
    streams_url = "/v1/messenger/streams/"
    messages_url = "/v1/messenger/messages/"
    opened = api.post(
        streams_url,
        json={"name": "Direct", "direct_user_uuid": str(linked.owner_user_uuid)},
    )
    assert opened.status_code == 201, opened.text
    native = opened.json()

    try:
        fallback = (
            mock.patch.object(
                helpers,
                "SELECT_DIRECT_STREAMS_SQL",
                helpers.SELECT_DIRECT_STREAMS_SQL + " AND false",
            )
            if upgrade
            else contextlib.nullcontext()
        )
        with fallback:
            apply(incoming, direct_event())
            apply(peer, direct_event())
            apply(
                second_realm[0][1],
                direct_event("Message from the other provider", sender=17, peer=18),
            )
            apply(
                second_realm[1][1],
                direct_event("Message from the other provider", sender=17, peer=18),
            )
        drain()
        original_streams = [row["uuid"] for row in api.get(streams_url).json()]
        if upgrade:
            assert len(original_streams) == 3
            engine = migrations.MigrationEngine(str(conftest.MIGRATIONS_DIR))
            migration = next(
                conftest.MIGRATIONS_DIR.glob(
                    "*-Unify-Workspace-and-Zulip-direct-chats-*.py"
                )
            )
            engine.rollback_migration(migration.name)
            engine.apply_migration(migration.name)
            merged = api.get(streams_url).json()
            assert len(merged) == 1
            canonical_url = streams_url + merged[0]["uuid"]
            merged_messages = {row["uuid"] for row in api.get(messages_url).json()}
            assert len(merged_messages) == 2
            engine.rollback_migration(migration.name)
            assert api.get(canonical_url).status_code == 200
            assert {
                row["uuid"] for row in api.get(messages_url).json()
            } == merged_messages
            engine.apply_migration(migration.name)

        streams = api.get(streams_url).json()
        assert len(streams) == 1, streams
        stream = streams[0]["uuid"]
        assert api.get(streams_url + native["uuid"]).json()["uuid"] == stream
        for original_uuid in original_streams:
            response = api.get(streams_url + original_uuid)
            assert response.status_code == 200, response.text
            assert response.json()["uuid"] == stream
        topics = api.get("/v1/messenger/stream_topics/").json()
        assert sum(topic["source_name"] == "native" for topic in topics) == 1
        assert sum(topic["source_name"] == "zulip" for topic in topics) == 2
        imported = api.get(messages_url).json()
        assert len(imported) == 2
        assert {message["stream_uuid"] for message in imported} == {stream}
        for message in imported:
            response = api.post(
                messages_url,
                json={
                    "stream_uuid": stream,
                    "topic_uuid": message["topic_uuid"],
                    "payload": {"kind": "markdown", "content": "Reply"},
                },
            )
            assert response.status_code == 201, response.text

        assert dict(
            db.execute(
                """
            SELECT external_account_uuid,data->'recipient_ids' FROM zulip_outgoing_intents
            WHERE project_id=%s AND entity_type='message' AND operation='insert'
            """,
                (account["project_id"],),
            ).fetchall()
        ) == {account["uuid"]: [8], second_realm[0][0].uuid: [18]}

        secondary = second_realm[0][1]
        historical = {
            **direct_event(identifier=100, sender=18, peer=17)["message"],
            "reactions": [],
        }

        async def import_history():
            async with history_tests.worker(secondary, {100: historical}) as (
                service,
                _,
            ):
                await history_tests.drain(service, secondary[2])

        history_tests.request(db, secondary[2])
        asyncio.run(import_history())
        from_history = next(
            row
            for row in api.get(messages_url).json()
            if row["provider_identity"] == "100"
        )
        secondary_topic = next(
            topic["uuid"]
            for topic in topics
            if topic["provider_uuid"] == str(second_realm[0][0].provider_uuid)
        )
        assert (from_history["stream_uuid"], from_history["topic_uuid"]) == (
            stream,
            secondary_topic,
        )

        removed = api.delete(
            f"/v1/messenger/external_accounts/{account['uuid']}",
            permissions=("workspace.external_account.delete",),
        )
        assert removed.status_code == 204, removed.text
        assert [row["uuid"] for row in api.get(streams_url).json()] == [stream]
        assert {
            topic["provider_uuid"]
            for topic in api.get("/v1/messenger/stream_topics/").json()
        } == {
            None,
            str(second_realm[0][0].provider_uuid),
        }
        assert {
            message["provider_uuid"] for message in api.get(messages_url).json()
        } == {
            str(second_realm[0][0].provider_uuid),
        }
        assert (
            len(
                api.get(
                    "/v1/messenger/stream_topics/", user=linked.owner_user_uuid
                ).json()
            )
            == 3
        )
        apply(peer, direct_event(identifier=102, sender=8, peer=7))
        drain()
        assert {
            message["provider_uuid"] for message in api.get(messages_url).json()
        } == {
            str(second_realm[0][0].provider_uuid),
        }
        assert any(
            message["provider_identity"] == "102"
            for message in api.get(messages_url, user=linked.owner_user_uuid).json()
        )

        old_secondary = second_realm[0][0]
        disconnected = api.delete(
            f"/v1/messenger/external_accounts/{old_secondary.uuid}",
            permissions=("workspace.external_account.delete",),
        )
        assert disconnected.status_code == 204, disconnected.text
        replacement = external_models.ExternalAccount(
            project_id=account["project_id"],
            owner_user_uuid=account["owner_user_uuid"],
            provider="zulip",
            external_account_id="19",
            status="active",
            settings=old_secondary.settings,
        )
        replacement.insert()
        try:
            with db.cursor(row_factory=rows.dict_row) as cursor:
                cursor.execute(zulip_incoming.SELECT_ACCOUNT_SQL, (replacement.uuid,))
                new_account = cursor.fetchone()
            apply(
                (api, db, new_account, http, url),
                direct_event(identifier=103, sender=19, peer=18),
            )
            visible = api.get(messages_url).json()
            assert [message["provider_identity"] for message in visible] == ["103"]
            assert visible[0]["stream_uuid"] != stream
        finally:
            replacement.delete()
    finally:
        for external, _ in reversed(second_realm):
            external.delete()
        linked.delete()


def test_incoming_direct_message_and_unlink_finish_without_restoring_access(
    incoming, monkeypatch
):
    api, db, account, _, _ = incoming
    linked, peer = peer_account(incoming)
    messages_url = "/v1/messenger/messages/"
    entered, release = threading.Event(), threading.Event()
    query_rows = incoming_operations.rows

    async def pause_after_audience(connection, sql, parameters=()):
        selected = await query_rows(connection, sql, parameters)
        if sql == incoming_operations.SELECT_MESSAGE_AUDIENCE_SQL:
            entered.set()
            assert await asyncio.to_thread(release.wait, 10)
        return selected

    try:
        opened = api.post(
            "/v1/messenger/streams/",
            json={"name": "Direct", "direct_user_uuid": str(linked.owner_user_uuid)},
        )
        assert opened.status_code == 201, opened.text
        apply(peer, direct_event())
        drain()
        monkeypatch.setattr(incoming_operations, "rows", pause_after_audience)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            delivery = pool.submit(apply, peer, direct_event(identifier=102))
            try:
                assert entered.wait(5)
                unlink = pool.submit(
                    api.delete,
                    f"/v1/messenger/external_accounts/{account['uuid']}",
                    permissions=("workspace.external_account.delete",),
                )
                deadline = time.monotonic() + 5
                while not unlink.done():
                    if db.execute(
                        """
                        SELECT 1 FROM pg_stat_activity
                        WHERE datname=current_database() AND wait_event_type='Lock'
                        """
                    ).fetchone():
                        break
                    assert time.monotonic() < deadline
                    time.sleep(0.01)
            finally:
                release.set()
            delivery.result(timeout=10)
            removed = unlink.result(timeout=10)
        assert removed.status_code == 204, removed.text
        assert api.get(messages_url).json() == []
        assert any(
            message["provider_identity"] == "102"
            for message in api.get(messages_url, user=linked.owner_user_uuid).json()
        )
    finally:
        linked.delete()


@pytest.mark.parametrize(
    "pending",
    ["history-rebuild", "fanout-after-default-change", "fanout-after-native-deletion"],
)
def test_unlinked_zulip_topic_stays_hidden_when_projection_runs(incoming, pending):
    api, db, account, _, _ = incoming
    linked, peer = peer_account(incoming)
    streams_url = "/v1/messenger/streams/"
    messages_url = "/v1/messenger/messages/"
    request = {"name": "Direct", "direct_user_uuid": str(linked.owner_user_uuid)}
    imported = direct_event("Before disconnecting")
    try:
        opened = api.post(streams_url, json=request)
        assert opened.status_code == 201, opened.text
        stream_uuid = opened.json()["uuid"]
        apply(incoming, imported)
        apply(peer, imported)
        drain()
        topic_uuid = api.get(messages_url).json()[0]["topic_uuid"]

        if pending == "history-rebuild":
            db.execute(
                "UPDATE messenger_stream_bindings SET active=false WHERE stream_uuid=%s AND user_uuid=%s",
                (stream_uuid, account["owner_user_uuid"]),
            )
            reopened = api.post(streams_url, json=request)
            assert reopened.status_code in (200, 201), reopened.text
            assert reopened.json()["uuid"] == stream_uuid
            assert db.execute(
                """
                SELECT 1 FROM messenger_domain_outbox_events
                WHERE project_id=%s AND event_kind='topic_membership_policy_rebuild'
                  AND payload->>'topic_uuid'=%s AND payload->>'user_uuid'=%s
                """,
                (account["project_id"], topic_uuid, api.user_uuid),
            ).fetchone()
        else:
            changed = api.post(
                f"/v1/messenger/stream_topics/{topic_uuid}/actions/set_default/invoke"
            )
            assert changed.status_code == 200, changed.text
            assert changed.json()["is_default"]
            sent = api.post(
                messages_url,
                user=linked.owner_user_uuid,
                json={
                    "stream_uuid": stream_uuid,
                    "topic_uuid": topic_uuid,
                    "payload": {
                        "kind": "markdown",
                        "content": "Queued before unlinking",
                    },
                },
            )
            assert sent.status_code == 201, sent.text

        removed = api.delete(
            f"/v1/messenger/external_accounts/{account['uuid']}",
            permissions=("workspace.external_account.delete",),
        )
        assert removed.status_code == 204, removed.text
        assert [row["uuid"] for row in api.get(streams_url).json()] == [stream_uuid]
        assert api.get(messages_url).json() == []
        if pending == "fanout-after-native-deletion":
            native_topic = opened.json()["default_topic_uuid"]
            deleted = api.delete(f"/v1/messenger/stream_topics/{native_topic}")
            assert deleted.status_code == 204, deleted.text
        drain()
        assert api.get(messages_url).json() == []
        assert api.get(messages_url, user=linked.owner_user_uuid).json()
    finally:
        linked.delete()


@pytest.mark.parametrize("members", [[7, 8], [7, 8, 9]])
@pytest.mark.parametrize("visible", [False, True])
def test_dm_links_resolve_only_to_existing_visible_workspace_streams(
    incoming, members, visible
):
    api, db, account, _http, _url = incoming
    peers = [peer_account(incoming, identifier)[0] for identifier in members[1:]]
    try:
        # Zulip can omit the current user and change member order in its URL.
        remote = ",".join(str(member) for member in reversed(members[1:]))
        url = account["settings"]["server_url"] + f"/#narrow/dm/{remote}-conversation"
        private = event(f"[This conversation]({url})", 901)
        private["message"].update(
            type="private",
            recipient_id=1,
            display_recipient=[
                {"id": member, "full_name": str(member)} for member in members
            ],
        )
        private["message"].pop("stream_id")
        private["message"].pop("subject")
        apply(incoming, private)
        created = api.get("/v1/messenger/messages/").json()[0]
        target = created["stream_uuid"]
        assert created["payload"]["content"] == (
            f"[This conversation](urn:stream:{target})"
        )
        if not visible:
            db.execute(
                "UPDATE messenger_stream_bindings SET active=false "
                "WHERE project_id=%s AND stream_uuid=%s AND user_uuid=%s",
                (account["project_id"], target, account["owner_user_uuid"]),
            )
        apply(incoming, event(f"[Conversation]({url})", 902))
        drain()
        messages = api.get("/v1/messenger/messages/").json()
        message = next(row for row in messages if row["provider_identity"] == "902")
        href = f"urn:stream:{target}" if visible else f"urn:url:{url}"
        assert message["payload"]["content"] == f"[Conversation]({href})"
        assert db.execute(
            "SELECT count(*) FROM messenger_streams WHERE project_id=%s",
            (account["project_id"],),
        ).fetchone() == (2,)
        assert db.execute(
            "SELECT active FROM messenger_stream_bindings "
            "WHERE project_id=%s AND stream_uuid=%s AND user_uuid=%s",
            (account["project_id"], target, account["owner_user_uuid"]),
        ).fetchone() == (visible,)
    finally:
        for peer in peers:
            peer.delete()


def test_message_move_removes_old_placement_and_publishes_both_scopes(incoming):
    api, db, account, http, _url = incoming
    apply(incoming, event())
    drain()
    previous = api.get("/v1/messenger/messages/").json()[0]
    apply(
        incoming,
        {
            "type": "subscription",
            "op": "add",
            "subscriptions": [{"stream_id": 43, "name": "Destination"}],
        },
    )
    moved = {**event()["message"], "stream_id": 43, "subject": "Moved"}
    http.request.return_value = {"message": moved}
    apply(
        incoming, {"type": "update_message", "message_ids": [101], "new_stream_id": 43}
    )
    drain()
    current = api.get("/v1/messenger/messages/").json()
    assert len(current) == 1
    assert current[0]["stream_uuid"] != previous["stream_uuid"]
    assert api.get(f"/v1/messenger/messages/{previous['uuid']}").status_code == 404
    assert (
        db.execute(
            "SELECT count(*) FROM messenger_message_placements WHERE project_id=%s",
            (account["project_id"],),
        ).fetchone()[0]
        == 1
    )
    assert any(
        item["kind"] == "message.deleted" and str(item["uuid"]) == previous["uuid"]
        for item in client_events(incoming)
    )


def test_api_changes_on_incoming_objects_capture_outgoing_routes(incoming):
    api, db, account, _http, _url = incoming
    apply(incoming, event())
    drain()
    stream = api.get("/v1/messenger/streams/").json()[0]
    response = api.post(
        "/v1/messenger/messages/",
        json={
            "stream_uuid": stream["uuid"],
            "payload": {"kind": "markdown", "content": "Outbound reply"},
        },
    )
    assert response.status_code == 201, response.text
    captured = db.execute(
        "SELECT entity_type,operation,data FROM zulip_outgoing_intents WHERE project_id=%s AND entity_type='message'",
        (account["project_id"],),
    ).fetchall()
    assert len(captured) == 1
    assert captured[0][:2] == ("message", "insert")
    assert captured[0][2]["stream_id"] == 42
    assert captured[0][2]["channel_type"] == "channel"
    assert captured[0][2]["account_identity"] == "7"


def test_inbox_preserves_order_across_retry_and_service_restart(incoming):
    apply(
        incoming,
        {
            "type": "subscription",
            "op": "add",
            "subscriptions": [{"stream_id": 42, "name": "Channel"}],
        },
    )
    apply(
        incoming,
        {
            "type": "user_topic",
            "stream_id": 42,
            "topic_name": "General",
            "visibility_policy": 0,
        },
    )
    _api, _db, account, http, url = incoming

    async def run():
        first = zulip_incoming.ZulipIncomingService(url)
        await first.db.open()
        try:
            async with first.db.transaction() as connection:
                await first.append(
                    connection,
                    account,
                    {"queue_id": "ordered"},
                    [
                        {"id": 1, **event("First")},
                        {"id": 2, **event("Second")},
                    ],
                )
            pending = await first.db.sql(zulip_incoming.SELECT_EVENT_SQL, ([], 10))
            assert [
                row["event_id"]
                for row in pending
                if row["external_account_uuid"] == account["uuid"]
            ] == [1]
            await first.db.sql(
                zulip_incoming.RETRY_EVENT_SQL, ("dependency", 1, pending[0]["id"])
            )
            assert not await first.db.sql(zulip_incoming.SELECT_EVENT_SQL, ([], 10))
            await first.db.sql(
                "UPDATE zulip_incoming_events SET next_retry_at=now() WHERE external_account_uuid=%s",
                (account["uuid"],),
            )
        finally:
            await first.db.close()
        restarted = zulip_incoming.ZulipIncomingService(url)
        await restarted.db.open()
        restarted.operations = incoming_operations.Operations(restarted.db, http)
        try:
            for expected in (1, 2):
                pending = await restarted.db.sql(
                    zulip_incoming.SELECT_EVENT_SQL, ([], 10)
                )
                assert [row["event_id"] for row in pending] == [expected]
                await restarted.process(pending[0])
            assert not await restarted.db.sql(zulip_incoming.SELECT_EVENT_SQL, ([], 10))
        finally:
            await restarted.db.close()

    asyncio.run(run())


@pytest.mark.parametrize("placement_references", [False, True])
def test_cutover_keeps_live_events_and_cursor_and_removes_history_tasks(
    _database, placement_references
):
    import importlib.util

    import psycopg

    with conftest.isolated_migration_database(
        "0265-Replace-outbound-Zulip-tasks-with-SQL-intents-9cafda.py"
    ) as url:
        with psycopg.connect(
            url, autocommit=True, row_factory=rows.dict_row
        ) as connection:
            if placement_references:
                for table in ("bridge_zulip_v5_deliveries", "bridge_zulip_v5_messages"):
                    connection.execute(
                        f"ALTER TABLE {table} ADD COLUMN placement_event_uuid uuid "
                        "REFERENCES bridge_zulip_v5_events(uuid) ON DELETE SET NULL"
                    )
                connection.execute(
                    "CREATE VIEW bridge_zulip_v5_retired_placement_states AS "
                    "SELECT uuid, placement_event_uuid FROM bridge_zulip_v5_messages"
                )
            owner, project = uuid.uuid4(), uuid.uuid4()
            conftest.seed_workspace_user(connection, owner, str(owner))
            account = external_models.ExternalAccount(
                project_id=project,
                owner_user_uuid=owner,
                provider="zulip",
                external_account_id="7",
                status="active",
                settings={
                    "server_url": "https://zulip.example.com",
                    "email": "user@example.com",
                },
            )
            account.insert()
            connection.execute(
                "UPDATE m_external_accounts_v2 SET status='backfill' WHERE uuid=%s",
                (account.uuid,),
            )
            generation, pending, completed, historical = [
                uuid.uuid4() for _ in range(4)
            ]
            connection.execute(
                """INSERT INTO bridge_zulip_v5_subscriptions
                (uuid,project_id,external_account_uuid,generation,queue_id,last_event_id,account_revision,longpoll_timeout)
                VALUES (%s,%s,%s,%s,'cutover-queue',6,'retired',90)""",
                (uuid.uuid4(), project, account.uuid, generation),
            )
            for identity, event_id, source in (
                (pending, 5, "zulip"),
                (completed, 6, "zulip"),
                (historical, None, "internal"),
            ):
                connection.execute(
                    """INSERT INTO bridge_zulip_v5_events
                    (uuid,project_id,external_account_uuid,generation,queue_id,event_id,source,payload,processed_at)
                    VALUES (%s,%s,%s,%s,'cutover-queue',%s,%s,'{"type":"heartbeat"}',now())""",
                    (identity, project, account.uuid, generation, event_id, source),
                )
            connection.execute(
                """INSERT INTO bridge_zulip_v5_tasks
                (uuid,project_id,external_account_uuid,realtime_event_uuid,content,status)
                VALUES (%s,%s,%s,%s,'{"kind":"import_messages"}','new'),
                       (%s,%s,%s,NULL,'{"kind":"full_backfill"}','new')""",
                (
                    uuid.uuid4(),
                    project,
                    account.uuid,
                    pending,
                    uuid.uuid4(),
                    project,
                    account.uuid,
                ),
            )
            path = next(conftest.MIGRATIONS_DIR.glob("0266-*.py"))
            spec = importlib.util.spec_from_file_location("incoming_cutover", path)
            migration = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(migration)
            with connection.transaction():
                migration.migration_step.upgrade(connection)
            assert connection.execute(
                "SELECT queue_id,last_event_id FROM zulip_incoming_subscriptions"
            ).fetchone() == {"queue_id": "cutover-queue", "last_event_id": 6}
            received = connection.execute(
                "SELECT uuid,processed_at IS NULL AS pending FROM zulip_incoming_events ORDER BY event_id"
            ).fetchall()
            assert received == [
                {"uuid": pending, "pending": True},
                {"uuid": completed, "pending": False},
            ]
            assert (
                connection.execute(
                    "SELECT to_regclass('bridge_zulip_v5_tasks') AS name"
                ).fetchone()["name"]
                is None
            )
            assert (
                connection.execute(
                    "SELECT to_regclass('bridge_zulip_v5_events') AS name"
                ).fetchone()["name"]
                is None
            )
            assert not connection.execute(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name IN ('bridge_zulip_v5_deliveries', 'bridge_zulip_v5_messages') "
                "AND column_name='placement_event_uuid'"
            ).fetchall()
            assert (
                connection.execute(
                    "SELECT to_regclass('bridge_zulip_v5_retired_placement_states') AS name"
                ).fetchone()["name"]
                is None
            )
            assert (
                connection.execute(
                    "SELECT status FROM m_external_accounts_v2 WHERE uuid=%s",
                    (account.uuid,),
                ).fetchone()["status"]
                == "syncing"
            )


@pytest.mark.parametrize("message", ["Invalid message(s)", "Invalid message ID"])
def test_topic_edit_skips_already_deleted_messages_in_the_event(incoming, message):
    api, _db, _account, http, _url = incoming
    initial = event()
    apply(incoming, initial)
    drain()
    updated = {
        **initial["message"],
        "subject": "Renamed surviving topic",
        "content": "Surviving edit",
        "last_edit_timestamp": initial["message"]["timestamp"] + 10,
    }
    original = http.request.side_effect

    async def get_message(account, method, path, data=None, **kwargs):
        if path == "/messages/102":
            raise incoming_operations.outgoing_operations.ApiError(
                400, {"code": "BAD_REQUEST", "msg": message}, "GET"
            )
        if path == "/messages/101":
            return {"message": updated}
        if original:
            return await original(account, method, path, data, **kwargs)
        raise AssertionError(path)

    http.request.side_effect = get_message
    apply(
        incoming,
        {
            "type": "update_message",
            "message_id": 102,
            "message_ids": [101, 102],
            "stream_id": 42,
            "orig_subject": "General",
            "subject": updated["subject"],
            "content": updated["content"],
            "propagate_mode": "change_all",
            "edit_timestamp": updated["last_edit_timestamp"],
        },
    )
    drain()
    messages = api.get("/v1/messenger/messages/").json()
    assert len(messages) == 1
    assert messages[0]["payload"]["content"] == "Surviving edit"
    assert (
        api.get("/v1/messenger/stream_topics/" + messages[0]["topic_uuid"]).json()[
            "name"
        ]
        == updated["subject"]
    )


def test_journal_read_enqueues_the_provider_flag_change(incoming):
    from oslo_config import cfg

    from workspace.common import mutation_journal_opts
    from workspace.services.messenger_workers import mutation_runtime
    from workspace.tests.integration import test_mutation_journal as journal_tests

    api, db, account, _http, _url = incoming
    unread = event()
    unread["flags"] = []
    apply(incoming, unread)
    drain()
    message = api.get("/v1/messenger/messages/").json()[0]
    assert message["read"] is False
    cfg.CONF.set_override("enabled", True, group=mutation_journal_opts.DOMAIN)
    runtime = mutation_runtime.MutationRuntime()
    try:
        response = api.post(
            f"/v1/messenger/messages/{message['uuid']}/actions/read/invoke"
        )
        assert response.status_code == 200, response.text
        journal_tests.drain(runtime, db)
        assert (
            api.get("/v1/messenger/messages/" + message["uuid"]).json()["read"] is True
        )
        intents = db.execute(
            "SELECT data->>'source_name',data->'flags',data->>'actor_uuid' FROM zulip_outgoing_intents WHERE entity_type='message_state' AND external_account_uuid=%s",
            (account["uuid"],),
        ).fetchall()
        assert len(intents) == 1
        assert intents[0][0] == "zulip" and intents[0][1] == {"read": True}
        assert intents[0][2] == str(account["owner_user_uuid"])
    finally:
        runtime.close()
        cfg.CONF.clear_override("enabled", group=mutation_journal_opts.DOMAIN)


def test_flags_do_not_recreate_a_state_deleted_with_its_message(incoming):
    api, db, account, _http, database_url = incoming
    apply(incoming, event())
    drain()
    message = api.get("/v1/messenger/messages/").json()[0]
    canonical = db.execute(
        "SELECT message_uuid FROM messenger_message_placements WHERE uuid=%s",
        (message["uuid"],),
    ).fetchone()[0]
    original_rows = incoming_operations.rows
    deleted = None

    def delete_message():
        with psycopg.connect(database_url, autocommit=True) as connection:
            connection.execute(
                "DELETE FROM messenger_messages WHERE uuid=%s", (canonical,)
            )

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:

        async def rows_during_delete(connection, query, parameters):
            nonlocal deleted
            result = await original_rows(connection, query, parameters)
            if query == incoming_operations.SELECT_STATES_SQL:
                deleted = pool.submit(delete_message)
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if (
                        deleted.done()
                        or db.execute(
                            "SELECT EXISTS(SELECT 1 FROM pg_stat_activity "
                            "WHERE datname=current_database() AND wait_event_type='Lock' "
                            "AND query LIKE 'DELETE FROM messenger_messages WHERE uuid=%')"
                        ).fetchone()[0]
                    ):
                        break
                    await asyncio.sleep(0.01)
                else:
                    pytest.fail("Concurrent deletion did not start")
            return result

        with mock.patch.object(incoming_operations, "rows", rows_during_delete):
            apply(
                incoming,
                {
                    "type": "update_message_flags",
                    "messages": [101],
                    "flag": "read",
                    "op": "add",
                },
            )
        assert deleted is not None
        deleted.result(timeout=5)
    assert api.get("/v1/messenger/messages/" + message["uuid"]).status_code == 404
    assert (
        db.execute(
            "SELECT count(*) FROM messenger_user_message_unreads WHERE project_id=%s",
            (account["project_id"],),
        ).fetchone()[0]
        == 0
    )


def test_topic_merge_uses_existing_destination_without_duplicate_identity(incoming):
    api, db, account, http, _url = incoming
    apply(incoming, event())
    destination = {**event(identifier=102)["message"], "subject": "Destination"}
    apply(incoming, {"type": "message", "message": destination})
    target = db.execute(
        "SELECT uuid FROM messenger_topics WHERE project_id=%s "
        "AND provider_identity='42:Destination'",
        (account["project_id"],),
    ).fetchone()[0]
    http.request.return_value = {
        "message": {**event()["message"], "subject": "Destination"}
    }
    apply(
        incoming,
        {
            "type": "update_message",
            "message_ids": [101],
            "stream_id": 42,
            "orig_subject": "General",
            "subject": "Destination",
            "propagate_mode": "change_all",
        },
    )
    drain()
    topics = db.execute(
        "SELECT uuid FROM messenger_topics WHERE project_id=%s "
        "AND deleted_at IS NULL AND provider_identity IN ('42:General','42:Destination')",
        (account["project_id"],),
    ).fetchall()
    assert topics == [(target,)]
    messages = api.get("/v1/messenger/messages/").json()
    assert len(messages) == 2
    assert all(message["topic_uuid"] == str(target) for message in messages)
    assert len({message["uuid"] for message in messages}) == 2


@pytest.mark.parametrize("flag", ["read", "starred"])
@pytest.mark.parametrize("all_messages", [None, False, True])
def test_empty_flag_list_only_applies_globally_with_explicit_all(
    incoming, flag, all_messages
):
    _api, db, account, _http, _url = incoming
    apply(incoming, event(), event(identifier=102))
    values = {"type": "update_message_flags", "messages": [], "flag": flag, "op": "add"}
    if all_messages is not None:
        values["all"] = all_messages
    before = db.execute(
        "SELECT count(*) FROM messenger_domain_outbox_events WHERE project_id=%s",
        (account["project_id"],),
    ).fetchone()[0]
    apply(incoming, values)
    states = db.execute(
        "SELECT read,starred FROM messenger_api_user_messages_v1 WHERE project_id=%s",
        (account["project_id"],),
    ).fetchall()
    expected = all_messages is True
    assert len(states) == 2
    assert all(row[0 if flag == "read" else 1] is expected for row in states)
    if not expected:
        assert (
            db.execute(
                "SELECT count(*) FROM messenger_domain_outbox_events WHERE project_id=%s",
                (account["project_id"],),
            ).fetchone()[0]
            == before
        )


def test_ready_incoming_event_reaches_clients_without_projection_drain(incoming):
    api, db, account, _http, _url = incoming
    apply(incoming, event())
    events = api.get("/v1/events/").json()
    assert any(
        row["payload"]["kind"] == "message.created"
        and row["payload"]["payload"]["content"] == "Hello"
        for row in events
    )
    assert (
        db.execute(
            "SELECT count(*) FROM messenger_projection_tasks WHERE project_id=%s "
            "AND task_kind='delivery_snapshot_event'",
            (account["project_id"],),
        ).fetchone()[0]
        == 0
    )


def test_thousand_read_flags_use_one_exact_batch_and_one_counter_scope(incoming):
    api, db, account, _http, _url = incoming
    apply(incoming, *(event(identifier=value) for value in range(1, 1002)))
    drain()
    before_events = len(client_events(incoming))
    before_counters = db.execute(
        "SELECT count(*) FROM messenger_domain_outbox_events WHERE project_id=%s",
        (account["project_id"],),
    ).fetchone()[0]
    select_rows = incoming_operations.rows

    async def bounded_rows(connection, statement, parameters=()):
        if statement == incoming_operations.SELECT_FLAG_SNAPSHOTS_SQL:
            await connection.execute("SET LOCAL statement_timeout='5s'")
        return await select_rows(connection, statement, parameters)

    with mock.patch.object(incoming_operations, "rows", wraps=bounded_rows) as queries:
        apply(
            incoming,
            {
                "type": "update_message_flags",
                "messages": list(range(1, 1001)),
                "flag": "read",
                "op": "add",
                "all": False,
            },
        )
    states = db.execute(
        "SELECT message.provider_identity,state.read "
        "FROM messenger_api_user_messages_v1 state "
        "JOIN messenger_message_placements place ON place.uuid=state.uuid "
        "JOIN messenger_messages message ON message.uuid=place.message_uuid "
        "WHERE state.project_id=%s",
        (account["project_id"],),
    ).fetchall()
    assert len(states) == 1001
    assert all(read == (identity != "1001") for identity, read in states)
    frames = client_events(incoming)[before_events:]
    assert len(frames) == 1
    assert frames[0]["kind"] == "messages.read"
    expected = {
        str(row[0])
        for row in db.execute(
            "SELECT uuid FROM messenger_api_user_messages_v1 "
            "WHERE project_id=%s AND read",
            (account["project_id"],),
        )
    }
    assert set(frames[0]["message_uuids"]) == expected
    assert queries.call_count <= 10
    assert (
        db.execute(
            "SELECT count(*) FROM messenger_domain_outbox_events WHERE project_id=%s",
            (account["project_id"],),
        ).fetchone()[0]
        == before_counters
    )
    assert (
        db.execute(
            "SELECT count(*) FROM messenger_counter_updates WHERE project_id=%s AND user_uuid=%s",
            (account["project_id"], account["owner_user_uuid"]),
        ).fetchone()[0]
        == 1
    )
    assert api.get("/v1/events/").status_code == 200


def test_unknown_flag_targets_do_not_fetch_or_import_history(incoming):
    api, _db, _account, http, _url = incoming
    apply(incoming, event())
    http.request.reset_mock()
    apply(
        incoming,
        {
            "type": "update_message_flags",
            "messages": [999999],
            "flag": "read",
            "op": "add",
        },
    )
    http.request.assert_not_called()
    assert len(api.get("/v1/messenger/messages/").json()) == 1


@pytest.mark.parametrize(
    "flag,present",
    [("read", True), ("read", False), ("starred", True), ("starred", False)],
)
def test_batched_flags_preserve_pending_personal_changes_and_exact_scope(
    incoming, flag, present
):
    _api, db, account, _http, _url = incoming
    initial = [] if present else [flag]
    apply(
        incoming,
        *({**event(identifier=value), "flags": initial} for value in (101, 102, 103)),
    )
    pending = db.execute(
        "SELECT uuid FROM messenger_messages WHERE project_id=%s AND provider_identity='101'",
        (account["project_id"],),
    ).fetchone()[0]
    db.execute(
        "INSERT INTO zulip_outgoing_intents(project_id,entity_type,entity_uuid,ordering_key,external_account_uuid,operation,data) "
        "VALUES (%s,'message_state',%s,'pending',%s,'update',%s)",
        (
            account["project_id"],
            uuid.uuid4(),
            account["uuid"],
            incoming_operations.json_value(
                {
                    "message_uuid": str(pending),
                    "user_uuid": str(account["owner_user_uuid"]),
                }
            ),
        ),
    )
    apply(
        incoming,
        {
            "type": "update_message_flags",
            "messages": [101, 102],
            "flag": flag,
            "op": "add" if present else "remove",
        },
    )
    states = db.execute(
        "SELECT message.provider_identity,state.read,state.starred "
        "FROM messenger_api_user_messages_v1 state "
        "JOIN messenger_message_placements place ON place.uuid=state.uuid "
        "JOIN messenger_messages message ON message.uuid=place.message_uuid "
        "WHERE state.project_id=%s",
        (account["project_id"],),
    ).fetchall()
    assert all(
        row[1 if flag == "read" else 2] == (present if row[0] == "102" else not present)
        for row in states
    )


def test_incoming_commits_once_while_the_publication_writer_is_busy(incoming):
    api, db, account, _http, url = incoming
    with psycopg.connect(url, autocommit=True) as locker:
        locker.execute(
            "SELECT pg_advisory_lock(hashtextextended(%s::text,0))",
            (account["project_id"],),
        )
        try:
            apply(incoming, event())
            assert (
                db.execute(
                    "SELECT count(*) FROM messenger_messages WHERE project_id=%s",
                    (account["project_id"],),
                ).fetchone()[0]
                == 1
            )
            assert (
                db.execute(
                    "SELECT count(*) FROM messenger_publication_outbox WHERE project_id=%s",
                    (account["project_id"],),
                ).fetchone()[0]
                > 0
            )
            assert not api.get("/v1/events/").json()
        finally:
            locker.execute(
                "SELECT pg_advisory_unlock(hashtextextended(%s::text,0))",
                (account["project_id"],),
            )
    drain()
    assert (
        sum(
            row["payload"]["kind"] == "message.created"
            for row in api.get("/v1/events/").json()
        )
        == 1
    )


def test_missing_dependency_does_not_block_another_message_in_the_same_chat(incoming):
    apply(
        incoming,
        {
            "type": "subscription",
            "op": "add",
            "subscriptions": [{"stream_id": 42, "name": "Channel"}],
        },
    )
    # Prepare the topic without creating a message.
    apply(
        incoming,
        {
            "type": "user_topic",
            "stream_id": 42,
            "topic_name": "General",
            "visibility_policy": 0,
        },
    )
    api, _db, account, http, url = incoming

    async def run():
        service = zulip_incoming.ZulipIncomingService(url)
        await service.db.open()
        operations = incoming_operations.Operations(service.db, http)
        original_prepare = operations.prepare

        async def prepare(account, payload):
            if payload.get("message", {}).get("id") == 101:
                raise incoming_operations.outgoing_operations.Pending(
                    "Dependency pending"
                )
            return await original_prepare(account, payload)

        operations.prepare = prepare
        service.operations = operations
        try:
            async with service.db.transaction() as connection:
                await service.append(
                    connection,
                    account,
                    {"queue_id": "independent"},
                    [
                        {"id": 1, **event("Waiting", 101)},
                        {"id": 2, **event("Independent", 102)},
                        {"id": 3, "type": "update_message", "message_id": 101},
                    ],
                )
            ready = await service.db.sql(zulip_incoming.SELECT_EVENT_SQL, ([], 10))
            assert [row["event_id"] for row in ready] == [1, 2]
            await asyncio.gather(*(service.process(row) for row in ready))
            rows = api.get("/v1/messenger/messages/").json()
            assert [row["payload"]["content"] for row in rows] == ["Independent"]
            publish()
            assert any(
                row["payload"]["kind"] == "message.created"
                for row in api.get("/v1/events/").json()
            )
            assert not await service.db.sql(
                "SELECT 1 FROM zulip_incoming_events WHERE queue_id=%s AND event_id=3 "
                "AND processed_at IS NOT NULL",
                ("independent",),
            )
        finally:
            await service.db.close()

    asyncio.run(run())


@pytest.mark.parametrize("move", [False, True])
def test_reactions_are_add_remove_only(incoming, move):
    api, _db, _account, _http, _url = incoming
    apply(incoming, event(), event(identifier=102))
    messages = api.get("/v1/messenger/messages/").json()
    reaction = api.post(
        "/v1/messenger/message_reactions/",
        json={
            "message_uuid": messages[0]["uuid"],
            "emoji_name": "thumbs_up",
        },
    )
    assert reaction.status_code == 201, reaction.text
    path = "/v1/messenger/message_reactions/" + reaction.json()["uuid"]
    values = {"message_uuid": messages[1]["uuid"]} if move else {"emoji_name": "heart"}
    assert api.put(path, json=values).status_code == 405
    assert api.get(path).json()["emoji_name"] == "thumbs_up"
    assert api.delete(path).status_code == 204
    replacement = api.post(
        "/v1/messenger/message_reactions/",
        json={
            "message_uuid": messages[0]["uuid"],
            "emoji_name": "heart",
        },
    )
    assert replacement.status_code == 201, replacement.text


@pytest.mark.parametrize("newer_remote", [False, True])
def test_message_conflicts_use_full_precision_update_time(incoming, newer_remote):
    api, db, account, http, _url = incoming
    original = event()
    apply(incoming, original)
    message = api.get("/v1/messenger/messages/").json()[0]
    updated = api.put(
        "/v1/messenger/messages/" + message["uuid"],
        json={
            "payload": {"kind": "markdown", "content": "Local edit"},
        },
    )
    assert updated.status_code == 200, updated.text
    local_time = datetime.datetime.fromtimestamp(
        original["message"]["timestamp"] + 2, datetime.timezone.utc
    ).replace(tzinfo=None, microsecond=500000)
    db.execute(
        "UPDATE messenger_messages SET content_updated_at=%s WHERE project_id=%s",
        (local_time, account["project_id"]),
    )
    assert (
        db.execute(
            "SELECT count(*) FROM zulip_outgoing_intents WHERE project_id=%s AND entity_type='message' AND status<>'done'",
            (account["project_id"],),
        ).fetchone()[0]
        > 0
    )
    remote_time = original["message"]["timestamp"] + (3 if newer_remote else 2)
    http.request.reset_mock()
    http.request.return_value = {
        "message": {
            **original["message"],
            "content": "Remote edit",
            "last_edit_timestamp": remote_time,
        }
    }
    apply(
        incoming,
        {
            "type": "update_message",
            "message_id": 101,
            "content": "Remote edit",
            "edit_timestamp": remote_time,
        },
    )
    actual = api.get("/v1/messenger/messages/" + message["uuid"]).json()["payload"][
        "content"
    ]
    assert actual == ("Remote edit" if newer_remote else "Local edit")
    if not newer_remote:
        http.request.assert_not_called()


def test_stale_queued_edit_cannot_replace_a_newer_provider_update(incoming):
    api, db, account, http, url = incoming
    original = event()
    apply(incoming, original)
    message = api.get("/v1/messenger/messages/").json()[0]
    assert (
        api.put(
            "/v1/messenger/messages/" + message["uuid"],
            json={
                "payload": {"kind": "markdown", "content": "Old pending edit"},
            },
        ).status_code
        == 200
    )
    with db.cursor(row_factory=rows.dict_row) as cursor:
        cursor.execute(
            "SELECT * FROM zulip_outgoing_intents WHERE project_id=%s AND entity_type='message' AND operation='update'",
            (account["project_id"],),
        )
        intent = cursor.fetchone()
    assert intent
    future = datetime.datetime.now(datetime.timezone.utc).replace(
        tzinfo=None
    ) + datetime.timedelta(seconds=10)
    with db.transaction():
        db.execute("SELECT set_config('workspace.zulip_incoming','on',true)")
        db.execute(
            "UPDATE messenger_messages SET content_uuid="
            "messenger_resolve_message_content(%s::jsonb,NULL),"
            "content_updated_at=%s WHERE project_id=%s",
            (
                json.dumps({"kind": "markdown", "content": "New provider edit"}),
                future,
                account["project_id"],
            ),
        )

    async def prepare():
        database = zulip_outgoing.Database(url)
        await database.open()
        try:
            return await incoming_operations.outgoing_operations.Operations(
                database, http
            ).prepare(intent, account)
        finally:
            await database.close()

    assert asyncio.run(prepare())["kind"] == "noop"


@pytest.mark.parametrize(
    "error,terminal",
    [
        (ValueError("Invalid event data"), True),
        (psycopg.DataError("Invalid provider value"), True),
        (psycopg.errors.NotNullViolation("Missing required provider value"), True),
        (psycopg.errors.CheckViolation("Invalid provider state"), True),
        (
            incoming_operations.outgoing_operations.ApiError(
                422, {"msg": "Invalid data"}
            ),
            True,
        ),
        (
            incoming_operations.outgoing_operations.ApiError(500, {"msg": "Try later"}),
            False,
        ),
        (
            incoming_operations.outgoing_operations.ApiError(
                429, {"msg": "Rate limited"}
            ),
            False,
        ),
        (incoming_operations.outgoing_operations.Pending("Missing dependency"), False),
    ],
)
def test_permanent_event_failure_does_not_block_the_next_event(
    incoming, error, terminal
):
    apply(
        incoming,
        {
            "type": "subscription",
            "op": "add",
            "subscriptions": [{"stream_id": 42, "name": "Channel"}],
        },
    )
    apply(
        incoming,
        {
            "type": "user_topic",
            "stream_id": 42,
            "topic_name": "General",
            "visibility_policy": 0,
        },
    )
    api, _db, account, http, url = incoming

    async def run():
        service = zulip_incoming.ZulipIncomingService(url)
        await service.db.open()
        service.operations = incoming_operations.Operations(service.db, http)
        prepare = service.operations.prepare

        async def poison(account, payload):
            if payload.get("invalid"):
                raise error
            return await prepare(account, payload)

        service.operations.prepare = poison
        try:
            async with service.db.transaction() as connection:
                await service.append(
                    connection,
                    account,
                    {"queue_id": "permanent"},
                    [
                        {"id": 1, **event(), "invalid": True},
                        {"id": 2, **event("Valid following event")},
                    ],
                )
            ready = await service.db.sql(zulip_incoming.SELECT_EVENT_SQL, ([], 10))
            assert [row["event_id"] for row in ready] == [1]
            await service.process(ready[0])
            saved = (
                await service.db.sql(
                    "SELECT processed_at,error FROM zulip_incoming_events WHERE id=%s",
                    (ready[0]["id"],),
                )
            )[0]
            assert (saved["processed_at"] is not None) is terminal
            assert saved["error"]
            next_events = await service.db.sql(
                zulip_incoming.SELECT_EVENT_SQL, ([], 10)
            )
            if terminal:
                assert (
                    _db.execute(
                        "SELECT status FROM m_external_accounts_v2 WHERE uuid=%s",
                        (account["uuid"],),
                    ).fetchone()[0]
                    == "error"
                )
                assert [row["event_id"] for row in next_events] == [2]
                await service.process(next_events[0])
                assert (
                    api.get("/v1/messenger/messages/").json()[0]["payload"]["content"]
                    == "Valid following event"
                )
            else:
                assert not any(row["event_id"] == 2 for row in next_events)
        finally:
            await service.db.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "reference", ["none", "file", "same_file", "upload", "failure"]
)
def test_incoming_file_removal_cleans_storage_after_commit(
    incoming, monkeypatch, tmp_path, reference
):
    _api, db, account, http, url = incoming
    monkeypatch.setenv("WORKSPACE_FILE_STORAGE_PATH", str(tmp_path))
    http.download = mock.AsyncMock(return_value=(b"file", "text/plain"))
    apply(
        incoming,
        {
            "type": "attachment",
            "op": "add",
            "attachment": {"id": 55, "path_id": "1/a/file.txt", "name": "file.txt"},
        },
    )
    apply(incoming, event("[file](/user_uploads/1/a/file.txt)"))
    with db.cursor(row_factory=rows.dict_row) as cursor:
        cursor.execute(
            "SELECT * FROM m_workspace_files WHERE project_id=%s",
            (account["project_id"],),
        )
        file = cursor.fetchone()
    blob = file_storage.get_workspace_file_path(
        file["uuid"], storage_object_id=file["storage_object_id"]
    )
    sidecar = file_storage._get_local_file_path(
        file_storage.get_workspace_file_metadata_object_id(file["uuid"])
    )
    assert blob.exists() and sidecar.exists()
    other = uuid.uuid4()
    if reference == "file":
        with db.transaction():
            db.execute("SELECT set_config('workspace.zulip_incoming','on',true)")
            db.execute(
                "INSERT INTO m_workspace_files SELECT (jsonb_populate_record(NULL::m_workspace_files,to_jsonb(file)||jsonb_build_object('uuid',%s::uuid,'provider_identity',NULL))).* FROM m_workspace_files file WHERE uuid=%s",
                (other, file["uuid"]),
            )
    elif reference == "upload":
        db.execute(
            "INSERT INTO zulip_outgoing_intents(project_id,entity_type,entity_uuid,ordering_key,external_account_uuid,operation,data) VALUES (%s,'file',%s,'pending-upload',%s,'insert',%s)",
            (
                account["project_id"],
                other,
                account["uuid"],
                incoming_operations.json_value(file),
            ),
        )
    apply(incoming, {"type": "attachment", "op": "remove", "attachment": {"id": 55}})
    if reference == "same_file":
        with db.transaction():
            db.execute("SELECT set_config('workspace.zulip_incoming','on',true)")
            db.execute(
                "INSERT INTO m_workspace_files SELECT (jsonb_populate_record(NULL::m_workspace_files,%s)).*",
                (incoming_operations.json_value(file),),
            )
    # The blob is still present immediately after the database deletion commits.
    assert blob.exists()
    with db.cursor(row_factory=rows.dict_row) as cursor:
        cursor.execute(
            "SELECT * FROM zulip_outgoing_intents WHERE project_id=%s AND entity_type='file' AND entity_uuid=%s AND operation='delete'",
            (account["project_id"], file["uuid"]),
        )
        cleanup = cursor.fetchone()
    assert cleanup
    http.request.reset_mock()

    async def finish():
        database = zulip_outgoing.Database(url)
        await database.open()
        operations = incoming_operations.outgoing_operations.Operations(database, http)
        try:
            prepared = await operations.prepare(cleanup, account)
            result = await operations.execute(cleanup, account, prepared, False)
            await operations.finish(cleanup, account, prepared, result)
        finally:
            await database.close()

    if reference == "upload":
        with pytest.raises(incoming_operations.outgoing_operations.Pending):
            asyncio.run(finish())
        assert blob.exists()
        assert (
            db.execute(
                "SELECT status FROM zulip_outgoing_intents WHERE id=%s",
                (cleanup["id"],),
            ).fetchone()[0]
            != "done"
        )
        db.execute(
            "UPDATE zulip_outgoing_intents SET status='done' WHERE entity_uuid=%s",
            (other,),
        )
    if reference == "failure":
        with monkeypatch.context() as patch:
            patch.setattr(
                file_storage,
                "delete_workspace_file",
                mock.Mock(side_effect=OSError("Storage unavailable")),
            )
            with pytest.raises(OSError, match="Storage unavailable"):
                asyncio.run(finish())
        assert blob.exists()
        assert (
            db.execute(
                "SELECT status FROM zulip_outgoing_intents WHERE id=%s",
                (cleanup["id"],),
            ).fetchone()[0]
            != "done"
        )
    asyncio.run(finish())
    assert blob.exists() is (reference in ("file", "same_file"))
    assert sidecar.exists() is (reference == "same_file")
    http.request.assert_not_called()


async def drain_incoming(service, limit=100):
    for _ in range(limit):
        ready = await service.db.sql(zulip_incoming.SELECT_EVENT_SQL, ([], 128))
        if not ready:
            if not await service.db.sql(
                "SELECT 1 FROM zulip_incoming_events WHERE processed_at IS NULL"
            ):
                publish()
                return
            await service.db.sql(
                "UPDATE zulip_incoming_events SET next_retry_at=now() WHERE processed_at IS NULL"
            )
            continue
        await asyncio.gather(*(service.process(row) for row in ready))
        await service.db.sql(
            "UPDATE zulip_incoming_events SET next_retry_at=now() WHERE processed_at IS NULL"
        )
    pytest.fail("Incoming inbox did not drain")


def test_ready_message_does_not_write_locked_topic_binding(incoming):
    api, db, account, http, url = incoming
    apply(incoming, event(identifier=100))
    http.request.reset_mock()

    async def run():
        service = zulip_incoming.ZulipIncomingService(url)
        await service.db.open()
        service.operations = incoming_operations.Operations(service.db, http)
        try:
            async with service.db.transaction() as connection:
                await service.append(
                    connection,
                    account,
                    {"queue_id": "ready-binding"},
                    [{"id": 1, **event(identifier=101)}],
                )
            ready = await service.db.sql(zulip_incoming.SELECT_EVENT_SQL, ([], 10))
            with psycopg.connect(url) as locker:
                locker.execute(
                    "SELECT 1 FROM messenger_user_topic_bindings WHERE project_id=%s FOR UPDATE",
                    (account["project_id"],),
                )
                await asyncio.wait_for(service.process(ready[0]), 0.5)
            assert await service.db.sql(
                "SELECT 1 FROM zulip_incoming_events WHERE id=%s AND processed_at IS NOT NULL",
                (ready[0]["id"],),
            )
        finally:
            await service.db.close()

    asyncio.run(run())
    assert len(api.get("/v1/messenger/messages/").json()) == 2


@pytest.mark.parametrize("subject", ["", "General"])
def test_incoming_message_does_not_lock_the_legacy_counter_scope(incoming, subject):
    api, db, account, http, url = incoming
    first = event(identifier=100)
    first["message"]["subject"] = subject
    first["message"]["timestamp"] += 2
    apply(incoming, first)
    stream = api.get("/v1/messenger/streams/").json()[0]
    db.execute(
        """INSERT INTO bridge_zulip_v5_message_counter_changes
        (project_id,user_uuid,scope_kind,scope_uuid,stream_uuid)
        VALUES (%s,%s,'user-stream',%s,%s) ON CONFLICT DO NOTHING""",
        (
            account["project_id"],
            account["owner_user_uuid"],
            stream["uuid"],
            stream["uuid"],
        ),
    )

    async def run():
        database = zulip_outgoing.Database(url)
        await database.open()
        operations = incoming_operations.Operations(database, http)
        try:
            second = event(identifier=101)
            second["message"]["subject"] = subject
            second["message"]["timestamp"] += 2
            prepared = await prepare_dependencies(operations, database, account, second)
            with psycopg.connect(url) as locker:
                assert locker.execute(
                    """SELECT 1 FROM bridge_zulip_v5_message_counter_changes
                    WHERE project_id=%s AND user_uuid=%s
                      AND scope_kind='user-stream' AND scope_uuid=%s FOR UPDATE""",
                    (
                        account["project_id"],
                        account["owner_user_uuid"],
                        stream["uuid"],
                    ),
                ).fetchone()
                async with database.transaction() as connection:
                    await connection.execute("SET LOCAL lock_timeout='200ms'")
                    await connection.execute(zulip_incoming.INCOMING_TRANSACTION_SQL)
                    await operations.apply(connection, account, prepared)
        finally:
            await database.close()

    asyncio.run(run())
    drain()
    messages = api.get("/v1/messenger/messages/").json()
    assert {message["provider_identity"] for message in messages} == {"100", "101"}
    topic_uuids = {message["topic_uuid"] for message in messages}
    assert len(topic_uuids) == 1
    # Select the actual message topic rather than the stream default container.
    topic_uuid = topic_uuids.pop()
    response = api.get(f"/v1/messenger/stream_topics/{topic_uuid}")
    assert response.status_code == 200, response.text
    topic = response.json()
    assert topic["unread_count"] == 2


def test_missing_topic_burst_shares_one_intention_and_removes_it_on_success(incoming):
    api, db, account, http, url = incoming
    apply(incoming, event(identifier=100))
    http.request.reset_mock()

    async def run():
        service = zulip_incoming.ZulipIncomingService(url)
        await service.db.open()
        service.operations = incoming_operations.Operations(service.db, http)
        try:
            values = [
                {"id": index, **event(identifier=200 + index)} for index in range(1, 17)
            ]
            for value in values:
                value["message"]["subject"] = "Missing topic"
            async with service.db.transaction() as connection:
                await service.append(
                    connection, account, {"queue_id": "missing-topic"}, values
                )
            ready = await service.db.sql(zulip_incoming.SELECT_EVENT_SQL, ([], 128))
            await asyncio.gather(*(service.process(row) for row in ready))
            intentions = await service.db.sql(
                "SELECT * FROM zulip_incoming_events WHERE payload->>'type'='ensure_dependency'"
            )
            assert len(intentions) == 1
            assert intentions[0]["payload"]["dependency"]["kind"] == "topic"
            assert not await service.db.sql(
                "SELECT 1 FROM zulip_incoming_events WHERE queue_id='missing-topic' AND processed_at IS NOT NULL"
            )
            await drain_incoming(service)
            assert not await service.db.sql(
                "SELECT 1 FROM zulip_incoming_events WHERE payload->>'type'='ensure_dependency'"
            )
            topics = await service.db.sql(
                "SELECT uuid FROM messenger_topics WHERE project_id=%s AND name='Missing topic'",
                (account["project_id"],),
            )
            assert len(topics) == 1
            assert (
                len(
                    await service.db.sql(
                        "SELECT 1 FROM messenger_user_topic_bindings WHERE topic_uuid=%s",
                        (topics[0]["uuid"],),
                    )
                )
                == 1
            )
            # A later missing dependency can be ensured again after successful deletion of its intention.
            async with service.db.transaction() as connection:
                await connection.execute(zulip_incoming.INCOMING_TRANSACTION_SQL)
                await connection.execute(
                    "DELETE FROM messenger_user_topic_bindings WHERE topic_uuid=%s",
                    (topics[0]["uuid"],),
                )
                value = {"id": 17, **event(identifier=217)}
                value["message"]["subject"] = "Missing topic"
                await service.append(
                    connection, account, {"queue_id": "missing-topic"}, [value]
                )
            await drain_incoming(service)
        finally:
            await service.db.close()

    asyncio.run(run())
    assert len(api.get("/v1/messenger/messages/").json()) == 18
    http.request.assert_not_called()


@pytest.mark.parametrize("free_slots", [128, 1])
def test_full_retry_window_cannot_starve_newer_topic_dependencies(incoming, free_slots):
    api, db, account, http, url = incoming
    apply(incoming, event(identifier=100))
    http.request.reset_mock()

    async def run():
        service = zulip_incoming.ZulipIncomingService(url)
        await service.db.open()
        service.operations = incoming_operations.Operations(service.db, http)
        try:
            values = [
                {"id": index, **event(identifier=200 + index)}
                for index in range(1, 129)
            ]
            for index, value in enumerate(values):
                value["message"]["subject"] = f"Missing topic {index % 2}"
            values.extend(
                [
                    {"id": 129, **event("Unrelated fresh message", 999)},
                    {"id": 130, "type": "delete_message", "message_id": 201},
                ]
            )
            async with service.db.transaction() as connection:
                await service.append(
                    connection, account, {"queue_id": "full-retry-window"}, values
                )
            parents = await service.db.sql(zulip_incoming.SELECT_EVENT_SQL, ([], 128))
            assert len(parents) == 128
            await asyncio.gather(*(service.process(row) for row in parents))
            dependencies = await service.db.sql(
                "SELECT id FROM zulip_incoming_events "
                "WHERE payload->>'type'='ensure_dependency' ORDER BY id"
            )
            dependency_ids = {row["id"] for row in dependencies}
            assert len(dependency_ids) == 2
            assert min(dependency_ids) > max(row["id"] for row in parents)
            # Reproduce the production window: every parent is ready to retry
            # before dispatch, and history yields to its overdue realtime work.
            await service.db.sql(
                "UPDATE zulip_incoming_events SET next_retry_at=now(), "
                "received_at=now()-interval '1 second' WHERE processed_at IS NULL"
            )
            busy_parameters = (
                account["project_id"],
                0.5,
                account["project_id"],
                256,
                256,
            )
            assert (await service.db.sql(zulip_history.BUSY_SQL, busy_parameters))[0][
                "busy"
            ]
            occupied = []
            for index in range(128 - free_slots):
                task = asyncio.create_task(asyncio.Event().wait())
                service.tasks[-index - 1] = task
                task.add_done_callback(service.completed)
                occupied.append(task)
            await service.dispatch()
            selected = {key for key in service.tasks if key > 0}
            assert len(selected & dependency_ids) == min(free_slots, 2)
            await asyncio.gather(
                *(task for key, task in service.tasks.items() if key > 0)
            )
            for task in occupied:
                task.cancel()
            await asyncio.gather(*occupied, return_exceptions=True)

            # Use the real dispatcher through completion, including the later
            # deletion, which must not overtake its pending message creation.
            for _ in range(32):
                await service.db.sql(
                    "UPDATE zulip_incoming_events SET next_retry_at=now() "
                    "WHERE processed_at IS NULL"
                )
                await service.dispatch()
                if not service.tasks:
                    break
                await asyncio.gather(*service.tasks.values())
            assert not await service.db.sql(
                "SELECT id FROM zulip_incoming_events WHERE processed_at IS NULL"
            )
            assert not await service.db.sql(
                "SELECT id FROM zulip_incoming_events WHERE error IS NOT NULL "
                "OR payload->>'type'='ensure_dependency'"
            )
            publish()
            assert not (await service.db.sql(zulip_history.BUSY_SQL, busy_parameters))[
                0
            ]["busy"]
        finally:
            tasks = list(service.tasks.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await service.db.close()

    asyncio.run(run())
    messages = api.get("/v1/messenger/messages/").json()
    assert {row["provider_identity"] for row in messages} == {
        "100",
        "999",
        *(str(value) for value in range(202, 329)),
    }
    # Every creation publishes once, even the message deleted after its create.
    assert db.execute(
        "SELECT count(*) FROM m_workspace_visible_events WHERE project_id=%s "
        "AND user_uuid=%s AND payload->>'kind'='message.created'",
        (account["project_id"], account["owner_user_uuid"]),
    ).fetchone() == (130,)
    http.request.assert_not_called()


def test_full_dependency_window_cannot_starve_its_newer_prerequisite(incoming):
    api, db, account, http, url = incoming

    async def run():
        service = zulip_incoming.ZulipIncomingService(url, dependency_delay=0)
        await service.db.open()
        service.operations = incoming_operations.Operations(service.db, http)
        try:
            async with service.db.transaction() as connection:
                await service.append(
                    connection,
                    account,
                    {"queue_id": "nested-dependencies"},
                    [
                        {
                            "id": index,
                            "type": "ensure_dependency",
                            "dependency": {
                                "kind": "topic",
                                "identity": f"42:Topic {index}",
                                "stream_identity": "42",
                                "subject": f"Topic {index}",
                            },
                        }
                        for index in range(128)
                    ],
                )
            parents = await service.db.sql(zulip_incoming.SELECT_EVENT_SQL, ([], 128))
            await asyncio.gather(*(service.process(row) for row in parents))
            prerequisite = await service.db.sql(
                "SELECT id FROM zulip_incoming_events "
                "WHERE payload->'dependency'->>'kind'='stream'"
            )
            assert len(prerequisite) == 1
            assert prerequisite[0]["id"] > max(row["id"] for row in parents)
            service.concurrency = 1
            # A parent and its inserted prerequisite can have the same
            # transaction timestamp. Each older parent may retry once, but
            # must then yield rather than win every single-slot selection.
            for _ in range(129):
                await service.dispatch()
                selected = set(service.tasks)
                await asyncio.gather(*service.tasks.values())
                if selected == {prerequisite[0]["id"]}:
                    break
            else:
                pytest.fail("Nested prerequisite starved behind its retrying parents")
            await drain_incoming(service)
        finally:
            tasks = list(service.tasks.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await service.db.close()

    asyncio.run(run())
    assert db.execute(
        "SELECT count(*) FROM messenger_topics WHERE project_id=%s "
        "AND provider_identity LIKE '42:Topic %%'",
        (account["project_id"],),
    ).fetchone() == (128,)
    assert not api.get("/v1/messenger/messages/").json()
    http.request.assert_awaited_once()


def test_dependency_chain_uses_dispatcher_without_inline_catalog_creation(incoming):
    api, db, account, http, url = incoming

    async def run():
        service = zulip_incoming.ZulipIncomingService(url)
        await service.db.open()
        service.operations = incoming_operations.Operations(service.db, http)
        try:
            async with service.db.transaction() as connection:
                await service.append(
                    connection,
                    account,
                    {"queue_id": "dependency-chain"},
                    [{"id": 1, **event()}],
                )
            ready = await service.db.sql(zulip_incoming.SELECT_EVENT_SQL, ([], 10))
            await service.process(ready[0])
            assert not await service.db.sql(
                "SELECT 1 FROM messenger_streams WHERE project_id=%s",
                (account["project_id"],),
            )
            assert not await service.db.sql(
                "SELECT 1 FROM messenger_messages WHERE project_id=%s",
                (account["project_id"],),
            )
            http.request.assert_not_called()
            await drain_incoming(service)
            assert not await service.db.sql(
                "SELECT 1 FROM zulip_incoming_events WHERE payload->>'type'='ensure_dependency'"
            )
        finally:
            await service.db.close()

    asyncio.run(run())
    assert len(api.get("/v1/messenger/messages/").json()) == 1
    http.request.assert_awaited_once()


def test_provider_identity_collisions_do_not_cross_message_or_read_state(incoming):
    api, db, account, http, url = incoming
    other = external_models.ExternalAccount(
        project_id=account["project_id"],
        owner_user_uuid=account["owner_user_uuid"],
        provider="zulip",
        external_account_id="7",
        status="active",
        settings={
            **account["settings"],
            "server_url": "https://other-zulip.example.com",
        },
    )
    other.insert()
    with db.cursor(row_factory=rows.dict_row) as cursor:
        cursor.execute(zulip_incoming.SELECT_ACCOUNT_SQL, (other.uuid,))
        second = cursor.fetchone()
    try:
        apply(incoming, event("First provider"))
        apply((api, db, second, http, url), event("Second provider"))
        apply(
            incoming,
            {
                "type": "update_message_flags",
                "messages": [101],
                "flag": "read",
                "op": "add",
            },
        )
        found = db.execute(
            "SELECT message.provider_uuid,message.payload->>'content',state.read FROM messenger_messages_with_content_v1 message JOIN messenger_message_placements placement ON placement.message_uuid=message.uuid AND placement.project_id=message.project_id JOIN messenger_api_user_messages_v1 state ON state.uuid=placement.uuid AND state.project_id=placement.project_id WHERE message.project_id=%s",
            (account["project_id"],),
        ).fetchall()
        assert set(found) == {
            (account["provider_uuid"], "First provider", True),
            (second["provider_uuid"], "Second provider", False),
        }
        apply(incoming, {"type": "delete_message", "message_id": 101})
        assert [
            row["payload"]["content"]
            for row in api.get("/v1/messenger/messages/").json()
        ] == ["Second provider"]
    finally:
        other.delete()


def test_dependency_enqueue_and_parent_deferral_rollback_together(incoming):
    _api, db, account, http, url = incoming

    async def run():
        service = zulip_incoming.ZulipIncomingService(url)
        await service.db.open()
        try:
            async with service.db.transaction() as connection:
                await service.append(
                    connection,
                    account,
                    {"queue_id": "atomic-intention"},
                    [{"id": 1, **event()}],
                )
            ready = (await service.db.sql(zulip_incoming.SELECT_EVENT_SQL, ([], 10)))[0]
            with (
                mock.patch.object(
                    zulip_incoming,
                    "RETRY_EVENT_SQL",
                    "SELECT 1/0 FROM (SELECT %s::text,%s::float,%s::bigint) ignored",
                ),
                pytest.raises(psycopg.errors.DivisionByZero),
            ):
                await service.defer_dependency(
                    ready,
                    account,
                    incoming_operations.MissingDependency(
                        {"kind": "stream", "identity": "42"}
                    ),
                )
            assert not await service.db.sql(
                "SELECT 1 FROM zulip_incoming_events WHERE payload->>'type'='ensure_dependency'"
            )
            assert (
                await service.db.sql(
                    "SELECT attempts FROM zulip_incoming_events WHERE id=%s",
                    (ready["id"],),
                )
            )[0]["attempts"] == 0
        finally:
            await service.db.close()

    asyncio.run(run())


def test_dependency_creation_and_intention_removal_rollback_together(incoming):
    _api, db, account, http, url = incoming

    async def run():
        service = zulip_incoming.ZulipIncomingService(url)
        await service.db.open()
        service.operations = incoming_operations.Operations(service.db, http)
        try:
            async with service.db.transaction() as connection:
                await service.append(
                    connection,
                    account,
                    {"queue_id": "atomic-creation"},
                    [{"id": 1, **event()}],
                )
            parent = (await service.db.sql(zulip_incoming.SELECT_EVENT_SQL, ([], 10)))[
                0
            ]
            await service.process(parent)
            intention = (
                await service.db.sql(
                    "SELECT * FROM zulip_incoming_events WHERE payload->>'type'='ensure_dependency'"
                )
            )[0]
            original = service.operations.ensure_dependency

            async def fail_after_creation(*args):
                await original(*args)
                raise psycopg.OperationalError("Connection lost before completion")

            with mock.patch.object(
                service.operations, "ensure_dependency", fail_after_creation
            ):
                await service.process(intention)
            assert not await service.db.sql(
                "SELECT 1 FROM messenger_streams WHERE project_id=%s",
                (account["project_id"],),
            )
            assert await service.db.sql(
                "SELECT 1 FROM zulip_incoming_events WHERE id=%s AND processed_at IS NULL",
                (intention["id"],),
            )
            await service.db.sql(
                "UPDATE zulip_incoming_events SET next_retry_at=now() WHERE id=%s",
                (intention["id"],),
            )
            await drain_incoming(service)
            assert not await service.db.sql(
                "SELECT 1 FROM zulip_incoming_events WHERE payload->>'type'='ensure_dependency'"
            )
        finally:
            await service.db.close()

    asyncio.run(run())


def test_permanent_dependency_failure_is_visible_without_retry_amplification(incoming):
    api, db, account, http, url = incoming
    apply(incoming, event(identifier=100))

    async def reply(account, method, path, *args, **kwargs):
        assert path == "/users/8"
        raise incoming_operations.outgoing_operations.ApiError(
            404, {"msg": "Unknown user"}
        )

    http.request.side_effect = reply
    http.request.reset_mock()

    async def run():
        service = zulip_incoming.ZulipIncomingService(url)
        await service.db.open()
        service.operations = incoming_operations.Operations(service.db, http)
        unknown = {"id": 1, **event("Unknown sender", 101)}
        unknown["message"]["sender_id"] = 8
        try:
            async with service.db.transaction() as connection:
                await service.append(
                    connection,
                    account,
                    {"queue_id": "terminal-dependency"},
                    [unknown, {"id": 2, **event("Valid event", 102)}],
                )
            await drain_incoming(service)
            failures = await service.db.sql(
                "SELECT payload,error FROM zulip_incoming_events WHERE error IS NOT NULL"
            )
            assert len(failures) == 2
            assert {row["payload"]["type"] for row in failures} == {
                "message",
                "ensure_dependency",
            }
            assert all(row["error"] for row in failures)
        finally:
            await service.db.close()

    asyncio.run(run())
    http.request.assert_awaited_once()
    assert {
        row["payload"]["content"] for row in api.get("/v1/messenger/messages/").json()
    } == {"Hello", "Valid event"}


def test_permanent_non_message_failure_releases_the_account_lane(incoming):
    api, db, account, http, url = incoming

    async def run():
        service = zulip_incoming.ZulipIncomingService(url)
        await service.db.open()
        service.operations = incoming_operations.Operations(service.db, http)
        original = service.operations.prepare

        async def prepare(account, payload):
            if payload["type"] == "stream":
                raise ValueError("Invalid catalog event")
            return await original(account, payload)

        service.operations.prepare = prepare
        try:
            async with service.db.transaction() as connection:
                await service.append(
                    connection,
                    account,
                    {"queue_id": "non-message-error"},
                    [
                        {"id": 1, "type": "stream", "op": "invalid"},
                        {
                            "id": 2,
                            "type": "subscription",
                            "op": "add",
                            "subscriptions": [
                                {"stream_id": 42, "name": "Valid catalog event"}
                            ],
                        },
                    ],
                )
            ready = await service.db.sql(zulip_incoming.SELECT_EVENT_SQL, ([], 10))
            assert [row["event_id"] for row in ready] == [1]
            await service.process(ready[0])
            ready = await service.db.sql(zulip_incoming.SELECT_EVENT_SQL, ([], 10))
            assert [row["event_id"] for row in ready] == [2]
            await service.process(ready[0])
            assert await service.db.sql(
                "SELECT 1 FROM zulip_incoming_events WHERE event_id=1 AND processed_at IS NOT NULL AND error IS NOT NULL"
            )
            assert await service.db.sql(
                "SELECT 1 FROM zulip_incoming_events WHERE event_id=2 AND processed_at IS NOT NULL AND error IS NULL"
            )
        finally:
            await service.db.close()

    asyncio.run(run())
    assert api.get("/v1/messenger/streams/").json()[0]["name"] == "Valid catalog event"


@pytest.mark.parametrize("content_kind", ["markdown", "attachment", "poll", "sticker"])
def test_shared_message_copies_keep_every_accounts_personal_effects(
    incoming, monkeypatch, tmp_path, content_kind
):
    api, db, account, http, url = incoming
    monkeypatch.setenv("WORKSPACE_FILE_STORAGE_PATH", str(tmp_path))
    linked, peer = peer_account(incoming)
    peer_data = peer[2]
    download_bytes = b"shared file"
    http.download = mock.AsyncMock(return_value=(download_bytes, "text/plain"))
    sticker = (
        seed_global_sticker(db, download_bytes) if content_kind == "sticker" else None
    )
    apply(incoming, event(identifier=100))
    apply(
        peer,
        {
            "type": "subscription",
            "op": "add",
            "subscriptions": [{"stream_id": 42, "name": "Channel"}],
        },
    )
    http.request.reset_mock()
    content = {
        "attachment": "[shared file](/user_uploads/1/shared/file.txt)",
        "poll": "/poll Shared poll\nMonday\nTuesday",
        "markdown": "Shared change",
        "sticker": f"![workspace-sticker:v1:{sticker}](/user_uploads/1/shared/sticker.png)",
    }[content_kind]
    first = {"id": 1, **event(content, 201)}
    first["message"]["flags"] = ["read"]
    second = {"id": 99, **event(content, 201)}
    second["message"]["flags"] = ["starred"]
    if content_kind == "poll":
        initialization = {
            "sender_id": 7,
            "msg_type": "widget",
            "content": json.dumps(
                {
                    "widget_type": "poll",
                    "extra_data": {
                        "question": "Shared poll",
                        "options": ["Monday", "Tuesday"],
                    },
                }
            ),
        }
        for value in (first, second):
            value["message"]["submessages"] = [initialization]
    try:

        async def run():
            service = zulip_incoming.ZulipIncomingService(url)
            await service.db.open()
            service.operations = incoming_operations.Operations(service.db, http)
            shared = mock.AsyncMock(wraps=service.operations.message)
            service.operations.message = shared

            async def admit(owner, queue, value):
                async with service.admission() as (connection, stage):
                    await service.append(
                        connection, owner, {"queue_id": queue}, [value], stage
                    )

            try:
                await asyncio.gather(
                    admit(account, "shared-a", first),
                    admit(peer_data, "shared-b", second),
                )
                saved = await service.db.sql(
                    "SELECT payload FROM zulip_incoming_events WHERE payload->>'type'='message'"
                )
                assert len(saved) == 2
                assert (
                    sum(bool(row["payload"].get("_personal_only")) for row in saved)
                    == 1
                )
                assert len(service.registry.entries) == 1
                await drain_incoming(service)
                assert shared.await_count == 1
                assert not await service.db.sql(
                    "SELECT id FROM zulip_incoming_events WHERE processed_at IS NULL OR error IS NOT NULL"
                )
                assert (
                    next(iter(service.registry.entries.values())).completed_at
                    is not None
                )
            finally:
                await service.db.close()

        asyncio.run(run())
        found = db.execute(
            "SELECT state.user_uuid,state.read,state.starred FROM messenger_api_user_messages_v1 state JOIN messenger_message_placements placement ON placement.uuid=state.uuid JOIN messenger_messages message ON message.uuid=placement.message_uuid WHERE message.project_id=%s AND message.provider_identity='201'",
            (account["project_id"],),
        ).fetchall()
        assert set(found) == {
            (account["owner_user_uuid"], True, False),
            (peer_data["owner_user_uuid"], False, True),
        }
        if content_kind == "poll":
            for owner in (account, peer_data):
                imported = api.get(
                    "/v1/messenger/messages/", user=owner["owner_user_uuid"]
                ).json()
                imported = next(
                    row for row in imported if row["payload"]["kind"] == "poll"
                )
                assert imported["payload"]["questions"][0]["text"] == "Shared poll"
        if content_kind == "sticker":
            http.download.assert_awaited_once()
            for owner in (account, peer_data):
                items = api.get(
                    "/v1/messenger/messages/", user=owner["owner_user_uuid"]
                ).json()
                imported = next(
                    item for item in items if item["provider_identity"] == "201"
                )
                assert (
                    imported["payload"]["content"]
                    == f"![sticker](urn:sticker:{sticker})"
                )
        if content_kind == "attachment":
            http.download.assert_awaited_once()
            assert (
                db.execute(
                    "SELECT count(DISTINCT viewer_user_uuid) FROM m_workspace_visible_files_v1 WHERE project_id=%s",
                    (account["project_id"],),
                ).fetchone()[0]
                == 2
            )
    finally:
        linked.delete()


def test_shared_admission_rolls_back_registry_and_cursor_on_commit_failure(incoming):
    api, db, account, http, url = incoming
    db.execute(
        zulip_incoming.SAVE_SUBSCRIPTION_SQL,
        (
            account["uuid"],
            account["project_id"],
            account["provider_uuid"],
            account["owner_user_uuid"],
            account["external_account_id"],
            account["settings"]["server_url"],
            "commit-failure",
            0,
            90,
        ),
    )

    async def run():
        service = zulip_incoming.ZulipIncomingService(url)
        await service.db.open()
        service.operations = incoming_operations.Operations(service.db, http)
        try:
            with pytest.raises(psycopg.errors.UniqueViolation):
                async with service.admission() as (connection, stage):
                    await service.append(
                        connection,
                        account,
                        {"queue_id": "commit-failure"},
                        [{"id": 1, **event()}],
                        stage,
                    )
                    assert service.registry.entries
                    await connection.execute(
                        "CREATE TEMP TABLE commit_guard(value int UNIQUE DEFERRABLE INITIALLY DEFERRED)"
                    )
                    await connection.execute("INSERT INTO commit_guard VALUES(1),(1)")
            assert not service.registry.entries and not service.registry.seen
            assert not service.registry.lock.locked()
            assert not await service.db.sql("SELECT 1 FROM zulip_incoming_events")
            assert (
                await service.db.sql(
                    "SELECT last_event_id FROM zulip_incoming_subscriptions WHERE external_account_uuid=%s",
                    (account["uuid"],),
                )
            )[0]["last_event_id"] == 0
            async with service.admission() as (connection, stage):
                await service.append(
                    connection,
                    account,
                    {"queue_id": "commit-failure"},
                    [{"id": 1, **event()}],
                    stage,
                )
            await drain_incoming(service)
        finally:
            await service.db.close()

    asyncio.run(run())
    assert len(api.get("/v1/messenger/messages/").json()) == 1


def test_duplicate_shared_event_does_not_rollback_useful_batch_events(incoming):
    api, db, account, http, url = incoming
    shared_message = event(identifier=201)
    linked, peer = peer_account(incoming)
    peer_data = peer[2]
    db.execute(
        zulip_incoming.SAVE_SUBSCRIPTION_SQL,
        (
            peer_data["uuid"],
            peer_data["project_id"],
            peer_data["provider_uuid"],
            peer_data["owner_user_uuid"],
            peer_data["external_account_id"],
            peer_data["settings"]["server_url"],
            "mixed-batch",
            0,
            90,
        ),
    )
    try:

        async def run():
            service = zulip_incoming.ZulipIncomingService(url)
            await service.db.open()
            service.operations = incoming_operations.Operations(service.db, http)
            try:
                async with service.admission() as (connection, stage):
                    await service.append(
                        connection,
                        account,
                        {"queue_id": "original-copy"},
                        [{"id": 1, **shared_message}],
                        stage,
                    )
                async with service.admission() as (connection, stage):
                    await service.append(
                        connection,
                        peer_data,
                        {"queue_id": "mixed-batch"},
                        [
                            {"id": 4, **shared_message},
                            {"id": 5, **event("Useful next message", 202)},
                        ],
                        stage,
                    )
                saved = await service.db.sql(
                    "SELECT payload FROM zulip_incoming_events"
                )
                assert (
                    len(saved) == 3
                    and sum(bool(row["payload"].get("_personal_only")) for row in saved)
                    == 1
                )
                assert len(service.registry.entries) == 2
                assert (
                    await service.db.sql(
                        "SELECT last_event_id FROM zulip_incoming_subscriptions WHERE queue_id='mixed-batch'"
                    )
                )[0]["last_event_id"] == 5
                await drain_incoming(service)
            finally:
                await service.db.close()

        asyncio.run(run())
        assert (
            db.execute(
                "SELECT count(*) FROM messenger_messages WHERE project_id=%s",
                (account["project_id"],),
            ).fetchone()[0]
            == 2
        )
        assert (
            len(
                api.get(
                    "/v1/messenger/messages/", user=peer_data["owner_user_uuid"]
                ).json()
            )
            == 2
        )
    finally:
        linked.delete()


def test_late_message_copies_after_delete_do_not_resurrect_it_after_cache_expiry(
    incoming,
):
    api, db, account, http, url = incoming
    apply(incoming, event(identifier=100))
    linked, peer = peer_account(incoming)

    async def run():
        service = zulip_incoming.ZulipIncomingService(url)
        await service.db.open()
        service.http = http
        service.operations = incoming_operations.Operations(service.db, http)

        async def admit(owner, identifier, payload):
            async with service.admission() as (connection, stage):
                await service.append(
                    connection,
                    owner,
                    {"queue_id": str(owner["uuid"])},
                    [{"id": identifier, **payload}],
                    stage,
                )
            await drain_incoming(service)

        try:
            await admit(account, 1, event(identifier=201))
            await admit(account, 2, {"type": "delete_message", "message_id": 201})
            assert not await service.db.sql(
                "SELECT 1 FROM messenger_messages WHERE project_id=%s AND provider_identity='201' AND deleted_at IS NULL",
                (account["project_id"],),
            )
            http.request.reset_mock()
            await admit(peer[2], 3, event(identifier=201))
            http.request.assert_not_called()
            clock = service.registry.clock
            service.registry.clock = lambda: clock() + 1801
            service.registry.clean()
            assert not service.registry.entries
            http.request.side_effect = incoming_operations.outgoing_operations.ApiError(
                404, {"msg": "Invalid message"}
            )
            await admit(peer[2], 4, event(identifier=201))
            http.request.assert_not_called()
            assert not await service.db.sql(
                "SELECT 1 FROM messenger_messages WHERE project_id=%s AND provider_identity='201' AND deleted_at IS NULL",
                (account["project_id"],),
            )
        finally:
            await service.db.close()

    try:
        asyncio.run(run())
    finally:
        linked.delete()


def test_personal_copy_can_recover_when_the_first_shared_account_is_disabled(incoming):
    api, db, account, http, url = incoming
    apply(incoming, event(identifier=100))
    linked, peer = peer_account(incoming)
    apply(
        peer,
        {
            "type": "subscription",
            "op": "add",
            "subscriptions": [{"stream_id": 42, "name": "Channel"}],
        },
    )

    async def run():
        service = zulip_incoming.ZulipIncomingService(url)
        await service.db.open()
        service.http = http
        service.operations = incoming_operations.Operations(service.db, http)
        try:
            async with service.admission() as (connection, stage):
                await service.append(
                    connection,
                    account,
                    {"queue_id": "disabled-shared"},
                    [{"id": 1, **event(identifier=201)}],
                    stage,
                )
            async with service.admission() as (connection, stage):
                await service.append(
                    connection,
                    peer[2],
                    {"queue_id": "valid-personal"},
                    [{"id": 1, **event(identifier=201)}],
                    stage,
                )
            db.execute(
                "UPDATE m_external_accounts_v2 SET disabled=true WHERE uuid=%s",
                (account["uuid"],),
            )
            http.request.return_value = {"message": event(identifier=201)["message"]}
            http.request.reset_mock()
            await drain_incoming(service)
            assert await service.db.sql(
                "SELECT 1 FROM messenger_messages WHERE project_id=%s AND provider_identity='201'",
                (account["project_id"],),
            )
            http.request.assert_awaited_once()
        finally:
            await service.db.close()

    try:
        asyncio.run(run())
    finally:
        db.execute(
            "UPDATE m_external_accounts_v2 SET disabled=false WHERE uuid=%s",
            (account["uuid"],),
        )
        linked.delete()


def test_registry_restores_unfinished_shared_work_and_personal_copies_after_restart(
    incoming,
):
    api, db, account, http, url = incoming
    linked, peer = peer_account(incoming)

    async def run():
        first = zulip_incoming.ZulipIncomingService(url)
        await first.db.open()
        try:
            for owner, queue, identifier in (
                (account, "restart-a", 1),
                (peer[2], "restart-b", 99),
            ):
                async with first.admission() as (connection, stage):
                    await first.append(
                        connection,
                        owner,
                        {"queue_id": queue},
                        [{"id": identifier, **event(identifier=201)}],
                        stage,
                    )
        finally:
            await first.db.close()
        restarted = zulip_incoming.ZulipIncomingService(url)
        await restarted.db.open()
        restarted.operations = incoming_operations.Operations(restarted.db, http)
        try:
            restarted.registry.restore(
                await restarted.db.sql(
                    "SELECT * FROM zulip_incoming_events WHERE processed_at IS NULL ORDER BY id"
                )
            )
            assert len(restarted.registry.entries) == 1
            shared = mock.AsyncMock(wraps=restarted.operations.message)
            restarted.operations.message = shared
            await drain_incoming(restarted)
            assert shared.await_count == 1
            assert all(
                entry.completed_at is not None
                for entry in restarted.registry.entries.values()
            )
            assert (
                len(
                    await restarted.db.sql(
                        "SELECT 1 FROM messenger_user_message_bindings WHERE project_id=%s",
                        (account["project_id"],),
                    )
                )
                == 2
            )
        finally:
            await restarted.db.close()

    try:
        asyncio.run(run())
    finally:
        linked.delete()


def test_bad_shared_payload_remains_durable_and_cannot_inject_registry_metadata(
    incoming,
):
    api, db, account, http, url = incoming

    async def run():
        service = zulip_incoming.ZulipIncomingService(url)
        await service.db.open()
        service.operations = incoming_operations.Operations(service.db, http)
        invalid = {"id": 1, **event(identifier=201)}
        del invalid["message"]["timestamp"]
        valid = {
            "id": 2,
            **event("Valid message", 202),
            "_personal_only": True,
            "_shared_key": {"entity": "other-provider"},
        }
        try:
            async with service.admission() as (connection, stage):
                await service.append(
                    connection,
                    account,
                    {"queue_id": "bad-shared"},
                    [invalid, valid],
                    stage,
                )
            assert len(await service.db.sql("SELECT 1 FROM zulip_incoming_events")) == 2
            await drain_incoming(service)
            failures = await service.db.sql(
                "SELECT payload FROM zulip_incoming_events WHERE error IS NOT NULL"
            )
            assert len(failures) == 1 and failures[0]["payload"]["message"]["id"] == 201
        finally:
            await service.db.close()

    asyncio.run(run())
    assert [
        row["payload"]["content"] for row in api.get("/v1/messenger/messages/").json()
    ] == ["Valid message"]


def test_shared_edit_keeps_personal_flags_and_admits_a_previously_unobserved_recipient(
    incoming,
):
    api, db, account, http, url = incoming
    apply(incoming, event(identifier=201))
    linked, peer = peer_account(incoming)
    apply(
        peer,
        {
            "type": "subscription",
            "op": "add",
            "subscriptions": [{"stream_id": 42, "name": "Channel"}],
        },
    )
    edited = event("Edited shared content", 201)["message"]
    edited["last_edit_timestamp"] = edited["timestamp"] + 10
    http.request.return_value = {"message": edited}
    http.request.reset_mock()

    async def run():
        service = zulip_incoming.ZulipIncomingService(url)
        await service.db.open()
        service.operations = incoming_operations.Operations(service.db, http)
        payload = {
            "type": "update_message",
            "message_id": 201,
            "message_ids": [201],
            "edit_timestamp": edited["last_edit_timestamp"],
            "orig_content": "Hello",
            "content": edited["content"],
        }
        try:
            for owner, queue, flags, identifier in (
                (account, "edit-a", ["read"], 1),
                (peer[2], "edit-b", ["starred"], 77),
            ):
                async with service.admission() as (connection, stage):
                    await service.append(
                        connection,
                        owner,
                        {"queue_id": queue},
                        [{"id": identifier, **payload, "flags": flags}],
                        stage,
                    )
            shared = mock.AsyncMock(wraps=service.operations.message)
            service.operations.message = shared
            await drain_incoming(service)
            assert shared.await_count == 1
            http.request.assert_awaited_once()
        finally:
            await service.db.close()

    try:
        asyncio.run(run())
        states = db.execute(
            "SELECT state.user_uuid,state.read,state.starred FROM messenger_api_user_messages_v1 state JOIN messenger_message_placements placement ON placement.uuid=state.uuid JOIN messenger_messages message ON message.uuid=placement.message_uuid WHERE message.project_id=%s AND message.provider_identity='201'",
            (account["project_id"],),
        ).fetchall()
        assert set(states) == {
            (account["owner_user_uuid"], True, False),
            (peer[2]["owner_user_uuid"], False, True),
        }
        assert (
            api.get("/v1/messenger/messages/", user=peer[2]["owner_user_uuid"]).json()[
                0
            ]["payload"]["content"]
            == "Edited shared content"
        )
    finally:
        linked.delete()


@pytest.mark.parametrize("enabled", [False, True])
def test_shared_incoming_database_benchmark(incoming, tmp_path, enabled):
    api, db, account, http, url = incoming
    apply(incoming, event(identifier=100))
    peers = [peer_account(incoming, identifier) for identifier in (8, 9, 10)]
    owners = [account, *[peer[1][2] for peer in peers]]
    for _linked, peer in peers:
        apply(
            peer,
            {
                "type": "subscription",
                "op": "add",
                "subscriptions": [{"stream_id": 42, "name": "Channel"}],
            },
        )
        apply(
            peer,
            {
                "type": "user_topic",
                "stream_id": 42,
                "topic_name": "General",
                "visibility_policy": 0,
            },
        )
    packets = [event("Shared database benchmark", 201 + index) for index in range(16)]

    async def run():
        service = zulip_incoming.ZulipIncomingService(url)
        await service.db.open()
        count = [0]
        original_sql, original_transaction = service.db.sql, service.db.transaction

        async def sql(*args, **kwargs):
            count[0] += 1
            return await original_sql(*args, **kwargs)

        class Connection:
            def __init__(self, connection):
                self.connection = connection

            async def execute(self, *args, **kwargs):
                count[0] += 1
                return await self.connection.execute(*args, **kwargs)

        @contextlib.asynccontextmanager
        async def transaction():
            async with original_transaction() as connection:
                yield Connection(connection)

        service.db.sql = sql
        service.db.transaction = transaction
        service.operations = incoming_operations.Operations(service.db, http)
        shared = mock.AsyncMock(wraps=service.operations.message)
        service.operations.message = shared
        started = time.monotonic()
        try:
            for owner_index, owner in enumerate(owners):
                values = [
                    {
                        "id": index + 100 * owner_index,
                        **packet,
                        "message": {
                            **packet["message"],
                            "flags": ["read"] if owner_index % 2 == 0 else ["starred"],
                        },
                    }
                    for index, packet in enumerate(packets, 1)
                ]
                if enabled:
                    async with service.admission() as (connection, stage):
                        await service.append(
                            connection,
                            owner,
                            {"queue_id": f"benchmark-{owner_index}"},
                            values,
                            stage,
                        )
                else:
                    async with service.db.transaction() as connection:
                        await service.append(
                            connection,
                            owner,
                            {"queue_id": f"benchmark-{owner_index}"},
                            values,
                        )
            for _ in range(100):
                ready = await service.db.sql(zulip_incoming.SELECT_EVENT_SQL, ([], 128))
                if not ready:
                    break
                for row in ready:
                    await service.process(row)
            assert not await service.db.sql(
                "SELECT 1 FROM zulip_incoming_events WHERE processed_at IS NULL"
            )
            elapsed = (time.monotonic() - started) * 1000
            total_sql = count[0]
            assert shared.await_count == (16 if enabled else 64)
            result = {
                "enabled": enabled,
                "accounts": 4,
                "shared_changes": 16,
                "account_copies": 64,
                "shared_handler_calls": shared.await_count,
                "sql_statements": total_sql,
                "elapsed_ms": elapsed,
                "measurement": "Real PostgreSQL statements in admission, dispatcher and handlers; one process, sequential consumer to make query counts deterministic; API polling excluded.",
            }
            target = pathlib.Path(
                os.environ.get("CASSI_ZULIP_BENCHMARK_OUTPUT", str(tmp_path))
            )
            (target / f"registry-db-benchmark-{enabled}.json").write_text(
                json.dumps(result, indent=2)
            )
        finally:
            await service.db.close()

    try:
        asyncio.run(run())
        assert (
            db.execute(
                "SELECT count(*) FROM messenger_messages WHERE project_id=%s AND provider_identity::integer BETWEEN 201 AND 216",
                (account["project_id"],),
            ).fetchone()[0]
            == 16
        )
        states = db.execute(
            "SELECT state.user_uuid,state.read,state.starred FROM messenger_api_user_messages_v1 state JOIN messenger_message_placements placement ON placement.uuid=state.uuid JOIN messenger_messages message ON message.uuid=placement.message_uuid WHERE message.project_id=%s AND message.provider_identity::integer BETWEEN 201 AND 216",
            (account["project_id"],),
        ).fetchall()
        assert len(states) == 64
        for index, owner in enumerate(owners):
            assert [
                row[1:] for row in states if row[0] == owner["owner_user_uuid"]
            ] == [(index % 2 == 0, index % 2 == 1)] * 16
    finally:
        for linked, _peer in peers:
            linked.delete()


def test_shared_retry_keeps_intention_and_accepts_the_senders_late_receipt(incoming):
    api, db, account, http, url = incoming
    apply(incoming, event(identifier=100))
    linked, peer = peer_account(incoming)
    apply(
        peer,
        {
            "type": "subscription",
            "op": "add",
            "subscriptions": [{"stream_id": 42, "name": "Channel"}],
        },
    )
    stream = api.get("/v1/messenger/streams/").json()[0]
    created = api.post(
        "/v1/messenger/messages/",
        json={
            "stream_uuid": stream["uuid"],
            "payload": {"kind": "markdown", "content": "Uncertain send"},
        },
    )
    assert created.status_code == 201, created.text
    canonical = db.execute(
        "SELECT message_uuid FROM messenger_message_placements WHERE uuid=%s",
        (created.json()["uuid"],),
    ).fetchone()[0]
    delivery = uuid.uuid4()
    db.execute(zulip_incoming.INCOMING_TRANSACTION_SQL)
    db.execute(
        """INSERT INTO bridge_zulip_v5_deliveries
        (uuid,project_id,message_uuid,stream_uuid,external_account_uuid,hostname,external_account_id,recipient,topic_name,sending)
        VALUES (%s,%s,%s,%s,%s,%s,'7','{}','General',true)""",
        (
            delivery,
            account["project_id"],
            canonical,
            stream["uuid"],
            account["uuid"],
            account["hostname"],
        ),
    )

    async def run():
        service = zulip_incoming.ZulipIncomingService(url, dependency_delay=0.001)
        await service.db.open()
        service.operations = incoming_operations.Operations(service.db, http)
        packet = {"id": 1, **event("Uncertain send", 201)}
        try:
            # A different recipient observes the provider echo before the sender.
            async with service.admission() as (connection, stage):
                await service.append(
                    connection, peer[2], {"queue_id": "receipt-peer"}, [packet], stage
                )
            first = (await service.db.sql(zulip_incoming.SELECT_EVENT_SQL, ([], 1)))[0]
            await service.process(first)
            pending = await service.db.sql(
                "SELECT attempts,processed_at FROM zulip_incoming_events WHERE id=%s",
                (first["id"],),
            )
            assert pending[0]["attempts"] == 1
            assert pending[0]["processed_at"] is None
            entry = next(iter(service.registry.entries.values()))
            assert entry.completed_at is None
            service.registry.clock = lambda: 1000000000
            service.registry.clean()
            assert entry.key in service.registry.entries
            async with service.admission() as (connection, stage):
                await service.append(
                    connection,
                    account,
                    {"queue_id": "receipt-sender"},
                    [{**packet, "local_message_id": str(canonical)}],
                    stage,
                )
            await drain_incoming(service)
            assert len(service.registry.entries) == 1
            assert entry.completed_at is not None
        finally:
            await service.db.close()

    try:
        asyncio.run(run())
        assert db.execute(
            "SELECT provider_identity FROM messenger_messages WHERE uuid=%s",
            (canonical,),
        ).fetchone() == ("201",)
        assert db.execute(
            "SELECT zulip_message_id FROM bridge_zulip_v5_deliveries WHERE uuid=%s",
            (delivery,),
        ).fetchone() == (201,)
        assert db.execute(
            "SELECT count(*) FROM messenger_messages WHERE project_id=%s",
            (account["project_id"],),
        ).fetchone() == (2,)
    finally:
        linked.delete()


@pytest.mark.parametrize("mention", ["@**peer|8**", "@**|8**"])
def test_shared_content_edits_refresh_each_recipients_mention_state(incoming, mention):
    api, db, account, http, url = incoming
    original = event(identifier=201)
    apply(incoming, original)
    linked, peer = peer_account(incoming)
    apply(peer, original)

    async def run():
        service = zulip_incoming.ZulipIncomingService(url)
        await service.db.open()
        service.operations = incoming_operations.Operations(service.db, http)
        try:
            for step, content in enumerate(
                (
                    f"Hello {mention}",
                    "Mention removed",
                ),
                1,
            ):
                message = {
                    **original["message"],
                    "content": content,
                    "last_edit_timestamp": original["message"]["timestamp"] + step,
                }
                http.request.return_value = {"message": message}
                for owner_index, owner in enumerate((account, peer[2])):
                    async with service.admission() as (connection, stage):
                        await service.append(
                            connection,
                            owner,
                            {"queue_id": f"mentions-{owner_index}"},
                            [
                                {
                                    "id": step,
                                    "type": "update_message",
                                    "message_id": 201,
                                    "edit_timestamp": message["last_edit_timestamp"],
                                    "content": content,
                                    "flags": ["starred"],
                                }
                            ],
                            stage,
                        )
                await drain_incoming(service)
                states = await service.db.sql(
                    "SELECT user_uuid,mentioned,starred FROM messenger_api_user_messages_v1 WHERE project_id=%s",
                    (account["project_id"],),
                )
                assert {row["user_uuid"]: row["mentioned"] for row in states} == {
                    account["owner_user_uuid"]: False,
                    peer[2]["owner_user_uuid"]: step == 1,
                }
                assert all(row["starred"] for row in states)
                frames = await service.db.sql(
                    "SELECT payload FROM m_workspace_visible_events WHERE project_id=%s AND user_uuid=%s AND payload->>'kind'='message.updated' ORDER BY epoch_version DESC LIMIT 1",
                    (account["project_id"], peer[2]["owner_user_uuid"]),
                )
                assert frames[0]["payload"]["mentioned"] == (step == 1)
        finally:
            await service.db.close()

    try:
        asyncio.run(run())
    finally:
        linked.delete()


def test_personal_copy_does_not_lock_an_unchanged_message_binding(incoming):
    _api, db, account, http, url = incoming
    value = event(identifier=201)
    apply(incoming, value)
    with psycopg.connect(url) as writer:
        writer.execute(
            "SELECT binding.uuid FROM messenger_user_message_bindings binding JOIN messenger_message_placements placement ON placement.uuid=binding.placement_uuid JOIN messenger_messages message ON message.uuid=placement.message_uuid WHERE message.project_id=%s AND message.provider_identity='201' AND binding.user_uuid=%s FOR UPDATE OF binding",
            (account["project_id"], account["owner_user_uuid"]),
        ).fetchall()

        async def run():
            database = zulip_outgoing.Database(url)
            await database.open()
            try:
                operations = incoming_operations.Operations(database, http)
                async with database.transaction() as connection:
                    await connection.execute("SET LOCAL statement_timeout='300ms'")
                    await connection.execute(zulip_incoming.INCOMING_TRANSACTION_SQL)
                    await operations.personal(connection, account, value)
            finally:
                await database.close()

        asyncio.run(run())


def test_registry_capacity_falls_back_to_durable_application_without_losing_events(
    incoming,
):
    api, db, account, http, url = incoming
    apply(incoming, event(identifier=100))

    async def run():
        service = zulip_incoming.ZulipIncomingService(url)
        await service.db.open()
        service.registry.limit = 1
        service.operations = incoming_operations.Operations(service.db, http)
        try:
            async with service.admission() as (connection, stage):
                await service.append(
                    connection,
                    account,
                    {"queue_id": "capacity-fallback"},
                    [{"id": i, **event(identifier=200 + i)} for i in (1, 2)],
                    stage,
                )
            saved = await service.db.sql(
                "SELECT payload FROM zulip_incoming_events ORDER BY id"
            )
            assert len(saved) == 2
            assert "_shared_key" in saved[0]["payload"]
            assert "_shared_key" not in saved[1]["payload"]
            await drain_incoming(service)
            assert len(service.registry.entries) == 1
            assert not await service.db.sql(
                "SELECT 1 FROM zulip_incoming_events WHERE processed_at IS NULL"
            )
        finally:
            await service.db.close()

    asyncio.run(run())
    assert {
        row["provider_identity"] for row in api.get("/v1/messenger/messages/").json()
    } == {"100", "201", "202"}


def test_initial_message_does_not_rewrite_a_peers_pending_topic_binding(incoming):
    api, db, account, http, url = incoming
    linked, peer = peer_account(incoming)
    subscription = {
        "type": "subscription",
        "op": "add",
        "subscriptions": [{"stream_id": 42, "name": "Channel"}],
    }
    try:
        apply(incoming, subscription)
        apply(peer, subscription)
        apply(incoming, event(identifier=301))
        own = api.get("/v1/messenger/messages/").json()[0]
        db.execute(
            "UPDATE messenger_user_topic_bindings SET provider_identity=NULL,status='new' "
            "WHERE project_id=%s AND topic_uuid=%s AND user_uuid=%s",
            (account["project_id"], own["topic_uuid"], linked.owner_user_uuid),
        )

        async def run():
            database = zulip_outgoing.Database(url)
            await database.open()
            operations = incoming_operations.Operations(database, http)
            try:
                prepared = await prepare_dependencies(
                    operations, database, account, event(identifier=302)
                )
                with psycopg.connect(url) as counter:
                    # A concurrent counter refresh owns the peer's existing row.
                    assert counter.execute(
                        "SELECT 1 FROM messenger_user_topic_bindings "
                        "WHERE project_id=%s AND topic_uuid=%s AND user_uuid=%s FOR UPDATE",
                        (
                            account["project_id"],
                            own["topic_uuid"],
                            linked.owner_user_uuid,
                        ),
                    ).fetchone()
                    async with database.transaction() as connection:
                        await connection.execute("SET LOCAL lock_timeout='200ms'")
                        await connection.execute(
                            zulip_incoming.INCOMING_TRANSACTION_SQL
                        )
                        await operations.apply(connection, account, prepared)
            finally:
                await database.close()

        asyncio.run(run())
        assert (
            len(api.get("/v1/messenger/messages/", user=linked.owner_user_uuid).json())
            == 2
        )
        # Its own provider packet can complete that personal identity later.
        apply(peer, event(identifier=302))
        assert db.execute(
            "SELECT provider_identity FROM messenger_user_topic_bindings "
            "WHERE project_id=%s AND topic_uuid=%s AND user_uuid=%s",
            (account["project_id"], own["topic_uuid"], linked.owner_user_uuid),
        ).fetchone() == ("42:General:8",)
    finally:
        linked.delete()


@pytest.mark.isolated_schema
def test_live_clients_receive_incoming_while_batched_counters_wait(
    incoming, monkeypatch
):
    import websockets

    api, db, account, _http, url = incoming
    apply(
        incoming,
        {
            "type": "subscription",
            "op": "add",
            "subscriptions": [{"stream_id": 42, "name": "Channel"}],
        },
    )
    apply(incoming, event("before slow counter", 301))
    drain()
    message = api.get("/v1/messenger/messages/").json()[0]
    outsider = uuid.uuid4()
    conftest.seed_workspace_user(db, outsider, f"cassi-outsider-{outsider}")
    entered, release = threading.Event(), threading.Event()
    execute = sessions.PgSQLSession.execute

    def slow(session, statement, values=()):
        if statement == counters.COUNT_TOPIC_SQL and not entered.is_set():
            entered.set()
            assert release.wait(10)
        return execute(session, statement, values)

    monkeypatch.setattr(sessions.PgSQLSession, "execute", slow)
    db.execute(
        "SELECT messenger_queue_counters(%s,%s,%s,%s)",
        (
            account["project_id"],
            account["owner_user_uuid"],
            message["stream_uuid"],
            message["topic_uuid"],
        ),
    )
    cfg.CONF.set_override("v2_projection_workers", 1, group=messenger_worker.DOMAIN)
    services = messenger_worker.build_worker_services()

    async def run():
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        server = websocket_service.MessengerEventsWebsocketServer(
            db_url=url,
            iam_engine_driver=mock.Mock(),
            heartbeat_interval=25,
            client_timeout=5,
            catchup_limit=500,
            send_queue_limit=32,
            poll_interval=0.02,
        )
        server._authenticator.authenticate = lambda token: (
            outsider if token == "other" else account["owner_user_uuid"],
            account["project_id"],
        )
        serving = asyncio.create_task(server.serve("127.0.0.1", port))

        async def receive_marker(client):
            while True:
                frame = json.loads(await client.recv())
                if (
                    frame.get("object_type") == "message"
                    and frame.get("action") == "created"
                    and frame["payload"]["payload"]["content"] == "during slow counter"
                ):
                    return frame

        try:
            async with contextlib.AsyncExitStack() as stack:
                clients = []
                for token in ("test", "test", "other"):
                    deadline = time.monotonic() + 5
                    while True:
                        try:
                            client = await stack.enter_async_context(
                                websockets.connect(
                                    f"ws://127.0.0.1:{port}/v1/events/ws",
                                    subprotocols=[
                                        "workspace.events.v1",
                                        f"bearer.{token}",
                                    ],
                                )
                            )
                            break
                        except ConnectionRefusedError:
                            assert time.monotonic() < deadline
                            await asyncio.sleep(0.01)
                    while json.loads(await client.recv()).get("type") != "ready":
                        pass
                    clients.append(client)
                assert await asyncio.to_thread(entered.wait, 5)
                started_at = time.monotonic()
                await asyncio.to_thread(
                    apply, incoming, event("during slow counter", 302)
                )
                frames = await asyncio.wait_for(
                    asyncio.gather(*(receive_marker(client) for client in clients[:2])),
                    2,
                )
                print(
                    json.dumps(
                        {
                            "websocket_during_blocked_count_ms": round(
                                (time.monotonic() - started_at) * 1000, 2
                            )
                        }
                    )
                )
                assert frames[0]["uuid"] == frames[1]["uuid"]
                assert not release.is_set()
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(receive_marker(clients[2]), 0.2)
        finally:
            release.set()
            server.stop()
            await serving

    try:
        with concurrent.futures.ThreadPoolExecutor(len(services)) as pool:
            workers = [pool.submit(service._loop) for service in services]
            try:
                asyncio.run(run())
            finally:
                release.set()
                for service in services:
                    service.stop()
                for worker in workers:
                    worker.result(10)
    finally:
        cfg.CONF.clear_override("v2_projection_workers", group=messenger_worker.DOMAIN)


@pytest.mark.parametrize("limit", [0, 2, 5])
def test_incoming_reaction_snapshots_omit_count_only_user_lists(incoming, limit):
    api, db, account, *_ = incoming
    apply(incoming, event())
    message = api.get("/v1/messenger/messages/").json()[0]
    canonical_uuid = db.execute(
        "SELECT message_uuid FROM messenger_message_placements "
        "WHERE project_id=%s AND uuid=%s",
        (account["project_id"], message["uuid"]),
    ).fetchone()[0]
    users = [uuid.uuid4() for _index in range(limit)]
    for user_uuid in users:
        conftest.seed_workspace_user(db, user_uuid, f"reactor-{user_uuid}")
        db.execute(
            "SELECT messenger_v2_register_project_user(%s, %s)",
            (account["project_id"], user_uuid),
        )
    for emoji_name, reactors in (
        ("grin", users),
        ("eyes", [account["owner_user_uuid"]]),
    ):
        for user_uuid in reactors:
            db.execute(
                "INSERT INTO messenger_message_reaction_facts "
                "(uuid, project_id, canonical_message_uuid, placement_uuid, "
                "user_uuid, emoji_name) VALUES (%s,%s,%s,%s,%s,%s)",
                (
                    uuid.uuid4(),
                    account["project_id"],
                    canonical_uuid,
                    message["uuid"],
                    user_uuid,
                    emoji_name,
                ),
            )
    reaction = {
        "type": "reaction",
        "op": "add",
        "message_id": 101,
        "user_id": 7,
        "emoji_name": "grin",
        "emoji_code": "1f601",
        "reaction_type": "unicode_emoji",
    }
    apply(incoming, reaction, reaction_user_limit=limit)
    expected_users = {"eyes": [str(account["owner_user_uuid"])]} if limit else {}
    stored = db.execute(
        "SELECT reactions, reaction_users FROM messenger_messages WHERE uuid=%s",
        (canonical_uuid,),
    ).fetchone()
    assert stored == ({"grin": limit + 1, "eyes": 1}, expected_users)
    response = api.get(f"/v1/messenger/messages/{message['uuid']}")
    assert response.status_code == 200, response.text
    assert response.json()["reaction_users"] == expected_users
    snapshot = next(
        row
        for row in reversed(client_events(incoming))
        if row["kind"] == "message.updated"
    )
    assert snapshot["reaction_users"] == expected_users

    apply(incoming, {**reaction, "op": "remove"}, reaction_user_limit=limit)
    if limit:
        expected_users["grin"] = sorted(str(user) for user in users)
    stored = db.execute(
        "SELECT reaction_users FROM messenger_messages WHERE uuid=%s",
        (canonical_uuid,),
    ).fetchone()[0]
    assert stored == expected_users


@pytest.mark.parametrize("concurrent_receipt", [False, True])
def test_late_send_echo_keeps_the_chosen_identity_and_imports_the_duplicate(
    incoming, concurrent_receipt
):
    api, db, account, _http, url = incoming
    apply(incoming, event())
    drain()
    stream = api.get("/v1/messenger/streams/").json()[0]
    response = api.post(
        "/v1/messenger/messages/",
        json={
            "stream_uuid": stream["uuid"],
            "payload": {"kind": "markdown", "content": "Retry marker"},
        },
    )
    assert response.status_code == 201, response.text
    canonical = db.execute(
        "SELECT message_uuid FROM messenger_message_placements WHERE uuid=%s",
        (uuid.UUID(response.json()["uuid"]),),
    ).fetchone()[0]
    delivery = uuid.uuid4()
    db.execute(zulip_incoming.INCOMING_TRANSACTION_SQL)
    db.execute(
        "INSERT INTO bridge_zulip_v5_deliveries(uuid,project_id,message_uuid,stream_uuid,external_account_uuid,hostname,external_account_id,recipient,topic_name,sending) VALUES(%s,%s,%s,%s,%s,%s,'7','{}','General',true)",
        (
            delivery,
            account["project_id"],
            canonical,
            uuid.UUID(stream["uuid"]),
            account["uuid"],
            account["hostname"],
        ),
    )
    db.execute(
        "UPDATE zulip_outgoing_intents SET status='done' WHERE project_id=%s",
        (account["project_id"],),
    )
    late = event("Retry marker", 203)
    late["local_message_id"] = str(canonical)

    def choose(connection):
        connection.execute(
            "UPDATE messenger_messages SET provider_identity='202',status='active' WHERE uuid=%s",
            (canonical,),
        )
        connection.execute(
            "UPDATE bridge_zulip_v5_deliveries SET zulip_message_id=202,sending=false WHERE uuid=%s",
            (delivery,),
        )

    if concurrent_receipt:
        with (
            psycopg.connect(url) as receipt,
            concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor,
        ):
            receipt.execute(
                "SELECT messenger_lock_message(%s,%s)",
                (account["project_id"], canonical),
            )
            blocker = receipt.info.backend_pid
            pending = executor.submit(apply, incoming, late)
            for _ in range(100):
                if db.execute(
                    "SELECT 1 FROM pg_stat_activity WHERE %s=ANY(pg_blocking_pids(pid))",
                    (blocker,),
                ).fetchone():
                    break
                time.sleep(0.02)
            else:
                receipt.rollback()
                pytest.fail("Incoming echo did not reach the canonical message lock")
            choose(receipt)
            receipt.commit()
            pending.result(timeout=10)
    else:
        choose(db)
        apply(incoming, late)
    assert db.execute(
        "SELECT provider_identity FROM messenger_messages WHERE uuid=%s", (canonical,)
    ).fetchone() == ("202",)
    assert db.execute(
        "SELECT zulip_message_id FROM bridge_zulip_v5_deliveries WHERE uuid=%s",
        (delivery,),
    ).fetchone() == (202,)
    duplicate = db.execute(
        "SELECT uuid FROM messenger_messages WHERE project_id=%s AND provider_identity='203'",
        (account["project_id"],),
    ).fetchone()
    assert duplicate and duplicate[0] != canonical
