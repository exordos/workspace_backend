# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").
import base64
import json
import uuid as sys_uuid
from unittest import mock

import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric import x25519
from oslo_config import cfg
from restalchemy.common import contexts

import workspace.messenger_api.push_events as push_events
import workspace.tests.integration.test_key_announcements as test_key_announcements
import workspace.tests.integration.test_messenger_v2 as test_messenger_v2
from workspace.common import mobile_push_opts
from workspace.messenger_api import push_notifications
from workspace.messenger_api.api import store as api_store
from workspace.messenger_api.api import store_factory
from workspace.services import push_notifications as push_handler
from workspace.tests.integration import conftest


def prepare_deliveries():
    push_handler.TopicPushHandler()._iteration()


def _run_sender(client):
    prepare_deliveries()
    sender = push_events.WorkspacePushSender()
    sender._notification_client = client
    sender._iteration()
    return sender


@pytest.fixture(autouse=True)
def configured_push(_database):
    for name, value in {
        "organization_uuid": str(sys_uuid.uuid4()),
        "notification_endpoint": "http://notification.invalid",
        "notification_token": "synthetic-notification-token",
    }.items():
        cfg.CONF.set_override(name, value, group=mobile_push_opts.DOMAIN)
    api_store.configure_store_factory(store_factory.build_store_factory())
    with contexts.Context().session_manager() as session:
        session.execute(
            "DELETE FROM gcl_sdk_events WHERE event_data->>'kind' IN ('WorkspacePush','WorkspaceTopicSignal'); DELETE FROM messenger_counter_updates",
            (),
        )
    yield
    for name in (
        "organization_uuid",
        "notification_endpoint",
        "notification_token",
    ):
        cfg.CONF.clear_override(name, group=mobile_push_opts.DOMAIN)


def prepared_message(api, workspace_api, db, *, prepare_push=True):
    stream = test_key_announcements._create_stream(api)
    peer = test_key_announcements._add_member(api, db, stream["uuid"])
    workspace_api.project_id = api.project_id
    device_uuid = sys_uuid.uuid4()
    key = x25519.X25519PrivateKey.generate()
    registered = workspace_api.put(
        f"/v1/push_devices/{device_uuid}",
        user=peer,
        json={
            "transport": "fcm",
            "platform": "android",
            "registration_token": "old-token",
            "encryption": {
                "kind": "HPKE",
                "algorithm": "HPKE-v1-BASE-X25519-HKDF-SHA256-AES-256-GCM",
                "key_uuid": str(sys_uuid.uuid4()),
                "public_key": base64.urlsafe_b64encode(
                    key.public_key().public_bytes_raw()
                )
                .rstrip(b"=")
                .decode(),
            },
        },
    )
    assert registered.status_code == 201, registered.text
    response = api.post(
        "/v1/messenger/messages/",
        json={
            "stream_uuid": stream["uuid"],
            "payload": {"kind": "markdown", "content": "private push preview"},
        },
    )
    assert response.status_code == 201, response.text
    test_messenger_v2._drain()
    if prepare_push:
        prepare_deliveries()
    return stream, peer, device_uuid, response.json()


@pytest.mark.parametrize("change", ["registration", "cancellation"])
def test_slow_notification_does_not_hold_device_or_outbox_locks(
    api,
    workspace_api,
    db,
    change,
):
    _, peer, device_uuid, message = prepared_message(api, workspace_api, db)
    callback_completed = []

    def notification_result(*args):
        if not callback_completed:
            if change == "registration":
                with psycopg.connect(conftest.TEST_DB_URL, autocommit=True) as writer:
                    writer.execute("SET statement_timeout='300ms'")
                    writer.execute(
                        "UPDATE m_workspace_push_devices SET registration_token='rotated-during-send' WHERE uuid=%s",
                        (device_uuid,),
                    )
            else:
                response = api.post(
                    f"/v1/messenger/messages/{message['uuid']}/actions/read/invoke",
                    user=peer,
                )
                assert response.status_code == 200, response.text
                test_messenger_v2._drain()
            callback_completed.append(True)
        return {"status": "ACTIVE"}

    client = mock.Mock()
    client.get_event.side_effect = notification_result
    _run_sender(client)
    assert callback_completed == [True]
    if change == "registration":
        assert db.execute(
            "SELECT registration_token FROM m_workspace_push_devices WHERE uuid=%s",
            (device_uuid,),
        ).fetchone() == ("rotated-during-send",)
    else:
        assert db.execute(
            "SELECT count(*) FROM gcl_sdk_events WHERE event_data->>'kind'='WorkspaceTopicSignal'"
        ).fetchone() == (2,)


