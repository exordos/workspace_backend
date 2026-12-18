# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import concurrent.futures
import time
import uuid

import psycopg
import pytest
from restalchemy.common import contexts
from restalchemy.storage.sql import migrations

import workspace.tests.integration.test_messenger_v2 as test_messenger_v2
from workspace.messenger_api.api import v2_store
from workspace.tests.integration import conftest


@pytest.mark.isolated_schema
@pytest.mark.parametrize(
    ("direct", "stream_derived", "mode"),
    [(True, False, "mute"), (False, False, "mute"), (False, True, "unmute")],
    ids=["direct", "channel", "channel-stream-derived"],
)
def test_retirement_keeps_history_and_file_audience(
    http_server, direct, stream_derived, mode
):
    baseline = next(conftest.MIGRATIONS_DIR.glob("0319-*.py")).name
    with conftest.isolated_migration_database(baseline) as url:
        with psycopg.connect(url, autocommit=True) as db:
            project, owner, peer, provider, file_id, message, mail, calendar = (
                uuid.uuid4() for _ in range(8)
            )
            stream = conftest.seed_user_stream(db, project, owner, "History stream")
            topic = conftest.seed_stream_topic(
                db, project, stream, owner, "History", True
            )
            if direct:
                conftest.seed_user_stream_binding(db, project, stream, peer)
                shared = conftest.seed_stream_topic(
                    db, project, stream, owner, "Shared"
                )
            else:
                conftest.seed_workspace_user(db, peer, f"peer-{peer}")
                test_messenger_v2._register_project_user(db, project, peer)
            identity = "dm:42" if direct else "channel:42"
            db.execute(
                "INSERT INTO messenger_providers VALUES (%s, 'example.invalid')",
                (provider,),
            )
            db.execute(
                """INSERT INTO m_external_accounts_v2
                   (uuid,project_id,owner_user_uuid,provider,provider_uuid,settings)
                   VALUES (gen_random_uuid(),%s,%s,'zulip',%s,'{}'),
                          (%s,%s,%s,'caldav',NULL,'{}'),(%s,%s,%s,'imap_smtp',NULL,'{}')""",
                (
                    project,
                    owner,
                    provider,
                    calendar,
                    project,
                    owner,
                    mail,
                    project,
                    owner,
                ),
            )
            db.execute(
                "UPDATE m_workspace_users SET source='zulip' WHERE uuid=%s", (owner,)
            )
            db.execute(
                """UPDATE messenger_streams SET private=%s,direct_user_uuid=%s,
                   source_name='zulip',provider_uuid=%s,provider_identity=%s WHERE uuid=%s""",
                (direct, peer if direct else None, provider, identity, stream),
            )
            db.execute(
                """UPDATE messenger_topics SET source_name='zulip',provider_uuid=%s,
                   provider_identity=%s WHERE uuid=%s""",
                (provider, identity + ":", topic),
            )
            db.execute(
                """INSERT INTO m_workspace_files
                    (uuid,project_id,user_uuid,stream_uuid,name,content_type,size_bytes,hash,
                     storage_object_id,source_name,provider_uuid)
                   VALUES (%s,%s,%s,%s,'file','text/plain',4,'hash','object','zulip',%s)""",
                (file_id, project, owner, stream, provider),
            )
            db.execute(
                """INSERT INTO messenger_messages
                   (uuid,project_id,author_uuid,source_name,provider_uuid,provider_identity,status,content_uuid)
                   VALUES (%s,%s,%s,'zulip',%s,'101','error',
                       messenger_resolve_message_content('{"kind":"markdown","content":"History"}',NULL))""",
                (message, project, owner, provider),
            )
            placement = uuid.uuid5(
                message, stream if stream_derived else "zulip-placement"
            )
            db.execute(
                """INSERT INTO messenger_message_placements
                   (uuid,project_id,message_uuid,stream_uuid,topic_uuid) VALUES (%s,%s,%s,%s,%s)""",
                (placement, project, message, stream, topic),
            )
            db.execute(
                """INSERT INTO messenger_user_message_bindings (uuid,project_id,user_uuid,placement_uuid)
                   VALUES (gen_random_uuid(),%s,%s,%s)""",
                (project, owner, placement),
            )
            db.execute(
                """INSERT INTO messenger_user_message_stars
                   (project_id,user_uuid,placement_uuid,stream_uuid,topic_uuid) VALUES (%s,%s,%s,%s,%s)""",
                (project, owner, placement, stream, topic),
            )
            db.execute(
                """INSERT INTO messenger_message_reaction_facts
                   (uuid,project_id,canonical_message_uuid,placement_uuid,user_uuid,emoji_name,source_name,provider_uuid)
                   VALUES (gen_random_uuid(),%s,%s,%s,%s,'thumbs_up','zulip',%s)""",
                (project, message, placement, owner, provider),
            )
            db.execute(
                """INSERT INTO messenger_publication_outbox
                    (uuid,project_id,entity_uuid,kind,recipients,payload,recipient_payloads)
                   VALUES (gen_random_uuid(),%s,%s,'message.created',ARRAY[%s],
                    '{"source_name":"zulip","status":"error","payload":{"kind":"markdown","content":"History"}}',
                    jsonb_build_object(%s::text,'{"provider_uuid":null,"starred":true}'::jsonb))""",
                (project, placement, owner, owner),
            )
            # Old counters treated mute as mentions and unmute as all messages.
            # Seed one settled active unread that should now be passive.
            db.execute(
                "UPDATE messenger_stream_bindings SET notification_mode=%s WHERE stream_uuid=%s",
                ("all_messages" if mode == "mute" else "muted", stream),
            )
            flags = (project, owner, placement, stream, topic)
            db.execute(
                """INSERT INTO messenger_user_message_unreads
                   (project_id,user_uuid,placement_uuid,stream_uuid,topic_uuid)
                   VALUES (%s,%s,%s,%s,%s)""",
                flags,
            )
            if mode == "mute":
                db.execute(
                    """INSERT INTO messenger_user_message_mentions
                       (project_id,user_uuid,placement_uuid,stream_uuid,topic_uuid)
                       VALUES (%s,%s,%s,%s,%s)""",
                    flags,
                )
            db.execute(
                """UPDATE messenger_user_topic_bindings SET notification_mode=%s,
                   unread_count=1,active_unread_count=1 WHERE topic_uuid=%s""",
                (mode, topic),
            )
            db.execute(
                "DELETE FROM messenger_counter_updates WHERE topic_uuid=%s", (topic,)
            )
            if not direct:
                db.execute(
                    """UPDATE messenger_topics SET summary='Restricted preview',
                       summary_last_message_uuid=%s WHERE uuid=%s""",
                    (placement, topic),
                )
                db.execute(
                    """INSERT INTO m_workspace_topic_summary_jobs
                       (topic_uuid,project_id,status,boundary_message_uuid,effective_prompt,
                        prompt_fingerprint,claim_token)
                       VALUES (%s,%s,'running',%s,'summary','test',gen_random_uuid())""",
                    (topic, project, placement),
                )
                db.execute(
                    """INSERT INTO messenger_publication_outbox
                       (uuid,project_id,entity_uuid,kind,recipients,payload,recipient_payloads)
                       VALUES (gen_random_uuid(),%s,%s,'topic.updated',ARRAY[%s],
                       '{"summary":"Restricted preview","summary_last_message_uuid":"old"}',
                       jsonb_build_object(%s::text,'{"summary":"Restricted preview"}'::jsonb))""",
                    (project, topic, owner, owner),
                )
            history = """
                SELECT m.uuid,m.author_uuid,m.created_at,m.updated_at,m.content_updated_at,
                       m.content_revision,m.content_uuid,c.workspace_content,p.uuid,p.stream_uuid,
                       p.topic_uuid,b.user_uuid,b.uuid,s.placement_uuid,r.uuid,r.user_uuid,r.emoji_name
                FROM messenger_messages m
                JOIN messenger_message_contents c ON c.uuid=m.content_uuid
                JOIN messenger_message_placements p ON p.message_uuid=m.uuid
                JOIN messenger_user_message_bindings b ON b.placement_uuid=p.uuid
                JOIN messenger_user_message_stars s ON s.placement_uuid=p.uuid AND s.user_uuid=b.user_uuid
                JOIN messenger_message_reaction_facts r ON r.placement_uuid=p.uuid
                WHERE m.uuid=%s
            """
            audience = "SELECT viewer_user_uuid FROM m_workspace_visible_files_v1 WHERE uuid=%s"
            before = db.execute(history, (message,)).fetchall()
            assert len(before) == 1
            assert db.execute(audience, (file_id,)).fetchall() == [(owner,)]
            engine = migrations.MigrationEngine(str(conftest.MIGRATIONS_DIR))
            engine.apply_migration(engine.get_latest_migration())
            if not direct:
                queued = db.execute(
                    "SELECT payload,recipient_payloads FROM messenger_publication_outbox "
                    "WHERE entity_uuid=%s",
                    (topic,),
                ).fetchone()
                assert db.execute(
                    """SELECT boundary_message_uuid,claim_token
                       FROM m_workspace_topic_summary_jobs WHERE topic_uuid=%s""",
                    (topic,),
                ).fetchone() == (None, None)
                assert queued[0]["summary"] is None
                assert "summary" not in queued[1][str(owner)]
            assert db.execute(history, (message,)).fetchall() == before
            assert db.execute(
                "SELECT payload,recipient_payloads FROM messenger_publication_outbox WHERE entity_uuid=%s",
                (placement,),
            ).fetchone() == (
                {"payload": {"kind": "markdown", "content": "History"}},
                {str(owner): {"starred": True}},
            )
            assert db.execute(
                "SELECT publish_updates FROM messenger_counter_updates WHERE topic_uuid=%s",
                (topic,),
            ).fetchall() == [(False,)]
            assert db.execute(
                "SELECT owner_user_uuid FROM workspace_import_archive.accounts"
            ).fetchall() == [(owner,)]
            assert db.execute(audience, (file_id,)).fetchall() == [(owner,)]
            assert dict(
                db.execute(
                    "SELECT provider,uuid FROM m_external_accounts_v2"
                ).fetchall()
            ) == {"imap_smtp": mail, "caldav": calendar}
            assert db.execute(
                "SELECT source FROM m_workspace_users WHERE uuid=%s", (owner,)
            ).fetchone() == ("native",)
            assert (
                db.execute(
                    """SELECT column_name FROM information_schema.columns
                   WHERE table_schema='public' AND table_name IN
                       ('messenger_streams','messenger_topics','messenger_messages','m_workspace_files')
                   AND column_name IN ('source_name','provider_uuid','provider_identity','status')"""
                ).fetchall()
                == []
            )
            assert db.execute(
                "SELECT to_regclass('zulip_outgoing_intents')"
            ).fetchone() == (None,)
            api = conftest.ApiClient(http_server, owner, project)
            test_messenger_v2._drain()
            settings = api.get(test_messenger_v2.STREAM_TOPICS + topic).json()
            assert settings["notification_mode"] == mode
            assert settings["active_unread_count"] == 0
            assert settings["passive_unread_count"] == 1
            if direct:
                # The UI can open the stream from its catalog without POSTing it again.
                catalog = api.get(test_messenger_v2.STREAMS + stream)
                assert catalog.json()["default_topic_uuid"] == shared
                rejected = api.post(
                    test_messenger_v2.STREAM_TOPICS
                    + topic
                    + "/actions/set_default/invoke"
                )
                assert rejected.status_code == 400
            for collection, key in (
                ("streams", stream),
                ("stream_topics", topic),
                ("messages", placement),
            ):
                response = api.get(f"/v1/messenger/{collection}/{key}")
                assert response.status_code == 200, response.text
                assert not {
                    "source_name",
                    "provider_identity",
                    "provider_uuid",
                    "status",
                }.intersection(response.json())
            assert response.json()["payload"]["content"] == "History"
            assert response.json()["starred"] is True
            denied = api.get(f"/v1/messenger/messages/{placement}", user=peer)
            assert denied.status_code == 404, denied.text
            sent = api.post(
                "/v1/messenger/messages/",
                json={
                    "stream_uuid": stream,
                    "topic_uuid": topic,
                    "payload": {"kind": "markdown", "content": "After migration"},
                },
            )
            assert sent.status_code == 201, sent.text
            test_messenger_v2._drain()
            assert db.execute(
                "SELECT user_uuid FROM messenger_user_message_bindings WHERE placement_uuid=%s",
                (sent.json()["uuid"],),
            ).fetchall() == [(owner,)]
            if not direct:
                # A later member gets normal channel history, but the explicit
                # audience of previously imported messages must stay closed.
                added = api.post(
                    f"/v1/messenger/streams/{stream}/actions/add_users/invoke",
                    json={"member": [str(peer)]},
                )
                assert added.status_code == 200, added.text
                test_messenger_v2._drain()
                assert (
                    api.get(
                        f"/v1/messenger/messages/{placement}", user=peer
                    ).status_code
                    == 404
                )
                recent = api.get(
                    f"/v1/messenger/messages/{sent.json()['uuid']}", user=peer
                )
                assert recent.status_code == 200, recent.text
                # Summaries are shared by all topic members, including late joiners.
                visible = api.get(test_messenger_v2.STREAM_TOPICS + topic, user=peer)
                assert visible.status_code == 200, visible.text
                assert visible.json()["summary"] is None
                assert visible.json()["summary_last_message_uuid"] is None
                assert db.execute(
                    "SELECT uuid FROM messenger_topic_messages_v1 WHERE topic_uuid=%s",
                    (topic,),
                ).fetchall() == [(uuid.UUID(sent.json()["uuid"]),)]
            db.execute(
                """UPDATE messenger_messages SET content_uuid=messenger_resolve_message_content(
                   '{"kind":"markdown","content":"Edited"}',NULL) WHERE uuid=%s""",
                (message,),
            )
            assert db.execute(
                "SELECT content_revision FROM messenger_messages WHERE uuid=%s",
                (message,),
            ).fetchone() == (2,)


