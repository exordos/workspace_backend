# Copyright 2026 Genesis Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

import base64
import uuid as sys_uuid

import pytest

from workspace.messenger_api.dm import push_devices

PUSH_DEVICES = "/v1/push_devices/"


def _public_key(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _payload(key_uuid, public_key, token="fcm-registration-token"):
    return {
        "transport": "fcm",
        "platform": "ios",
        "registration_token": token,
        "encryption": {
            "kind": "HPKE",
            "algorithm": push_devices.HPKE_ALGORITHM,
            "key_uuid": str(key_uuid),
            "public_key": public_key,
        },
    }


@pytest.mark.parametrize(
    "transport,platform,token,status",
    [
        ("apns", "ios", "ab" * 32, 201),
        ("apns_sandbox", "ios", "ab" * 32, 201),
        ("apns", "android", "ab" * 32, 400),
        ("apns", "ios", "odd123f", 400),
    ],
)
def test_apns_registration(workspace_api, transport, platform, token, status):
    device = sys_uuid.uuid4()
    payload = _payload(sys_uuid.uuid4(), _public_key(bytes(range(32))), token)
    payload.update(transport=transport, platform=platform)
    response = workspace_api.put(f"{PUSH_DEVICES}{device}", json=payload)
    assert response.status_code == status, response.text
    if status == 201:
        assert response.json()["transport"] == transport
        assert workspace_api.delete(f"{PUSH_DEVICES}{device}").status_code == 204


def test_push_device_app_id_is_scoped_to_known_apns_apps(workspace_api, db):
    device = sys_uuid.uuid4()
    url = f"{PUSH_DEVICES}{device}"
    payload = _payload(sys_uuid.uuid4(), _public_key(bytes(range(32))), "ab" * 32)
    app_id = "com.exordos.workspace.desktop"
    payload["app_id"] = app_id
    assert workspace_api.put(url, json=payload).status_code == 400  # FCM
    payload["transport"] = "apns_sandbox"
    for unknown in (
        "",
        "com.other.app",
        "com.exordos.workspace.ios.dev",
        "com.exordos.workspace.ios",
        "com.exordos.workspace.mobile",
        "com.exordos.workspace-desktop",
    ):
        invalid = dict(payload, app_id=unknown)
        assert workspace_api.put(url, json=invalid).status_code == 400
    created = workspace_api.put(url, json=payload)
    assert created.status_code == 201, created.text
    assert created.json()["app_id"] == app_id
    assert db.execute(
        "SELECT app_id FROM m_workspace_push_devices WHERE uuid = %s", (device,)
    ).fetchone() == (app_id,)
    payload["app_id"] = "com.exordos.workspace"
    explicit = workspace_api.put(url, json=payload)
    assert explicit.status_code == 200
    assert explicit.json()["app_id"] == "com.exordos.workspace"
    payload.pop("app_id")
    for body in (dict(payload, app_id=None), payload):
        legacy = workspace_api.put(url, json=body)
        assert legacy.status_code == 200
        assert "app_id" not in legacy.json()
    assert db.execute(
        "SELECT app_id FROM m_workspace_push_devices WHERE uuid = %s", (device,)
    ).fetchone() == (None,)


def test_apns_registration_normalizes_public_key_padding(workspace_api, db):
    device = sys_uuid.uuid4()
    public_key = _public_key(b"\xfb\xff" + bytes(range(30)))
    payload = _payload(sys_uuid.uuid4(), public_key, "ab" * 32)
    payload["transport"] = "apns_sandbox"
    url = f"{PUSH_DEVICES}{device}"

    for submitted_key, status in (
        (public_key + "=", 201),
        (public_key, 200),
        (public_key + "=", 200),
    ):
        payload["encryption"]["public_key"] = submitted_key
        response = workspace_api.put(url, json=payload)
        assert response.status_code == status, response.text
        assert response.json()["encryption"]["public_key"] == public_key

    for invalid_key in (public_key + "==", public_key.replace("-", "+") + "="):
        payload["encryption"]["public_key"] = invalid_key
        response = workspace_api.put(url, json=payload)
        assert response.status_code == 400, response.text

    with db.cursor() as cursor:
        cursor.execute(
            "SELECT encryption->>'public_key' FROM m_workspace_push_devices WHERE uuid = %s",
            (str(device),),
        )
        assert cursor.fetchone() == (public_key,)


def test_push_device_put_rotate_and_delete_are_scoped(
    workspace_api,
    db,
):
    device_uuid = sys_uuid.uuid4()
    key_uuid = sys_uuid.uuid4()
    public_key_bytes = bytes(range(32))
    public_key = _public_key(public_key_bytes)

    created = workspace_api.put(
        f"{PUSH_DEVICES}{device_uuid}",
        json=_payload(key_uuid, public_key),
    )

    assert created.status_code == 201, created.text
    resource = created.json()
    assert resource == {
        "uuid": str(device_uuid),
        "project_id": workspace_api.project_id,
        "user_uuid": workspace_api.user_uuid,
        "transport": "fcm",
        "platform": "ios",
        "registration_token": "fcm-registration-token",
        "encryption": {
            "kind": "HPKE",
            "algorithm": push_devices.HPKE_ALGORITHM,
            "key_uuid": str(key_uuid),
            "public_key": public_key,
        },
        "created_at": resource["created_at"],
        "updated_at": resource["updated_at"],
    }

    replacement_key_uuid = sys_uuid.uuid4()
    replacement_key_bytes = bytes(reversed(range(32)))
    replacement_public_key = _public_key(replacement_key_bytes)
    rotated = workspace_api.put(
        f"{PUSH_DEVICES}{device_uuid}",
        json=_payload(
            replacement_key_uuid,
            replacement_public_key,
            token="rotated-fcm-registration-token",
        ),
    )

    assert rotated.status_code == 200, rotated.text
    rotated_resource = rotated.json()
    assert rotated_resource["uuid"] == str(device_uuid)
    assert rotated_resource["created_at"] == resource["created_at"]
    assert rotated_resource["encryption"]["key_uuid"] == str(
        replacement_key_uuid,
    )
    assert rotated_resource["registration_token"] == ("rotated-fcm-registration-token")
    assert rotated_resource["encryption"]["public_key"] == replacement_public_key
    with db.cursor() as cursor:
        cursor.execute(
            """
            SELECT
                registration_token,
                encryption->>'public_key'
            FROM m_workspace_push_devices
            WHERE uuid = %s
            """,
            (str(device_uuid),),
        )
        stored = cursor.fetchone()
    assert stored == (
        "rotated-fcm-registration-token",
        replacement_public_key,
    )

    other_user = sys_uuid.uuid4()
    denied = workspace_api.put(
        f"{PUSH_DEVICES}{device_uuid}",
        json=_payload(sys_uuid.uuid4(), _public_key(b"x" * 32)),
        user=other_user,
    )
    assert denied.status_code == 404, denied.text

    other_delete = workspace_api.delete(
        f"{PUSH_DEVICES}{device_uuid}",
        user=other_user,
    )
    assert other_delete.status_code == 204, other_delete.text

    deleted = workspace_api.delete(f"{PUSH_DEVICES}{device_uuid}")
    assert deleted.status_code == 204, deleted.text
    deleted_again = workspace_api.delete(f"{PUSH_DEVICES}{device_uuid}")
    assert deleted_again.status_code == 204, deleted_again.text
    with db.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) FROM m_workspace_push_devices WHERE uuid = %s",
            (str(device_uuid),),
        )
        assert cursor.fetchone()[0] == 0


def test_push_device_put_rejects_unknown_kind_and_invalid_key(workspace_api):
    device_uuid = sys_uuid.uuid4()
    payload = _payload(sys_uuid.uuid4(), _public_key(bytes(range(32))))
    payload["encryption"]["kind"] = "RSA"

    unknown_kind = workspace_api.put(
        f"{PUSH_DEVICES}{device_uuid}",
        json=payload,
    )

    assert unknown_kind.status_code == 400, unknown_kind.text

    payload["encryption"]["kind"] = "HPKE"
    payload["encryption"]["public_key"] = "invalid"
    invalid_key = workspace_api.put(
        f"{PUSH_DEVICES}{device_uuid}",
        json=payload,
    )
    assert invalid_key.status_code == 400, invalid_key.text


def test_push_device_put_rejects_unsupported_platform(workspace_api):
    payload = _payload(
        sys_uuid.uuid4(),
        _public_key(bytes(range(32))),
    )
    payload["platform"] = "web"

    response = workspace_api.put(
        f"{PUSH_DEVICES}{sys_uuid.uuid4()}",
        json=payload,
    )

    assert response.status_code == 400, response.text
