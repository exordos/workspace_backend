# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import concurrent.futures
import threading
import types
import uuid

import psycopg
import psycopg.errors
import psycopg.rows
import pytest

import workspace.calls_api.controllers as controllers
import workspace.calls_api.media as media
import workspace.calls_api.models as models
import workspace.calls_api.store as store
import workspace.tests.integration.conftest as conftest
import workspace.tests.integration.test_calls as calls
import workspace.tests.integration.test_messenger_v2 as native


@pytest.fixture
def meeting(api, topic, db):
    meet = calls.create(api, topic)
    creator = calls.join(api, meet, str(uuid.uuid4()))
    calls.event(api, creator, "participant_joined")
    guest = uuid.uuid4()
    conftest.seed_workspace_user(db, guest, f"guest-{guest}")
    native._register_project_user(db, api.project_id, guest)
    return meet, str(guest)


INVITES = "/v1/calls/invites/"
topic = calls.topic


def fields(meet, guest):
    return {"uuid": str(uuid.uuid4()), "meet_uuid": meet["uuid"], "invitee_uuid": guest}


def create(api, meet, guest):
    body = fields(meet, guest)
    response = api.post(INVITES, json=body)
    assert response.status_code == 201, response.text
    assert response.headers["Location"].endswith(INVITES + body["uuid"])
    item = response.json()
    assert item == {
        **body,
        "status": "ringing",
        "can_join": True,
        "inviter_uuid": api.user_uuid,
        "project_id": api.project_id,
        "created_at": item["created_at"],
        "updated_at": item["created_at"],
        "ring_until": item["ring_until"],
    }
    return item


def answer(api, meet, guest, invite, device):
    return api.post(
        calls.MEETS + meet["uuid"] + "/actions/join/invoke",
        user=guest,
        json={"device_uuid": device, "invite_uuid": invite["uuid"]},
    )


def stop(api, invite, action, user=None):
    return api.post(
        INVITES + invite["uuid"] + "/actions/" + action + "/invoke", user=user, json={}
    )


def history(api, guest):
    native._drain()
    page = api.get("/v1/events/", user=guest, params={"object_type": "call_invite"})
    assert page.status_code == 200, page.text
    assert all(e["user_uuid"] == guest for e in page.json())
    return [e["payload"] for e in page.json()]


def test_invite_private_event_and_filters(api, meeting, topic):
    meet, guest = meeting
    item = create(api, meet, guest)
    assert api.get(INVITES, user=guest).json() == [item]
    path = INVITES + item["uuid"]
    assert api.get(path).json() == item
    assert api.get(path, user=topic[1]).status_code == 404
    assert api.get(path, user=guest, project=uuid.uuid4()).status_code == 404
    assert api.get(INVITES, user=topic[1], params={"invitee_uuid": guest}).json() == []
    assert (
        api.post(
            INVITES,
            json={key: item[key] for key in ("uuid", "meet_uuid", "invitee_uuid")},
        ).status_code
        == 409
    )
    for who in [api.user_uuid, guest]:
        assert history(api, who) == [{"kind": "call_invite.created", **item}]
    assert history(api, str(topic[1])) == []
    page = api.get(
        INVITES,
        params={"q": 'status = "ringing"', "meet_uuid": meet["uuid"], "page_limit": 1},
    )
    assert page.json() == [item]
    assert page.headers["X-Pagination-Marker"] == item["uuid"]
    assert (
        api.get(INVITES, params={"page_marker": item["uuid"], "page_limit": 1}).json()
        == []
    )
    assert (
        len(
            api.get(
                native.MESSAGES,
                headers=calls.CARDS,
                params={"topic_uuid": meet["topic_uuid"]},
            ).json()
        )
        == 1
    )