@pytest.mark.isolated_schema
@pytest.mark.parametrize(
    "case", ["inactive", "deleted-default", "one-sided-default", "only-private-history"]
)
def test_reopen_migrated_direct_chat(http_server, case):
    baseline = next(conftest.MIGRATIONS_DIR.glob("0319-*.py")).name
    with conftest.isolated_migration_database(baseline) as url:
        with psycopg.connect(url, autocommit=True) as db:
            project, owner, peer, provider = (uuid.uuid4() for _ in range(4))
            stream = conftest.seed_user_stream(db, project, owner, "Direct")
            history = conftest.seed_stream_topic(db, project, stream, owner, "History")
            conftest.seed_user_stream_binding(db, project, stream, peer, role="owner")
            if case == "only-private-history":
                db.execute(
                    "UPDATE messenger_streams SET default_topic_uuid=%s WHERE uuid=%s",
                    (history, stream),
                )
            else:
                shared = conftest.seed_stream_topic(
                    db, project, stream, owner, "Shared", True
                )
            db.execute(
                "INSERT INTO messenger_providers VALUES (%s, 'example.invalid')",
                (provider,),
            )
            db.execute(
                """UPDATE messenger_streams SET private=true,direct_user_uuid=%s,
                   source_name='zulip',provider_uuid=%s,provider_identity='dm:42'
                   WHERE uuid=%s""",
                (peer, provider, stream),
            )
            db.execute(
                """UPDATE messenger_topics SET source_name='zulip',provider_uuid=%s,
                   provider_identity='dm:42:' WHERE uuid=%s""",
                (provider, history),
            )
            if case == "inactive":
                db.execute(
                    "UPDATE messenger_stream_bindings SET active=false WHERE stream_uuid=%s",
                    (stream,),
                )
                db.execute(
                    "DELETE FROM messenger_user_topic_bindings WHERE user_uuid=%s",
                    (peer,),
                )
            engine = migrations.MigrationEngine(str(conftest.MIGRATIONS_DIR))
            engine.apply_migration(engine.get_latest_migration())
            # A membership change can also invalidate an old default after migration.
            if case == "one-sided-default":
                db.execute(
                    "UPDATE messenger_streams SET default_topic_uuid=%s WHERE uuid=%s",
                    (history, stream),
                )
            caller, other = (
                (owner, peer) if case == "one-sided-default" else (peer, owner)
            )
            api = conftest.ApiClient(http_server, caller, project)
            if case == "only-private-history":
                catalog = api.get(test_messenger_v2.STREAMS + stream)
                created = catalog.json()["default_topic_uuid"]
                assert created and created != history
                assert (
                    api.get(test_messenger_v2.STREAM_TOPICS + created).status_code
                    == 200
                )
            if case == "deleted-default":
                deleted = api.delete(test_messenger_v2.STREAM_TOPICS + shared)
                assert deleted.status_code == 204, deleted.text

            body = {"name": "Direct", "direct_user_uuid": str(other)}
            response = api.post(test_messenger_v2.STREAMS, json=body)
            assert response.status_code == 201, response.text
            assert response.json()["uuid"] == stream
            default = response.json().get("default_topic_uuid")
            if case == "inactive":
                assert default == shared
                assert db.execute(
                    "SELECT user_uuid FROM messenger_stream_bindings WHERE stream_uuid=%s AND active",
                    (stream,),
                ).fetchall() == [(peer,)]
            elif case == "deleted-default":
                assert default and default not in (shared, history)
            reopened = api.post(test_messenger_v2.STREAMS, json=body)
            assert reopened.json()["default_topic_uuid"] == default
            sent = api.post(
                test_messenger_v2.MESSAGES,
                json={
                    "stream_uuid": stream,
                    "payload": {"kind": "markdown", "content": "Reopened"},
                },
            )
            assert sent.status_code == 201, sent.text
            assert sent.json()["topic_uuid"] == default
            test_messenger_v2._drain()
            if case != "inactive":
                received = api.get(
                    test_messenger_v2.MESSAGES + sent.json()["uuid"], user=other
                )
                assert received.status_code == 200, received.text
            if case == "one-sided-default":
                assert default == shared
            assert (
                api.get(
                    test_messenger_v2.STREAM_TOPICS + history, user=peer
                ).status_code
                == 404
            )


