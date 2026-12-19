# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

"""External account registration and bridge initialization."""

import uuid as sys_uuid


def test_generic_account_crud_is_owner_scoped(api):
    root = "/v1/messenger/external_accounts/"
    account_uuid = str(sys_uuid.uuid4())
    spec = {
        "uuid": account_uuid,
        "provider": "example",
        "settings": {"label": "Account"},
    }
    permissions = tuple(
        f"workspace.external_account.{action}"
        for action in ("read", "create", "update", "delete")
    )
    created = api.post(root, json=spec, permissions=permissions)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["provider"] == "example"
    assert body["status"] == "new"
    assert body.get("error_description") is None
    assert body["settings"] == spec["settings"]
    assert "credential_present" not in body
    assert body["capabilities"] == []
    assert "revision" not in body
    assert "ETag" not in created.headers
    path = root + account_uuid
    read = api.get(path, permissions=permissions)
    assert read.status_code == 200, read.text
    assert "revision" not in read.json()
    assert "ETag" not in read.headers
    assert (
        api.get(
            root, params={"sort_key": "settings"}, permissions=permissions
        ).status_code
        == 400
    )
    assert (
        api.get(
            root, params={"q": 'settings = "{}"'}, permissions=permissions
        ).status_code
        == 400
    )
    assert (
        api.get(path, user=str(sys_uuid.uuid4()), permissions=permissions).status_code
        == 404
    )
    updated = api.put(
        path,
        json={"settings": {"label": "Renamed"}, "status": "syncing"},
        permissions=permissions,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["settings"] == {"label": "Renamed"}
    assert updated.json()["status"] == "syncing"
    assert "revision" not in updated.json()
    assert "ETag" not in updated.headers
    failed = api.put(
        path,
        json={"status": "error", "error_description": "Authentication failed"},
        headers={"If-Match": '"outdated"'},
        permissions=permissions,
    )
    assert failed.status_code == 200, failed.text
    assert failed.json()["status"] == "error"
    assert failed.json()["error_description"] == "Authentication failed"
    recovered = api.put(
        path,
        json={"status": "active", "error_description": None},
        permissions=permissions,
    )
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["status"] == "active"
    assert recovered.json().get("error_description") is None
    assert api.delete(path, permissions=permissions).status_code == 204
    assert api.get(path, permissions=permissions).status_code == 404


def test_removed_processing_routes_are_absent(api):
    for resource in (
        "external_chats",
        "external_operations",
        "external_bridge_instances",
        "external_provider_policies",
        "external_provider_health",
    ):
        assert api.get(f"/v1/{resource}/").status_code == 501


def test_retired_chat_provider_cannot_be_registered_or_selected(api):
    for root in ("/v1/external_accounts/", "/v1/messenger/external_accounts/"):
        permissions = (
            "workspace.external_account.create",
            "workspace.external_account.update",
        )
        spec = {"uuid": str(sys_uuid.uuid4()), "provider": "zulip", "settings": {}}
        assert api.post(root, json=spec, permissions=permissions).status_code == 400
        spec["provider"] = "example"
        assert api.post(root, json=spec, permissions=permissions).status_code == 201
        response = api.put(
            root + spec["uuid"], json={"provider": "zulip"}, permissions=permissions
        )
        assert response.status_code == 400