def test_two_answers_guest_isolation_and_independent_leave(api, meeting, topic):
    meet, guest = meeting
    item = create(api, meet, guest)
    path = calls.MEETS + meet["uuid"]
    assert api.get(path, user=guest).status_code == 404
    assert api.get(calls.MEETS, user=guest).json() == []
    assert (
        api.get(
            native.MESSAGES, user=guest, params={"topic_uuid": meet["topic_uuid"]}
        ).json()
        == []
    )
    assert calls.action(api, meet, "join", str(uuid.uuid4()), guest).status_code == 404
    assert answer(api, meet, topic[1], item, str(uuid.uuid4())).status_code == 404
    devices = [str(uuid.uuid4()), str(uuid.uuid4())]
    with concurrent.futures.ThreadPoolExecutor(2) as executor:
        answers = list(
            executor.map(lambda d: answer(api, meet, guest, item, d), devices)
        )
    for response in answers:
        assert response.status_code == 200, response.text
    assert answers[0].headers["ETag"] != answers[1].headers["ETag"]
    tokens = [r.json()["access_token"] for r in answers]
    for token in tokens:
        assert calls.authorize(api, token) == 204
        calls.event(api, token, "participant_joined")
    assert [e["status"] for e in history(api, guest)] == ["ringing", "accepted"]
    assert api.post(INVITES, json=fields(meet, guest)).status_code == 409
    assert api.get(path, user=guest).status_code == 404
    assert (
        api.post(INVITES, user=guest, json=fields(meet, str(topic[1]))).status_code
        == 404
    )
    assert calls.leave(api, meet, devices[0], tokens[0], guest).status_code == 204
    assert calls.authorize(api, tokens[0]) != 204
    assert calls.authorize(api, tokens[1]) == 204
    replacement = answer(api, meet, guest, item, devices[1])
    assert replacement.status_code == 200
    assert calls.leave(api, meet, devices[1], tokens[1], guest).status_code == 412
    assert calls.authorize(api, tokens[1]) != 204
    assert calls.authorize(api, replacement.json()["access_token"]) == 204


def test_missed_and_repeat(api, db, meeting):
    meet, guest = meeting
    first = create(api, meet, guest)
    db.execute(
        "UPDATE calls_invites SET ring_until = now() - interval '1 second' WHERE uuid = %s",
        (first["uuid"],),
    )
    page = api.get(
        INVITES, user=guest, params={"status": "missed", "invitee_uuid": guest}
    )
    assert page.json()[0]["can_join"] is True
    assert stop(api, first, "decline", guest).status_code == 409
    store.expire_invites()
    store.expire_invites()
    second = create(api, meet, guest)
    third = create(api, meet, guest)
    assert api.get(INVITES + second["uuid"]).json()["status"] == "cancelled"
    assert answer(api, meet, guest, first, str(uuid.uuid4())).status_code == 200
    assert api.get(INVITES + third["uuid"]).json()["status"] == "accepted"
    assert [e["status"] for e in history(api, guest) if e["uuid"] == first["uuid"]] == [
        "ringing",
        "missed",
        "accepted",
    ]
    calls.expire(db, meet)
    assert api.get(INVITES + first["uuid"], user=guest).json()["can_join"] is False
    assert answer(api, meet, guest, first, str(uuid.uuid4())).status_code == 404


def test_invite_scope_and_actions(api, meeting, topic):
    meet, guest = meeting
    assert api.post(INVITES, json=fields(meet, guest), user=topic[1]).status_code == 404
    assert api.post(INVITES, json=fields(meet, str(uuid.uuid4()))).status_code == 404
    assert api.post(INVITES, json=fields(meet, api.user_uuid)).status_code == 409
    first = create(api, meet, guest)
    assert stop(api, first, "decline").status_code == 404
    assert stop(api, first, "cancel", guest).status_code == 404
    assert stop(api, first, "cancel").status_code == 204
    assert stop(api, first, "decline", guest).status_code == 409
    second = create(api, meet, guest)
    assert stop(api, second, "decline", guest).status_code == 204
    for item in (first, second):
        assert api.get(INVITES + item["uuid"]).json()["can_join"] is False
        assert answer(api, meet, guest, item, str(uuid.uuid4())).status_code == 409
    for _ in range(3):
        create(api, meet, guest)
    assert api.post(INVITES, json=fields(meet, guest)).status_code == 429