@pytest.mark.parametrize("first", ["set_default", "reopen"])
def test_direct_default_change_racing_reopen(http_server, db, first):
    project, owner, peer = (uuid.uuid4() for _ in range(3))
    # A migrated chat can have a different UUID from its deterministic pair key.
    stream = conftest.seed_user_stream(db, project, owner, "Direct")
    history = conftest.seed_stream_topic(db, project, stream, owner, "History")
    conftest.seed_user_stream_binding(db, project, stream, peer, role="owner")
    shared = conftest.seed_stream_topic(db, project, stream, owner, "Shared", True)
    db.execute(
        "UPDATE messenger_streams SET private=true,direct_user_uuid=%s WHERE uuid=%s",
        (peer, stream),
    )
    db.execute(
        "UPDATE messenger_topics SET restricted_history=true WHERE uuid=%s", (history,)
    )
    db.execute(
        "UPDATE messenger_stream_bindings SET active=false WHERE stream_uuid=%s AND user_uuid=%s",
        (stream, peer),
    )
    api = conftest.ApiClient(http_server, peer, project)
    body = {"name": "Direct", "direct_user_uuid": str(owner)}
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        with contexts.Context().session_manager() as session:
            if first == "set_default":
                store = v2_store.MessengerV2Store(project, owner)
                store.perform_action("stream_topics", history, "set_default", {})
                pending = pool.submit(api.post, test_messenger_v2.STREAMS, json=body)
            else:
                store = v2_store.MessengerV2Store(project, peer)
                store.create_resource("streams", body)
                pending = pool.submit(
                    api.post,
                    test_messenger_v2.STREAM_TOPICS
                    + history
                    + "/actions/set_default/invoke",
                    user=owner,
                )
            # Commit only once the concurrent request has finished or is waiting on us.
            pid = session.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"]
            deadline = time.monotonic() + 5
            while not pending.done():
                if db.execute(
                    """SELECT EXISTS (
                        SELECT FROM pg_stat_activity WHERE datname=current_database()
                        AND %s=ANY(pg_blocking_pids(pid))
                    )""",
                    (pid,),
                ).fetchone()[0]:
                    break
                assert time.monotonic() < deadline
                time.sleep(0.01)
        response = pending.result()
    if first == "set_default":
        assert response.status_code == 201, response.text
        assert response.json()["uuid"] == stream
    else:
        assert response.status_code == 400, response.text
    assert api.get(test_messenger_v2.STREAM_TOPICS + history).status_code == 404
    sent = api.post(
        test_messenger_v2.MESSAGES,
        user=owner,
        json={
            "stream_uuid": stream,
            "payload": {"kind": "markdown", "content": "Hello"},
        },
    )
    assert sent.status_code == 201, sent.text
    test_messenger_v2._drain()
    assert api.get(test_messenger_v2.MESSAGES + sent.json()["uuid"]).status_code == 200
    assert (
        api.get(test_messenger_v2.STREAMS + stream).json()["default_topic_uuid"]
        == shared
    )