def test_retry_uses_same_event_and_inactive_response_cannot_remove_new_token(
    api, workspace_api, db
):
    _, peer, device_uuid, _ = prepared_message(api, workspace_api, db)
    db.execute(
        "UPDATE m_workspace_push_devices SET registration_token='new-token' WHERE uuid=%s",
        (device_uuid,),
    )
    client = mock.Mock()
    client.get_event.return_value = {
        "status": "ERROR",
        "errors": [
            {"code": "registration_token_inactive", "device_uuid": str(device_uuid)}
        ],
    }
    _run_sender(client)
    assert (
        db.execute(
            "SELECT registration_token FROM m_workspace_push_devices WHERE uuid=%s",
            (device_uuid,),
        ).fetchone()[0]
        == "new-token"
    )
    assert db.execute(
        "SELECT status IN ('ACTIVE','ERROR') FROM gcl_sdk_events WHERE event_data->>'kind'='WorkspacePush' AND event_data->'body'->'exchange'->>'user_uuid'=%s::text",
        (peer,),
    ).fetchone()[0]


@pytest.mark.parametrize("refresh", [None, "token", "key"])
def test_inactive_response_preserves_registration_rotated_during_handoff(
    api, workspace_api, db, refresh
):
    _, peer, device_uuid, _ = prepared_message(api, workspace_api, db)
    encryption = db.execute(
        "SELECT encryption FROM m_workspace_push_devices WHERE uuid=%s", (device_uuid,)
    ).fetchone()[0]
    token = "new-token" if refresh == "token" else "old-token"
    if refresh == "key":
        key = x25519.X25519PrivateKey.generate()
        encryption = dict(
            encryption,
            key_uuid=str(sys_uuid.uuid4()),
            public_key=base64.urlsafe_b64encode(key.public_key().public_bytes_raw())
            .rstrip(b"=")
            .decode(),
        )

    def inactive_response(*args):
        if refresh:
            response = workspace_api.put(
                f"/v1/push_devices/{device_uuid}",
                user=peer,
                json={
                    "platform": "android",
                    "transport": "fcm",
                    "registration_token": token,
                    "encryption": encryption,
                },
            )
            assert response.status_code == 200, response.text
        return {
            "status": "ERROR",
            "errors": [
                {"code": "registration_token_inactive", "device_uuid": str(device_uuid)}
            ],
        }

    client = mock.Mock()
    client.get_event.side_effect = inactive_response
    _run_sender(client)
    current = db.execute(
        "SELECT registration_token, encryption FROM m_workspace_push_devices WHERE uuid=%s",
        (device_uuid,),
    ).fetchone()
    assert current == (token, encryption) if refresh else current is None
    assert db.execute(
        "SELECT status IN ('ACTIVE','ERROR') FROM gcl_sdk_events WHERE event_data->>'kind'='WorkspacePush' AND event_data->'body'->'exchange'->>'user_uuid'=%s::text",
        (peer,),
    ).fetchone()[0]


def test_transient_delivery_error_keeps_outbox_retrying(api, workspace_api, db):
    _, peer, _, _ = prepared_message(api, workspace_api, db)
    client = mock.Mock()
    client.get_event.return_value = {
        "status": "ERROR",
        "errors": [{"code": "fcm_http_503", "permanent": False}],
    }
    _run_sender(client)
    assert not db.execute(
        "SELECT status IN ('ACTIVE','ERROR') FROM gcl_sdk_events WHERE event_data->>'kind'='WorkspacePush' AND event_data->'body'->'exchange'->>'user_uuid'=%s::text",
        (peer,),
    ).fetchone()[0]