def test_invite_rollback_and_revocation(api, meeting, db, monkeypatch):
    meet, guest = meeting
    item = create(api, meet, guest)
    with monkeypatch.context() as patch:
        patch.setattr(
            media,
            "credentials",
            lambda *args: (_ for _ in ()).throw(models.MediaUnavailable()),
        )
        assert answer(api, meet, guest, item, str(uuid.uuid4())).status_code == 503
    assert api.get(INVITES + item["uuid"]).json() == item
    token = answer(api, meet, guest, item, str(uuid.uuid4())).json()["access_token"]
    assert calls.authorize(api, token) == 204
    db.execute("UPDATE m_workspace_users SET disabled=true WHERE uuid=%s", (guest,))
    assert calls.authorize(api, token) != 204
    store.revoke_invisible()
    assert api.get(INVITES + item["uuid"]).json()["can_join"] is False
    assert answer(api, meet, guest, item, str(uuid.uuid4())).status_code == 404


def test_deleted_topic_revokes_existing_guest_and_new_admission(api, topic, meeting):
    meet, guest = meeting
    item = create(api, meet, guest)
    token = answer(api, meet, guest, item, str(uuid.uuid4())).json()["access_token"]
    assert calls.authorize(api, token) == 204
    assert api.delete(native.STREAMS + topic[0]["uuid"]).status_code == 204
    assert calls.authorize(api, token) == 403
    assert api.get(INVITES + item["uuid"], user=guest).json()["can_join"] is False
    assert answer(api, meet, guest, item, str(uuid.uuid4())).status_code == 404


def test_removed_member_cannot_reenter_as_guest(api, db, meeting, topic):
    meet, _guest = meeting
    peer = str(topic[1])
    item = create(api, meet, peer)
    token = answer(api, meet, peer, item, str(uuid.uuid4())).json()["access_token"]
    assert calls.authorize(api, token) == 204
    db.execute(
        "UPDATE messenger_stream_bindings SET active=false WHERE stream_uuid=%s AND user_uuid=%s",
        (topic[0]["uuid"], peer),
    )
    assert calls.authorize(api, token) == 403
    assert answer(api, meet, peer, item, str(uuid.uuid4())).status_code == 404


def test_guest_admission_does_not_outlive_later_membership(api, db, meeting, topic):
    meet, guest = meeting
    item = create(api, meet, guest)
    token = answer(api, meet, guest, item, str(uuid.uuid4())).json()["access_token"]
    calls.event(api, token, "participant_joined")
    stream = topic[0]["uuid"]
    add = f"{native.STREAMS}{stream}/actions/add_users/invoke"
    assert api.post(add, json={"member": [guest]}).status_code == 200
    assert calls.authorize(api, token) == 204
    binding = db.execute(
        "SELECT uuid FROM messenger_stream_bindings WHERE stream_uuid=%s AND user_uuid=%s",
        (stream, guest),
    ).fetchone()[0]
    assert api.delete(f"{native.STREAM_BINDINGS}{binding}").status_code == 204
    assert calls.authorize(api, token) == 403
    assert api.get(INVITES + item["uuid"], user=guest).json()["can_join"] is False
    assert answer(api, meet, guest, item, str(uuid.uuid4())).status_code == 404
    store.revoke_invisible()
    assert api.post(add, json={"member": [guest]}).status_code == 200
    assert answer(api, meet, guest, item, str(uuid.uuid4())).status_code == 404
    fresh = create(api, meet, guest)
    assert answer(api, meet, guest, fresh, str(uuid.uuid4())).status_code == 200


