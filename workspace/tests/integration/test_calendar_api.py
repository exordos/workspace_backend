# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import uuid as sys_uuid

CALENDARS = "/v1/calendar/calendars/"
EVENTS = "/v1/calendar/events/"


def test_calendar_event_crud_filters_and_move_are_owner_scoped(workspace_api):
    api = workspace_api
    first = api.post(CALENDARS, json={"name": "Personal"})
    second = api.post(CALENDARS, json={"name": "Other"})
    assert first.status_code == second.status_code == 201
    first_uuid = first.json()["uuid"]
    second_uuid = second.json()["uuid"]
    first_page = api.get(CALENDARS, params={"page_limit": 1})
    assert first_page.status_code == 200, first_page.text
    marker = first_page.headers["X-Pagination-Marker"]
    last_page = api.get(CALENDARS, params={"page_limit": 1, "page_marker": marker})
    assert last_page.status_code == 200, last_page.text
    assert {first_page.json()[0]["uuid"], last_page.json()[0]["uuid"]} == {
        first_uuid,
        second_uuid,
    }
    assert "X-Pagination-Marker" not in last_page.headers
    payload = {
        "kind": "event",
        "title": "Review",
        "starts_at": "2026-11-25T09:00:00Z",
        "ends_at": "2026-11-25T10:00:00Z",
    }
    response = api.post(EVENTS, json={"calendar_uuid": first_uuid, "payload": payload})
    assert response.status_code == 201, response.text
    event = response.json()
    assert event["payload"]["starts_at"] == "2026-11-25T09:00:00.000000Z"
    assert "starts_at" not in event
    url = EVENTS + event["uuid"]
    assert api.get(url, user=sys_uuid.uuid4()).status_code == 404
    assert api.get(EVENTS, params={"ends_after": payload["ends_at"]}).json() == []
    filtered = api.get(EVENTS, params={"starts_before": payload["ends_at"]})
    assert filtered.status_code == 200, filtered.text
    assert filtered.json() == [event]
    assert api.delete(CALENDARS + first_uuid).status_code == 400
    moved = api.post(url + "/actions/move/invoke", json={"calendar_uuid": second_uuid})
    assert moved.status_code == 200, moved.text
    assert moved.json()["calendar_uuid"] == second_uuid
    updated = api.put(url, json={"payload": {**payload, "title": "Updated"}})
    assert updated.status_code == 200, updated.text
    assert updated.json()["payload"]["title"] == "Updated"
    assert api.delete(url).status_code == 204
    assert api.get(url).status_code == 404
    assert api.delete(CALENDARS + first_uuid).status_code == 204
    changes = api.get("/v1/events/", params={"object_type": "calendar_event"})
    assert changes.status_code == 200, changes.text
    assert [item["payload"]["kind"] for item in changes.json()] == [
        "calendar.event.created",
        "calendar.event.updated",
        "calendar.event.updated",
        "calendar.event.deleted",
    ]


def test_calendar_rejects_external_accounts(workspace_api):
    permissions = (
        "workspace.external_account.create",
        "workspace.external_account.update",
    )
    for path in ("/v1/external_accounts/", "/v1/messenger/external_accounts/"):
        for provider in ("calendar", "caldav", " CalDAV "):
            response = workspace_api.post(
                path,
                permissions=permissions,
                json={"provider": provider, "settings": {}},
            )
            assert response.status_code == 400
    accounts = "/v1/external_accounts/"
    for provider in ("google", "microsoft"):
        account = workspace_api.post(
            accounts,
            permissions=permissions,
            json={"provider": provider, "settings": {}},
        )
        assert account.status_code == 201
        assert account.json()["capabilities"] == ["mail"]
        account_uuid = account.json()["uuid"]
        assert (
            workspace_api.put(
                accounts + account_uuid,
                permissions=permissions,
                json={"provider": "caldav"},
            ).status_code
            == 400
        )
        assert (
            workspace_api.post(
                CALENDARS,
                json={"name": "Linked", "external_account_uuid": account_uuid},
            ).status_code
            == 400
        )


