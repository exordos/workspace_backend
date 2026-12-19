# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import uuid as sys_uuid

import pytest
from restalchemy.common import contexts

import workspace.messenger_api.events as events
import workspace.messenger_api.publication as publication
from workspace.common import mutation_journal_opts


@pytest.mark.parametrize("filtered", [False, True])
@pytest.mark.parametrize("source", ["linked", "deleted", "reused"])
def test_replay_skips_retired_snapshots_before_pagination(
    workspace_api, db, monkeypatch, filtered, source
):
    api = workspace_api
    local = api.post("/v1/calendar/calendars/", json={"name": "Personal"}).json()[
        "uuid"
    ]
    cursor = api.get("/v1/epoch/").json()
    linked = sys_uuid.uuid4()
    account = sys_uuid.uuid4()
    db.execute(
        """INSERT INTO m_external_accounts_v2
           (uuid, project_id, owner_user_uuid, provider, settings)
           VALUES (%s, %s, %s, 'caldav', '{}')""",
        (account, api.project_id, api.user_uuid),
    )
    db.execute(
        """INSERT INTO m_workspace_calendars
           (uuid, project_id, owner_user_uuid, name, external_account_uuid)
           VALUES (%s, %s, %s, 'Imported', %s)""",
        (linked, api.project_id, api.user_uuid, account),
    )
    payload = {
        "kind": "event",
        "title": "Private appointment",
        "starts_at": "2026-11-25T09:00:00Z",
        "ends_at": "2026-11-25T10:00:00Z",
    }
    hidden = {
        "uuid": str(sys_uuid.uuid4()),
        "calendar_uuid": str(linked),
        "payload": payload,
    }
    project = sys_uuid.UUID(api.project_id)
    user = sys_uuid.UUID(api.user_uuid)
    monkeypatch.setattr(mutation_journal_opts, "enabled", lambda: False)
    with contexts.Context().session_manager() as session:
        events._create_workspace_event(
            project,
            user,
            "external_account.created",
            {"uuid": str(account), "snapshot": {"provider": "caldav"}},
            session,
        )
        events._create_workspace_event(
            project,
            user,
            "calendar.calendar.created",
            {
                "uuid": str(linked),
                "snapshot": {"name": "Imported", "external_account_uuid": str(account)},
            },
            session,
        )
        events._create_workspace_event(
            project,
            user,
            "calendar.event.created",
            {"uuid": hidden["uuid"], "snapshot": hidden},
            session,
        )
    with publication.defer(), contexts.Context().session_manager() as session:
        events._create_workspace_event(
            project,
            user,
            "calendar.event.updated",
            {"uuid": hidden["uuid"], "snapshot": hidden},
            session,
        )
    with contexts.Context().session_manager() as session:
        publication.publish_pending(session)
    if source != "linked":
        db.execute("DELETE FROM m_workspace_calendars WHERE uuid=%s", (linked,))
    if source == "reused":
        response = api.post(
            "/v1/calendar/calendars/", json={"uuid": str(linked), "name": "New"}
        )
        assert response.status_code == 201
    visible = api.post(
        "/v1/calendar/events/",
        json={"calendar_uuid": local, "payload": {**payload, "title": "Local"}},
    ).json()
    params = {
        "epoch_version>": cursor["current_epoch_version"],
        "epoch_generation": cursor["epoch_generation"],
        "page_limit": 1,
    }
    if filtered:
        params["object_type"] = "calendar_event"
    response = api.get("/v1/events/", params=params)
    assert response.status_code == 200, response.text
    if source == "reused" and not filtered:
        assert [row["payload"]["kind"] for row in response.json()] == [
            "calendar.calendar.created"
        ]
        params["epoch_version>"] = response.json()[0]["epoch_version"]
        response = api.get("/v1/events/", params=params)
    assert [row["payload"]["uuid"] for row in response.json()] == [visible["uuid"]]
    assert "_internal_calendar" not in response.json()[0]["payload"]
    assert "X-Pagination-Marker" not in response.headers
    params["epoch_version>"] = response.json()[0]["epoch_version"]
    assert api.get("/v1/events/", params=params).json() == []