@pytest.mark.parametrize("kind", ["channel", "encrypted", "direct"])
def test_android_stream_creation_discards_native_source(api, db, kind):
    peer = None
    if kind == "direct":
        peer = uuid.uuid4()
        conftest.seed_workspace_user(db, peer, f"peer-{peer}")
        test_messenger_v2._register_project_user(db, api.project_id, peer)

    # Android 1.4.8 uses the same request for all three conversations.
    body = {
        "name": "CASSI contract",
        "description": "",
        "direct_user_uuid": str(peer) if peer else None,
        "source_name": "native",
        "encryption": kind == "encrypted",
    }
    if kind == "encrypted":
        body.update(
            uuid=str(uuid.uuid4()), current_encryption_key_uuid=str(uuid.uuid4())
        )

    response = api.post(test_messenger_v2.STREAMS, json=body)
    assert response.status_code == 201, response.text
    stream = response.json()
    assert stream["private"] is (kind == "direct")
    assert stream.get("direct_user_uuid") == body["direct_user_uuid"]
    assert stream["encryption"] == body["encryption"]
    if kind == "encrypted":
        assert stream["uuid"] == body["uuid"]
        assert (
            stream["current_encryption_key_uuid"] == body["current_encryption_key_uuid"]
        )

    test_messenger_v2._drain()
    saved = api.get(test_messenger_v2.STREAMS + stream["uuid"])
    assert saved.status_code == 200, saved.text
    events = api.get(test_messenger_v2.EVENTS)
    assert events.status_code == 200, events.text
    created = next(
        event["payload"]
        for event in events.json()
        if event["payload"]["kind"] == "stream.created"
        and event["payload"]["uuid"] == stream["uuid"]
    )
    for result in (stream, saved.json(), created):
        assert "source_name" not in result


@pytest.mark.parametrize(
    "extra",
    [
        {"source_name": "zulip"},
        {"source_name": "native", "provider_identity": "dm:42"},
        {"source_name": "native", "encryption": True},
    ],
)
def test_android_stream_exception_preserves_validation(api, extra):
    response = api.post(test_messenger_v2.STREAMS, json={"name": "Rejected", **extra})
    assert response.status_code == 400, response.text