def test_low_order_registration_key_is_rejected_and_legacy_bad_key_cannot_block_chat(
    api, workspace_api, db
):
    stream, peer, good_device, _ = prepared_message(api, workspace_api, db)
    bad_device = sys_uuid.uuid4()
    invalid_key = base64.urlsafe_b64encode(bytes(32)).rstrip(b"=").decode()
    payload = {
        "transport": "fcm",
        "platform": "android",
        "registration_token": "invalid-key-token",
        "encryption": {
            "kind": "HPKE",
            "algorithm": "HPKE-v1-BASE-X25519-HKDF-SHA256-AES-256-GCM",
            "key_uuid": str(sys_uuid.uuid4()),
            "public_key": invalid_key,
        },
    }
    rejected = workspace_api.put(
        f"/v1/push_devices/{bad_device}", user=peer, json=payload
    )
    assert rejected.status_code == 400, rejected.text
    # Previous servers accepted length-correct low-order keys. Exercise that real stored case.
    db.execute(
        """INSERT INTO m_workspace_push_devices (uuid, project_id, user_uuid, transport, platform, registration_token, encryption)
        VALUES (%s, %s, %s, 'fcm', 'android', 'invalid-key-token', %s::jsonb)""",
        (bad_device, api.project_id, peer, json.dumps(payload["encryption"])),
    )
    created = api.post(
        "/v1/messenger/messages/",
        json={
            "stream_uuid": stream["uuid"],
            "payload": {"kind": "markdown", "content": "Still reaches the chat"},
        },
    )
    assert created.status_code == 201, created.text
    test_messenger_v2._drain()
    message_uuid = created.json()["uuid"]
    result = api.get(f"/v1/messenger/messages/{message_uuid}", user=peer)
    assert result.status_code == 200, result.text
    client = mock.Mock()
    client.get_event.return_value = {"status": "IN_PROGRESS"}
    _run_sender(client)
    assert client.send_event.call_count == 2
    assert all(
        call.args[0].event_data.body["event_params"]["device_uuid"] == str(good_device)
        for call in client.send_event.call_args_list
    )
    assert db.execute(
        "SELECT count(*) FROM gcl_sdk_events WHERE event_data->'body'->'event_params'->>'device_uuid'=%s",
        (str(bad_device),),
    ).fetchone() == (0,)


@pytest.mark.parametrize("retirement", ["delete", "token", "key"])
def test_retired_device_snapshot_is_not_submitted_to_notification(
    api, workspace_api, db, retirement
):
    _, peer, device_uuid, _ = prepared_message(api, workspace_api, db)
    if retirement == "delete":
        response = workspace_api.delete(f"/v1/push_devices/{device_uuid}", user=peer)
        assert response.status_code == 204, response.text
    elif retirement == "token":
        db.execute(
            "UPDATE m_workspace_push_devices SET registration_token='replacement-token' WHERE uuid=%s",
            (device_uuid,),
        )
    else:
        db.execute(
            "UPDATE m_workspace_push_devices SET encryption=jsonb_set(encryption, '{key_uuid}', %s::jsonb) WHERE uuid=%s",
            (json.dumps(str(sys_uuid.uuid4())), device_uuid),
        )
    client = mock.Mock()
    client.get_event.return_value = {"status": "ACTIVE"}
    _run_sender(client)
    client.get_event.assert_not_called()
    client.send_event.assert_not_called()
    row = db.execute(
        "SELECT status IN ('ACTIVE','ERROR'), event_data->'body'->'event_params'->>'payload' FROM gcl_sdk_events WHERE event_data->>'kind'='WorkspacePush' AND event_data->'body'->'exchange'->>'user_uuid'=%s::text",
        (peer,),
    ).fetchone()
    assert row == (True, "")


