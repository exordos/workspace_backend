# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import uuid as sys_uuid

import psycopg
import pytest
from restalchemy.storage.sql import migrations

from workspace.tests.integration import conftest

CALENDARS = "/v1/calendar/calendars/"
EVENTS = "/v1/calendar/events/"


def test_calendar_event_crud_filters_and_move_are_owner_scoped(workspace_api):
    api = workspace_api
    first = api.post(CALENDARS, json={"name": "Personal"})
    second = api.post(CALENDARS, json={"name": "Other"})
    assert first.status_code == second.status_code == 201
    first_uuid = first.json()["uuid"]
    second_uuid = second.json()["uuid"]
    first_page = api.get(CALENDARS, params={"page_limit": 2})
    assert first_page.status_code == 200, first_page.text
    marker = first_page.headers["X-Pagination-Marker"]
    last_page = api.get(CALENDARS, params={"page_limit": 1, "page_marker": marker})
    assert last_page.status_code == 200, last_page.text
    calendars = first_page.json() + last_page.json()
    assert len(calendars) == 3
    assert {c["uuid"] for c in calendars if not c["primary"]} == {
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
        params = (
            {"page_limit": 1, "primary": "false"}
            if collection == CALENDARS
            else {"page_limit": 1}
        )
        page = api.get(collection, params=params)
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
    (calendar,) = api.get(CALENDARS).json()
    assert calendar["owner_user_uuid"] == api.user_uuid
    assert api.get(CALENDARS + orphan).status_code == 404


def test_personal_calendar_default_is_unique_private_and_protected(workspace_api):
    api = workspace_api
    peer = sys_uuid.uuid4()
    (own,) = api.get(CALENDARS).json()
    (theirs,) = api.get(CALENDARS, user=peer).json()
    assert own["name"] == theirs["name"] == "Личный календарь"
    assert own["primary"] and not own["read_only"]
    assert own["owner_user_uuid"] == api.user_uuid
    assert theirs["owner_user_uuid"] == str(peer)
    assert own["uuid"] != theirs["uuid"]
    assert api.get(CALENDARS, project=sys_uuid.uuid4()).json()[0]["uuid"] != own["uuid"]
    assert api.get(CALENDARS).json() == [own]
    path = CALENDARS + own["uuid"]
    assert api.get(path, user=peer).status_code == 404
    assert api.put(path, json={"name": "New"}).status_code == 400
    assert api.delete(path).status_code == 400


@pytest.mark.isolated_schema("0329")
def test_migration_preserves_personal_events_and_adds_one_default_per_project(db):
    engine = migrations.MigrationEngine(migrations_path=str(conftest.MIGRATIONS_DIR))
    revision = "0330-Add-shared-project-calendar-d207ce.py"
    project, other, user, private, event = (sys_uuid.uuid4() for _ in range(5))
    conftest.seed_workspace_user(db, user, "cassi-calendar")
    db.execute("SELECT messenger_v2_register_project_user(%s,%s)", (other, user))
    db.execute(
        """INSERT INTO m_workspace_calendars (uuid, project_id, owner_user_uuid, name)
           VALUES (%s, %s, %s, 'Private')""",
        (private, project, user),
    )
    db.execute(
        """INSERT INTO m_workspace_calendar_events
           (uuid, project_id, owner_user_uuid, calendar_uuid, payload, starts_at, ends_at)
           VALUES (%s, %s, %s, %s, '{"title":"Private"}', now(), now()+interval '1 hour')""",
        (event, project, user, private),
    )
    engine.apply_migration(revision)
    engine.rollback_migration(revision)
    engine.apply_migration(revision)
    db.execute("SELECT workspace_ensure_shared_calendar(%s)", (project,))
    rows = db.execute(
        """SELECT project_id, uuid FROM m_workspace_calendars
           WHERE owner_user_uuid IS NULL AND "primary" AND name = 'Общий календарь'
             AND project_id IN (%s, %s)""",
        (project, other),
    ).fetchall()
    assert len(rows) == 2
    shared = dict(rows)
    assert shared[project] != shared[other]
    assert db.execute(
        """SELECT calendar_uuid, owner_user_uuid, payload->>'title'
           FROM m_workspace_internal_calendar_events WHERE uuid=%s""",
        (event,),
    ).fetchone() == (private, user, "Private")
    with pytest.raises(psycopg.errors.UniqueViolation):
        db.execute(
            """INSERT INTO m_workspace_calendars (uuid, project_id, name, "primary")
               VALUES (gen_random_uuid(), %s, 'Duplicate', true)""",
            (project,),
        )
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        db.execute(
            "UPDATE m_workspace_calendar_events SET calendar_uuid=%s WHERE uuid=%s",
            (shared[other], event),
        )


@pytest.mark.parametrize("primary", [True, False])
def test_calendar_participants_are_project_members_and_see_only_their_event(
    workspace_api, db, primary
):
    api = workspace_api
    participant = sys_uuid.uuid4()
    stranger = sys_uuid.uuid4()
    conftest.seed_workspace_user(db, stranger, f"cassi-{stranger}")
    db.execute(
        "SELECT messenger_v2_register_project_user(%s,%s)", (api.project_id, stranger)
    )
    other = sys_uuid.uuid4()
    for user, project in ((participant, api.project_id), (other, sys_uuid.uuid4())):
        conftest.seed_workspace_user(db, user, f"cassi-{user}")
        db.execute("SELECT messenger_v2_register_project_user(%s,%s)", (project, user))
    private_id = api.post(CALENDARS, json={"name": "Personal"}).json()["uuid"]
    default_id = api.get(CALENDARS, params={"primary": "true"}).json()[0]["uuid"]
    calendar = default_id if primary else private_id
    payload = {
        "kind": "event",
        "title": "Design call",
        "location": "https://workspace.example/public/calls/links/"
        + str(sys_uuid.uuid4()),
        "starts_at": "2026-12-25T09:00:00Z",
        "ends_at": "2026-12-25T10:00:00Z",
    }
    body = {"calendar_uuid": calendar, "payload": payload}
    assert api.post(EVENTS, json=body).status_code == 201
    for invalid in [
        [str(other)],
        [str(participant)] * 2,
        ["invalid"],
        str(participant),
        None,
    ]:
        assert (
            api.post(EVENTS, json={**body, "participant_uuids": invalid}).status_code
            == 400
        )
    people = [str(participant)]
    response = api.post(EVENTS, json={**body, "participant_uuids": people})
    assert response.status_code == 201, response.text
    event = response.json()
    assert event["participant_uuids"] == people
    assert event["payload"]["location"] == payload["location"]
    url = EVENTS + event["uuid"]
    (personal,) = api.get(CALENDARS, user=participant).json()
    replica = {**event, "calendar_uuid": personal["uuid"]}
    assert api.get(EVENTS, user=participant).json() == [replica]
    assert api.get(
        EVENTS, user=participant, params={"calendar_uuid": personal["uuid"]}
    ).json() == [replica]
    assert (
        api.get(EVENTS, user=participant, params={"calendar_uuid": calendar}).json()
        == []
    )
    assert api.get(CALENDARS + private_id, user=participant).status_code == 404
    assert api.get(url, user=stranger).status_code == 404
    assert (
        api.get(EVENTS, user=stranger, params={"owner_user_uuid": api.user_uuid}).json()
        == []
    )
    assert (
        api.get(
            "/v1/events/", user=stranger, params={"object_type": "calendar_event"}
        ).json()
        == []
    )
    assert api.put(url, user=participant, json={"payload": payload}).status_code == 404
    assert api.get(url, user=participant).json() == replica
    assert api.delete(url, user=participant).status_code == 404
    assert api.get(url, user=other).status_code == 404
    assert api.get(url, user=participant, project=sys_uuid.uuid4()).status_code == 404
    assert api.put(url, json={"payload": payload}).json()["participant_uuids"] == people
    assert (
        api.post(
            url + "/actions/move/invoke",
            json={"calendar_uuid": private_id if primary else default_id},
        ).status_code
        == 200
    )
    assert api.get(url, user=participant).status_code == 200
    assert api.get(url, user=stranger).status_code == 404
    changes = api.get(
        "/v1/events/", user=participant, params={"object_type": "calendar_event"}
    ).json()
    assert changes[0]["payload"]["snapshot"]["participant_uuids"] == people
    assert changes[0]["payload"]["snapshot"]["calendar_uuid"] == personal["uuid"]
    assert (
        api.put(
            url, json={"payload": payload, "participant_uuids": [str(other)]}
        ).status_code
        == 400
    )
    assert (
        api.put(url, json={"payload": payload, "participant_uuids": []}).status_code
        == 200
    )
    assert api.get(url, user=participant).status_code == 404
    assert api.get(EVENTS, user=participant).json() == []
    changes = api.get(
        "/v1/events/", user=participant, params={"object_type": "calendar_event"}
    ).json()
    assert len(changes) == 1
    assert changes[-1]["payload"]["kind"] == "calendar.event.deleted"
    assert "payload" not in changes[-1]["payload"]["snapshot"]
    history = api.get("/v1/events/", user=participant).json()
    assert [row for row in history if row["object_type"] == "calendar_event"] == changes


def test_collaborative_meeting_edits_deletes_and_revocation(workspace_api, db):
    api = workspace_api
    peer = sys_uuid.uuid4()
    other = sys_uuid.uuid4()
    for person in (peer, other):
        conftest.seed_workspace_user(db, person, f"cassi-{person}")
        db.execute(
            "SELECT messenger_v2_register_project_user(%s,%s)", (api.project_id, person)
        )
    (mine,) = api.get(CALENDARS).json()
    payload = {
        "title": "Stand-up",
        "kind": "event",
        "starts_at": "2026-12-25T09:00:00Z",
        "ends_at": "2026-12-25T10:00:00Z",
    }
    body = {
        "calendar_uuid": mine["uuid"],
        "payload": payload,
        "participant_uuids": [str(peer)],
        "participants_can_edit": True,
    }
    for invalid in ("false", 1, None):
        assert (
            api.post(
                EVENTS, json={**body, "participants_can_edit": invalid}
            ).status_code
            == 400
        )
    created = api.post(EVENTS, json=body)
    assert created.status_code == 201, created.text
    event = created.json()
    url = EVENTS + event["uuid"]
    # Created on invitation even before the invitee has opened Calendar.
    assigned = api.get(url, user=peer).json()
    assert assigned["calendar_uuid"] == api.get(CALENDARS, user=peer).json()[0]["uuid"]
    assert assigned["calendar_uuid"] != mine["uuid"]
    assert assigned["participants_can_edit"] is True
    assert "viewer_uuid" not in assigned
    changed = {"payload": {**payload, "title": "Updated"}}
    assert api.put(url, user=other, json=changed).status_code == 404
    assert api.delete(url, user=other).status_code == 404
    assert (
        api.put(
            url, user=peer, json={**changed, "participants_can_edit": False}
        ).status_code
        == 400
    )
    assert (
        api.put(
            url, user=peer, json={**changed, "participant_uuids": [str(other)]}
        ).status_code
        == 400
    )
    assert (
        api.post(
            url + "/actions/move/invoke",
            user=peer,
            json={"calendar_uuid": assigned["calendar_uuid"]},
        ).status_code
        == 404
    )
    edited = api.put(url, user=peer, json=changed)
    assert edited.status_code == 200, edited.text
    assert edited.json()["calendar_uuid"] == assigned["calendar_uuid"]
    assert api.get(url).json()["payload"]["title"] == "Updated"
    assert api.get(url).json()["owner_user_uuid"] == api.user_uuid
    assert (
        api.put(url, json={**changed, "participants_can_edit": False}).status_code
        == 200
    )
    assert api.put(url, user=peer, json=changed).status_code == 404
    assert api.delete(url, user=peer).status_code == 404
    assert (
        api.put(url, json={**changed, "participants_can_edit": True}).status_code == 200
    )
    assert api.delete(url, user=peer).status_code == 204
    assert api.get(url).status_code == 404
    assert api.get(EVENTS, user=peer).json() == []


@pytest.mark.isolated_schema("0331")
def test_personal_upgrade_preserves_event_identity_and_members(db):
    engine = migrations.MigrationEngine(migrations_path=str(conftest.MIGRATIONS_DIR))
    revision = "0332-Personal-calendar-meeting-access-3e8f6b.py"
    project, author, invitee, event = (sys_uuid.uuid4() for _ in range(4))
    for user in [author, invitee]:
        conftest.seed_workspace_user(db, user, f"cassi-{user}")
    db.execute("SELECT workspace_ensure_shared_calendar(%s)", (project,))
    db.execute(
        """INSERT INTO m_workspace_calendar_events
        (uuid,project_id,owner_user_uuid,calendar_uuid,payload,starts_at,ends_at,participant_uuids)
        SELECT %s,project_id,%s,uuid,'{"title":"Existing"}',now(),now()+interval '1 hour',ARRAY[%s::uuid]
        FROM m_workspace_calendars WHERE project_id=%s AND owner_user_uuid IS NULL""",
        (event, author, invitee, project),
    )
    engine.apply_migration(revision)
    engine.rollback_migration(revision)
    engine.apply_migration(revision)
    rows = db.execute(
        """SELECT e.viewer_uuid, c.owner_user_uuid, c.uuid, e.owner_user_uuid
        FROM m_workspace_calendar_agenda e JOIN m_workspace_calendars c ON c.uuid=e.calendar_uuid
        WHERE e.uuid=%s AND c."primary" AND c.name='Личный календарь'
        AND NOT e.participants_can_edit AND e.payload->>'title'='Existing'""",
        (event,),
    ).fetchall()
    assert len(rows) == 2
    assert {row[0] for row in rows} == {author, invitee}
    assert len({row[2] for row in rows}) == 2
    assert all(row[0] == row[1] and row[3] == author for row in rows)


def test_meeting_picker_lists_only_eligible_members_of_current_project(
    workspace_api, db
):
    api = workspace_api
    conftest.seed_workspace_user(db, api.user_uuid, "cassi-organizer")
    db.execute(
        "SELECT messenger_v2_register_project_user(%s,%s)",
        (api.project_id, api.user_uuid),
    )
    users = [sys_uuid.uuid4() for _ in range(4)]
    for i, user in enumerate(users):
        conftest.seed_workspace_user(db, user, f"cassi-{user}")
        project = api.project_id if i < 3 else sys_uuid.uuid4()
        db.execute("SELECT messenger_v2_register_project_user(%s,%s)", (project, user))
    db.execute("UPDATE m_workspace_users SET disabled=true WHERE uuid=%s", (users[2],))
    url = "/v1/calendar/participants/"
    first = api.get(url, params={"page_limit": 1})
    assert first.status_code == 200
    marker = first.headers["X-Pagination-Marker"]
    rest = api.get(url, params={"page_limit": 10, "page_marker": marker})
    assert len(first.json()) == 1
    assert {row["uuid"] for row in first.json() + rest.json()} == {
        api.user_uuid,
        str(users[0]),
        str(users[1]),
    }
    assert api.get(url, params={"uuid": str(users[3])}).json() == []
