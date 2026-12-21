# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import json
import uuid as sys_uuid

import pytest
from restalchemy.common import contexts
from restalchemy.storage.sql import migrations

import workspace.messenger_api.events as events
import workspace.messenger_api.publication as publication
from workspace.common import mutation_journal_opts
from workspace.tests.integration import conftest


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


def _meeting(title):
    return {
        "kind": "event",
        "title": title,
        "starts_at": "2026-11-25T09:00:00Z",
        "ends_at": "2026-11-25T10:00:00Z",
    }


def _replayed(api, user, filtered):
    params = {"object_type": "calendar_event"} if filtered else {}
    response = api.get("/v1/events/", user=user, params=params)
    assert response.status_code == 200, response.text
    result = []
    for row in response.json():
        if row["object_type"] != "calendar_event":
            continue
        change = row["payload"]
        assert "_calendar_invitation" not in change
        snapshot = change["snapshot"]
        result.append(
            snapshot["payload"]["title"] if "payload" in snapshot else "removed"
        )
    return result


@pytest.mark.isolated_schema("0329")
def test_owner_replays_pre_upgrade_meetings(workspace_api, db, monkeypatch):
    api = workspace_api
    project, user = sys_uuid.UUID(api.project_id), sys_uuid.UUID(api.user_uuid)
    conftest.seed_workspace_user(db, user, f"cassi-{user}")
    calendar = sys_uuid.uuid4()
    meeting = sys_uuid.uuid4()
    db.execute(
        """INSERT INTO m_workspace_calendars (uuid, project_id, owner_user_uuid, name)
           VALUES (%s, %s, %s, 'Private')""",
        (calendar, project, user),
    )
    db.execute(
        """INSERT INTO m_workspace_calendar_events
           (uuid, project_id, owner_user_uuid, calendar_uuid, payload, starts_at, ends_at)
           VALUES (%s,%s,%s,%s,%s, '2026-11-25T09:00Z', '2026-11-25T10:00Z')""",
        (meeting, project, user, calendar, json.dumps(_meeting("Updated"))),
    )
    monkeypatch.setattr(mutation_journal_opts, "enabled", lambda: False)
    # The previous API omitted owner and audience for both delivery paths.
    for action, title in [("created", "Original"), ("updated", "Updated")]:
        snapshot = {
            "uuid": str(meeting),
            "calendar_uuid": str(calendar),
            "payload": _meeting(title),
        }
        payload = {
            "uuid": str(meeting),
            "snapshot": snapshot,
            "_internal_calendar": True,
        }
        with contexts.Context().session_manager() as session:
            if action == "created":
                events._create_workspace_event(
                    project, user, "calendar.event.created", payload, session
                )
            else:
                with publication.defer():
                    events._create_workspace_event(
                        project, user, "calendar.event.updated", payload, session
                    )
    with contexts.Context().session_manager() as session:
        publication.publish_pending(session)
    engine = migrations.MigrationEngine(migrations_path=str(conftest.MIGRATIONS_DIR))
    engine.apply_migration(engine.get_latest_migration())
    revision = next(conftest.MIGRATIONS_DIR.glob("0334-*.py")).name
    engine.rollback_migration(revision)
    engine.apply_migration(revision)
    existing = api.get(f"/v1/calendar/events/{meeting}").json()
    assert existing["calendar_uuid"] == str(calendar)
    assert existing["owner_user_uuid"] == str(user)
    assert existing["payload"]["title"] == "Updated"
    fresh = api.post(
        "/v1/calendar/events/",
        json={"calendar_uuid": str(calendar), "payload": _meeting("New")},
    )
    assert fresh.status_code == 201
    assert api.get("/v1/calendar/events/" + fresh.json()["uuid"]).json() == fresh.json()
    other = sys_uuid.uuid4()
    for filtered in (False, True):
        assert _replayed(api, user, filtered) == ["Original", "Updated", "New"]
        assert _replayed(api, other, filtered) == []


@pytest.mark.parametrize("recreate", [False, True])
def test_invitation_history_stays_revoked(workspace_api, db, recreate):
    api = workspace_api
    peer = sys_uuid.uuid4()
    conftest.seed_workspace_user(db, peer, f"cassi-{peer}")
    db.execute(
        "SELECT messenger_v2_register_project_user(%s,%s)", (api.project_id, peer)
    )
    calendar = api.get("/v1/calendar/calendars/").json()[0]["uuid"]
    path = "/v1/calendar/events/"
    event = str(sys_uuid.uuid4())
    body = {"uuid": event, "calendar_uuid": calendar, "participant_uuids": [str(peer)]}
    assert (
        api.post(path, json={**body, "payload": _meeting("Revoked")}).status_code == 201
    )
    assert _replayed(api, peer, True) == ["Revoked"]
    if recreate:
        assert api.delete(path + event).status_code == 204
        assert (
            api.post(path, json={**body, "payload": _meeting("Invited")}).status_code
            == 201
        )
    else:
        for title, people in [("Private", []), ("Invited", [str(peer)])]:
            response = api.put(
                path + event,
                json={"payload": _meeting(title), "participant_uuids": people},
            )
            assert response.status_code == 200
    assert (
        api.put(path + event, json={"payload": _meeting("Latest")}).status_code == 200
    )
    for filtered in (False, True):
        assert _replayed(api, peer, filtered) == ["removed", "Invited", "Latest"]