def test_retiring_one_device_keeps_the_other_encrypted_delivery(api, workspace_api, db):
    stream, peer, retired, _ = prepared_message(api, workspace_api, db)
    encryption = db.execute(
        "SELECT encryption FROM m_workspace_push_devices WHERE uuid=%s", (retired,)
    ).fetchone()[0]
    surviving = sys_uuid.uuid4()
    registered = workspace_api.put(
        f"/v1/push_devices/{surviving}",
        user=peer,
        json={
            "transport": "fcm",
            "platform": "android",
            "registration_token": "surviving-token",
            "encryption": encryption,
        },
    )
    assert registered.status_code == 201, registered.text
    created = api.post(
        "/v1/messenger/messages/",
        json={
            "stream_uuid": stream["uuid"],
            "payload": {"kind": "markdown", "content": "Two-device delivery"},
        },
    )
    assert created.status_code == 201, created.text
    test_messenger_v2._drain()
    prepare_deliveries()
    snapshot = db.execute(
        "SELECT event_data->'body' FROM gcl_sdk_events WHERE event_data->'body'->'event_params'->>'device_uuid'=%s",
        (str(surviving),),
    ).fetchone()[0]
    removed = workspace_api.delete(f"/v1/push_devices/{retired}", user=peer)
    assert removed.status_code == 204, removed.text
    client = mock.Mock()
    client.get_event.return_value = {"status": "IN_PROGRESS"}
    _run_sender(client)
    client.send_event.assert_called_once()
    submitted = client.send_event.call_args.args[0].event_data.body
    assert submitted["uuid"] == snapshot["uuid"]
    assert submitted["event_params"]["device_uuid"] == str(surviving)
    assert (
        json.loads(submitted["event_params"]["payload"])["content"]["kind"]
        == "encrypted"
    )