def test_linked_calendars_and_events_stay_private_and_intact(workspace_api, db):
    api = workspace_api
    local = api.post(CALENDARS, json={"name": "Local"}).json()
    linked = api.post(CALENDARS, json={"name": "Imported"}).json()
    payload = {
        "kind": "event",
        "title": "Review",
        "starts_at": "2026-11-25T09:00:00Z",
        "ends_at": "2026-11-25T10:00:00Z",
    }

    def create_event(calendar):
        return api.post(
            EVENTS, json={"calendar_uuid": calendar["uuid"], "payload": payload}
        )

    visible = create_event(local).json()
    hidden = create_event(linked).json()
    account = sys_uuid.uuid4()
    db.execute(
        """INSERT INTO m_external_accounts_v2
           (uuid, project_id, owner_user_uuid, provider, settings)
           VALUES (%s, %s, %s, 'caldav', '{}')""",
        (account, api.project_id, api.user_uuid),
    )
    db.execute(
        "UPDATE m_workspace_calendars SET external_account_uuid=%s WHERE uuid=%s",
        (account, linked["uuid"]),
    )
    permissions = tuple(
        f"workspace.external_account.{action}"
        for action in ("read", "update", "delete")
    )
    for path in ("/v1/external_accounts/", "/v1/messenger/external_accounts/"):
        assert api.get(path, permissions=permissions).json() == []
        assert (
            api.get(path, params={"provider": "caldav"}, permissions=permissions).json()
            == []
        )
        assert api.get(path + str(account), permissions=permissions).status_code == 404
        assert (
            api.put(
                path + str(account), permissions=permissions, json={"disabled": False}
            ).status_code
            == 404
        )
        assert (
            api.delete(path + str(account), permissions=permissions).status_code == 404
        )
    for collection, item in ((CALENDARS, local), (EVENTS, visible)):
        page = api.get(collection, params={"page_limit": 1})
        assert page.json() == [item]
        assert "X-Pagination-Marker" not in page.headers
    calendar_path = CALENDARS + linked["uuid"]
    event_path = EVENTS + hidden["uuid"]
    assert api.get(EVENTS, params={"calendar_uuid": linked["uuid"]}).json() == []
    assert api.get(calendar_path).status_code == 404
    assert api.put(calendar_path, json={"name": "Changed"}).status_code == 404
    assert api.delete(calendar_path).status_code == 404
    assert create_event(linked).status_code == 404
    assert api.get(event_path).status_code == 404
    assert api.put(event_path, json={"payload": payload}).status_code == 404
    assert api.delete(event_path).status_code == 404
    for event, destination in ((visible, linked), (hidden, local)):
        assert (
            api.post(
                EVENTS + event["uuid"] + "/actions/move/invoke",
                json={"calendar_uuid": destination["uuid"]},
            ).status_code
            == 404
        )
    assert db.execute(
        "SELECT calendar_uuid FROM m_workspace_calendar_events WHERE uuid=%s",
        (hidden["uuid"],),
    ).fetchone() == (sys_uuid.UUID(linked["uuid"]),)


def test_detaching_an_account_cannot_publish_legacy_calendars(workspace_api, db):
    api = workspace_api
    accounts = "/v1/external_accounts/"
    permissions = (
        "workspace.external_account.create",
        "workspace.external_account.delete",
    )
    account = api.post(
        accounts, permissions=permissions, json={"provider": "google", "settings": {}}
    ).json()["uuid"]
    linked = api.post(CALENDARS, json={"name": "Linked"}).json()["uuid"]
    orphan = api.post(CALENDARS, json={"name": "Orphan"}).json()["uuid"]
    db.execute(
        "UPDATE m_workspace_calendars SET external_account_uuid=%s WHERE uuid=%s",
        (account, linked),
    )
    db.execute(
        "INSERT INTO groupware_calendar_bindings (calendar_uuid, remote_path) VALUES (%s, '/old/')",
        (orphan,),
    )
    assert api.delete(accounts + account, permissions=permissions).status_code == 400
    assert api.get(CALENDARS).json() == []
    assert api.get(CALENDARS + orphan).status_code == 404