@pytest.mark.parametrize("existing_binding", [False, True])
def test_uncommitted_guest_invite_is_retired_on_removal(
    api, meeting, topic, existing_binding
):
    meet, guest = meeting
    invitation = uuid.uuid4()
    stream = topic[0]["uuid"]
    with psycopg.connect(conftest.TEST_DB_URL, autocommit=True) as roster:
        roster.execute("SET lock_timeout = '250ms'")

        def change_membership():
            with roster.transaction():
                roster.execute(
                    """INSERT INTO messenger_stream_bindings
                       (uuid, project_id, stream_uuid, user_uuid, who_uuid)
                       VALUES (%s, %s, %s, %s, %s)
                       ON CONFLICT (project_id, user_uuid, stream_uuid) DO UPDATE
                       SET active=true, membership_generation=messenger_stream_bindings.membership_generation+1""",
                    (uuid.uuid4(), api.project_id, stream, guest, api.user_uuid),
                )
                roster.execute(
                    """UPDATE messenger_stream_bindings SET active=false,
                       membership_generation=membership_generation+1 WHERE stream_uuid=%s AND user_uuid=%s""",
                    (stream, guest),
                )

        if existing_binding:
            change_membership()
        retry = False
        with psycopg.connect(
            conftest.TEST_DB_URL, row_factory=psycopg.rows.dict_row
        ) as writer:
            store.invite(
                writer,
                uuid.UUID(api.project_id),
                uuid.UUID(api.user_uuid),
                invitation,
                uuid.UUID(meet["uuid"]),
                uuid.UUID(guest),
            )
            try:
                change_membership()
            except psycopg.errors.LockNotAvailable:
                retry = True
        if retry:
            change_membership()
    item = api.get(INVITES + str(invitation), user=guest).json()
    assert item["can_join"] is False
    assert answer(api, meet, guest, item, str(uuid.uuid4())).status_code == 404


def test_other_connected_members_only_see_current_rings(api, meeting, topic):
    meet, guest = meeting
    peer = str(topic[1])
    token = calls.action(api, meet, "join", str(uuid.uuid4()), peer).json()[
        "access_token"
    ]
    calls.event(api, token, "participant_joined")
    item = create(api, meet, guest)
    assert api.get(INVITES, user=peer).json() == [item]
    assert stop(api, item, "cancel", peer).status_code == 404
    assert stop(api, item, "cancel").status_code == 204
    assert api.get(INVITES, user=peer).json() == []
    assert api.get(INVITES + item["uuid"], user=peer).status_code == 404
    assert api.get(INVITES, user=peer, params={"viewer_uuid": guest}).status_code == 400


@pytest.mark.parametrize(
    "collection,controller",
    [
        (INVITES, controllers.InviteController),
        (calls.MEETS, controllers.MeetController),
    ],
)
def test_missing_project_rejected_before_storage(
    api, monkeypatch, collection, controller
):
    monkeypatch.setattr(
        controller,
        "get_context",
        lambda _: types.SimpleNamespace(project_id=None, user_uuid=api.user_uuid),
    )
    response = api.get(collection)
    assert response.status_code == 400
    assert response.json()["type"] == "ValidationErrorException"


def test_simultaneous_guest_grants_in_separate_transactions(api, meeting):
    # The integration WSGI server is single-threaded. Race actual PostgreSQL
    # transactions here in addition to exercising the public HTTP contract.
    meet, guest = meeting
    item = create(api, meet, guest)
    barrier = threading.Barrier(2, timeout=10)
    devices = [uuid.uuid4(), uuid.uuid4()]

    def grant(device):
        with psycopg.connect(
            conftest.TEST_DB_URL, row_factory=psycopg.rows.dict_row
        ) as session:
            session.execute("SET LOCAL statement_timeout = '10s'")
            resource = store.guest_meet(
                session,
                uuid.UUID(meet["uuid"]),
                uuid.UUID(api.project_id),
                uuid.UUID(guest),
            )
            barrier.wait()
            return store.join(session, resource, device, uuid.UUID(item["uuid"]))

    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        generations = list(pool.map(grant, devices))
    assert len(set(generations)) == 2
    with psycopg.connect(conftest.TEST_DB_URL) as session:
        active = session.execute(
            "SELECT device_uuid,generation FROM calls_permitted_grants WHERE meet_uuid=%s AND user_uuid=%s",
            (meet["uuid"], guest),
        ).fetchall()
    assert set(active) == set(zip(devices, generations, strict=True))
    assert [event["status"] for event in history(api, guest)] == ["ringing", "accepted"]