@pytest.mark.parametrize("route", ["disabled", "enabled", "disabled_after_queue"])
def test_separate_ios_route_keeps_existing_recipients(api, workspace_api, db, route):
    domain = mobile_push_opts.DOMAIN
    cfg.CONF.set_override("apns_enabled", True, group=domain)
    cfg.CONF.set_override("apns_ios_app_enabled", route != "disabled", group=domain)
    try:
        _, peer, android, message = prepared_message(
            api, workspace_api, db, prepare_push=False
        )
        encryption = db.execute(
            "SELECT encryption FROM m_workspace_push_devices WHERE uuid=%s", (android,)
        ).fetchone()[0]
        old, new = sys_uuid.uuid4(), sys_uuid.uuid4()
        registration = {
            "platform": "ios",
            "transport": "apns_sandbox",
            "registration_token": "01" * 32,
            "encryption": encryption,
        }
        for device in (old, new):
            if device == new:
                registration.update(
                    app_id="com.exordos.workspace.desktop", registration_token="02" * 32
                )
            result = workspace_api.put(
                f"/v1/push_devices/{device}", user=peer, json=registration
            )
            assert result.status_code == 201
        prepare_deliveries()
        if route == "disabled_after_queue":
            cfg.CONF.set_override("apns_ios_app_enabled", False, group=domain)
        client = mock.Mock()
        client.get_event.return_value = client.get_apns_event.return_value = {
            "status": "ACTIVE"
        }
        _run_sender(client)
        expected = {
            str(android): push_notifications.TOPIC_UPDATE,
            str(old): push_notifications.APNS_TOPIC_UPDATE,
        }
        if route == "enabled":
            expected[str(new)] = push_notifications.APNS_IOS_TOPIC_UPDATE
        assert client.send_event.call_count == len(expected)
        for call in client.send_event.call_args_list:
            body = call.args[0].event_data.body
            params = body["event_params"]
            kind = expected.pop(params["device_uuid"])
            assert (
                body["event_type"]
                == f"/v1/event_types/{push_notifications.EVENT_TYPES[kind]}"
            )
            assert params["message_uuid"] == message["uuid"]
            assert body["exchange"]["user_uuid"] == str(peer)
        assert not expected
    finally:
        cfg.CONF.clear_override("apns_enabled", group=domain)
        cfg.CONF.clear_override("apns_ios_app_enabled", group=domain)


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "refresh_before_send",
        "refresh_in_flight",
        "rotate_public_key",
        "new_app",
        "switch_app",
    ],
)
def test_apns_fanout_and_inactive_registration_feedback(api, workspace_api, db, change):
    cfg.CONF.set_override("apns_enabled", True, group=mobile_push_opts.DOMAIN)
    cfg.CONF.set_override("apns_ios_app_enabled", True, group=mobile_push_opts.DOMAIN)
    cfg.CONF.set_override(
        "apns_notification_token", "synthetic-apns-iam", group=mobile_push_opts.DOMAIN
    )
    try:
        _, peer, android, message = prepared_message(
            api, workspace_api, db, prepare_push=False
        )
        encryption = db.execute(
            "SELECT encryption FROM m_workspace_push_devices WHERE uuid=%s", (android,)
        ).fetchone()[0]
        iphone = sys_uuid.uuid4()
        registration = {
            "transport": "apns_sandbox",
            "platform": "ios",
            "registration_token": "ab" * 32,
            "encryption": encryption,
        }
        if change == "new_app":
            registration["app_id"] = "com.exordos.workspace.desktop"
        registered = workspace_api.put(
            f"/v1/push_devices/{iphone}", user=peer, json=registration
        )
        assert registered.status_code == 201, registered.text

        if change in ("refresh_before_send", "rotate_public_key", "switch_app"):
            prepare_deliveries()
            if change == "switch_app":
                registration["app_id"] = "com.exordos.workspace.desktop"
            if change == "rotate_public_key":
                key = x25519.X25519PrivateKey.generate().public_key()
                encryption["public_key"] = (
                    base64.urlsafe_b64encode(key.public_bytes_raw())
                    .rstrip(b"=")
                    .decode()
                )
            refreshed = workspace_api.put(
                f"/v1/push_devices/{iphone}", user=peer, json=registration
            )
            assert refreshed.status_code == 200, refreshed.text

        client = mock.Mock()
        client.get_event.return_value = {"status": "ACTIVE"}

        def apns_result(event_uuid):
            if change == "refresh_in_flight":
                renewed = workspace_api.put(
                    f"/v1/push_devices/{iphone}", user=peer, json=registration
                )
                assert renewed.status_code == 200, renewed.text
            return {
                "status": "ERROR",
                "errors": [
                    {
                        "code": "registration_token_inactive",
                        "device_uuid": str(iphone),
                        "permanent": True,
                    }
                ],
            }

        client.get_apns_event.side_effect = apns_result
        _run_sender(client)
        sent = {
            call.args[0].event_data.body["event_params"]["device_uuid"]: call.args[
                0
            ].event_data.body
            for call in client.send_event.call_args_list
        }
        if change in ("rotate_public_key", "switch_app"):
            assert sent.keys() == {str(android)}
            client.get_apns_event.assert_not_called()
            assert db.execute(
                "SELECT count(*) FROM m_workspace_push_devices WHERE uuid=%s", (iphone,)
            ).fetchone() == (1,)
            return

        assert sent.keys() == {str(android), str(iphone)}
        event = sent[str(iphone)]
        params = event["event_params"]
        expected = (
            "notification_apns_ios_topic_update"
            if change == "new_app"
            else push_notifications.APNS_TOPIC_UPDATE
        )
        assert event["event_type"].endswith(
            str(push_notifications.EVENT_TYPES[expected])
        )
        assert params["apns_environment"] == "sandbox"
        assert params["priority"] == "high"
        assert params["message_uuid"] == message["uuid"]
        assert "private push preview" not in params["payload"]
        assert "apns_environment" not in sent[str(android)]["event_params"]
        client.get_apns_event.assert_called_once_with(event["uuid"])
        assert db.execute(
            "SELECT count(*) FROM m_workspace_push_devices WHERE uuid=%s", (iphone,)
        ).fetchone() == (int(change not in ("none", "new_app")),)
    finally:
        cfg.CONF.clear_override("apns_enabled", group=mobile_push_opts.DOMAIN)
        cfg.CONF.clear_override("apns_ios_app_enabled", group=mobile_push_opts.DOMAIN)
        cfg.CONF.clear_override(
            "apns_notification_token", group=mobile_push_opts.DOMAIN
        )


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
def test_push_registration_and_message_http_logs_omit_bodies(
    api, workspace_api, db, caplog, level
):
    with caplog.at_level(level):
        prepared_message(api, workspace_api, db)
    logged = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name == "restalchemy.api.middlewares.logging"
    )
    assert "RESP:" in logged
    assert "old-token" not in logged
    assert "private push preview" not in logged


def test_sdk_sender_retries_a_crashed_handoff_with_the_same_uuid_and_ciphertext(
    api,
    workspace_api,
    db,
):
    prepared_message(api, workspace_api, db)
    client = mock.Mock()
    client.get_event.return_value = {"status": "IN_PROGRESS"}
    client.send_event.side_effect = SystemExit("synthetic crash after handoff")
    sender = push_events.WorkspacePushSender()
    sender._notification_client = client
    with pytest.raises(SystemExit):
        sender._iteration()
    first = json.loads(json.dumps(client.send_event.call_args.args[0].event_data.body))
    assert db.execute(
        "SELECT status FROM gcl_sdk_events WHERE event_data->>'kind'='WorkspacePush'"
    ).fetchone() == ("NEW",)
    client.send_event.side_effect = None
    sender._iteration()
    assert client.send_event.call_args.args[0].event_data.body == first
    assert db.execute(
        "SELECT status FROM gcl_sdk_events WHERE event_data->>'kind'='WorkspacePush'"
    ).fetchone() == ("IN_PROGRESS",)


def test_sdk_enqueue_rolls_back_with_its_projection_transaction(api, workspace_api, db):
    _, peer, device, _ = prepared_message(api, workspace_api, db)
    # The same queue also contains topic signals without a push event_type.
    (original,) = db.execute(
        "SELECT event_data->'body' FROM gcl_sdk_events "
        "WHERE event_data->>'kind'='WorkspacePush' "
        "AND event_data #>> '{body,event_params,device_uuid}'=%s",
        (str(device),),
    ).fetchone()
    event = json.loads(json.dumps(original))
    event["uuid"] = str(sys_uuid.uuid4())
    with pytest.raises(RuntimeError, match="synthetic projection rollback"):
        with contexts.Context().session_manager() as session:
            push_events._insert(event, peer)
            assert (
                session.execute(
                    "SELECT count(*) AS n FROM gcl_sdk_events WHERE uuid=%s",
                    (event["uuid"],),
                ).fetchone()["n"]
                == 1
            )
            assert db.execute(
                "SELECT count(*) FROM gcl_sdk_events WHERE uuid=%s", (event["uuid"],)
            ).fetchone() == (0,)
            raise RuntimeError("synthetic projection rollback")
    assert db.execute(
        "SELECT count(*) FROM gcl_sdk_events WHERE uuid=%s", (event["uuid"],)
    ).fetchone() == (0,)


@pytest.mark.parametrize("status", ["NEW", "IN_PROGRESS"])
def test_upgraded_device_array_can_be_sent_and_polled(api, workspace_api, db, status):
    _, user, _, _ = prepared_message(api, workspace_api, db)
    event_uuid, event = db.execute(
        "SELECT uuid,event_data FROM gcl_sdk_events "
        "WHERE event_data->>'kind'='WorkspacePush' "
        "AND event_data #>> '{body,exchange,user_uuid}'=%s",
        (str(user),),
    ).fetchone()
    params = event["body"]["event_params"]
    payload = json.loads(params.pop("payload"))
    params["devices"] = [
        {
            "device_uuid": params.pop("device_uuid"),
            "registration_token": params.pop("registration_token"),
            "content": payload["content"],
        }
    ]
    db.execute(
        "UPDATE gcl_sdk_events SET status=%s,event_data=%s::jsonb WHERE uuid=%s",
        (status, json.dumps(event), event_uuid),
    )
    filename = "0307-Convert-legacy-mobile-push-device-arrays-5057f9.py"
    migration = conftest.DataMigration(filename)
    migration.rollback_migration(filename)
    migration.apply_migration(filename)

    client = mock.Mock()
    client.get_event.return_value = {"status": "ACTIVE"}
    _run_sender(client)
    assert client.send_event.call_count == (1 if status == "NEW" else 0)
    if status == "NEW":
        (sent,) = client.send_event.call_args.args
        assert sent.uuid == event_uuid
        assert json.loads(sent.event_data.body["event_params"]["payload"]) == payload
    client.get_event.assert_called_once_with(str(event_uuid))
    assert db.execute(
        "SELECT status FROM gcl_sdk_events WHERE uuid=%s", (event_uuid,)
    ).fetchone() == ("ACTIVE",)
