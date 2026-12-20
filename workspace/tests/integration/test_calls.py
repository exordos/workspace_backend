# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License").

import base64
import hashlib
import json
import secrets
import time
import types
import uuid

import jwt
import pytest

import workspace.calls_api.media as media
import workspace.calls_api.models as models
import workspace.calls_api.store as store
import workspace.tests.integration.conftest as conftest
import workspace.tests.integration.test_messenger_v2 as native

MEETS = "/v1/calls/meets/"
CARDS = {"X-Workspace-Call-Cards": "1"}


@pytest.fixture
def topic(api, db, monkeypatch):
    settings = types.SimpleNamespace(
        api_key="fixture",
        api_secret=secrets.token_urlsafe(),
        rtc_url="wss://rtc.invalid",
        service_url="https://rtc.invalid",
        allow_creation=True,
        project_room_limit=256,
        project_grant_limit=256,
        user_grant_limit=32,
    )
    monkeypatch.setattr(media, "settings", lambda: settings)
    monkeypatch.setattr(media, "_room_request", lambda *a, **kw: {})
    monkeypatch.setattr(media, "disconnect", lambda *_: None)
    monkeypatch.setattr(media, "participants", lambda: {})
    # Drain expired grants left by earlier cases before capturing media calls.
    store.revoke_invisible()
    stream = api.post(native.STREAMS, json={"name": "Calls"}).json()
    peer = uuid.uuid4()
    conftest.seed_workspace_user(db, peer, f"calls-{peer}")
    native._register_project_user(db, api.project_id, peer)
    response = api.post(
        f"{native.STREAMS}{stream['uuid']}/actions/add_users/invoke",
        json={"member": [str(peer)]},
    )
    assert response.status_code == 200
    native._drain()
    return stream, peer


def create(api, topic):
    fields = {"uuid": str(uuid.uuid4()), "topic_uuid": topic[0]["default_topic_uuid"]}
    response = api.post(MEETS, json=fields)
    assert response.status_code == 201, response.text
    assert response.headers["Location"].endswith(MEETS + fields["uuid"])
    meet = response.json()
    assert meet == {
        **fields,
        "project_id": api.project_id,
        "created_at": meet["created_at"],
        "updated_at": meet["created_at"],
    }
    return fields


def action(api, fields, name, device, user=None, headers=None):
    return api.post(
        f"{MEETS}{fields['uuid']}/actions/{name}/invoke",
        json={"device_uuid": device},
        headers=headers or {},
        user=user,
    )


def join(api, fields, device):
    response = action(api, fields, "join", device)
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert set(response.json()) == {"rtc_url", "access_token"}
    return response.json()["access_token"]


def leave(api, fields, device, token, user=None):
    generation = media.decode(token)["sub"].split(":")[-1]
    return action(api, fields, "leave", device, user, {"If-Match": f'"{generation}"'})


def authorize(api, token):
    return api.get(
        "/internal/calls/authorize", headers={"Authorization": token}
    ).status_code


def event(api, token, name, sid="participant"):
    claims = media.decode(token)
    data = json.dumps(
        {
            "event": name,
            "room": {"name": claims["video"]["room"]},
            "participant": {
                "identity": claims["sub"],
                "sid": sid,
            },
        }
    ).encode()
    config = media.settings()
    signed = jwt.encode(
        {
            "iss": config.api_key,
            "exp": int(time.time()) + 15,
            "sha256": base64.b64encode(hashlib.sha256(data).digest()).decode(),
        },
        config.api_secret,
        algorithm="HS256",
    )
    response = api.post(
        "/internal/calls/events", data=data, headers={"Authorization": signed}
    )
    assert response.status_code == 204, response.text


def empty_since(db, fields):
    return db.execute(
        "SELECT empty_since FROM calls_meets WHERE uuid=%s", (fields["uuid"],)
    ).fetchone()[0]


def expire(db, fields):
    db.execute(
        "UPDATE calls_meets SET empty_since=now()-interval '60 seconds' WHERE uuid=%s",
        (fields["uuid"],),
    )


def test_atomic_topic_card_and_access(api, topic):
    stream, peer = topic
    fields = create(api, topic)
    path = MEETS + fields["uuid"]
    assert api.post(MEETS, json=fields).status_code == 409
    native._drain()
    meet = api.get(path, user=peer).json()
    assert meet["uuid"] == fields["uuid"]
    assert api.get(MEETS).json() == [meet]
    page = api.get(MEETS, params={"topic_uuid": fields["topic_uuid"], "page_limit": 1})
    assert page.json() == [meet]
    assert page.headers["X-Pagination-Marker"] == fields["uuid"]
    assert not api.get(
        MEETS, params={"page_limit": 1, "page_marker": fields["uuid"]}
    ).json()
    assert api.get(MEETS, params={"q": f'uuid = "{fields["uuid"]}"'}).json() == [meet]
    outsider = uuid.uuid4()
    assert api.get(MEETS, user=outsider).json() == []
    assert api.get(path, user=outsider).status_code == 404
    assert api.get(path, project=uuid.uuid4()).status_code == 404
    assert (
        action(api, fields, "join", str(uuid.uuid4()), user=outsider).status_code == 404
    )
    assert api.post(MEETS, json=fields, user=outsider).status_code == 404
    cards = api.get(
        native.MESSAGES,
        user=peer,
        params={"topic_uuid": fields["topic_uuid"]},
        headers=CARDS,
    ).json()
    assert len(cards) == 1
    card = cards[0]
    assert card["author_uuid"] == api.user_uuid
    payload = {"kind": "call", "meet_uuid": fields["uuid"]}
    assert card["payload"] == payload
    events = api.get(
        native.EVENTS, user=peer, params={"page_limit": 100}, headers=CARDS
    ).json()
    created = [
        e["payload"] for e in events if e["payload"]["kind"] == "message.created"
    ]
    assert [row["payload"] for row in created] == [payload]
    assert (
        api.post(
            native.MESSAGES, json={"stream_uuid": stream["uuid"], "payload": payload}
        ).status_code
        == 400
    )
    assert (
        api.put(
            native.MESSAGES + card["uuid"],
            json={"payload": {"kind": "markdown", "content": "edit"}},
        ).status_code
        == 400
    )


def test_legacy_history_and_events_keep_the_whole_page(api, topic):
    stream, peer = topic
    text = {"kind": "markdown", "content": "Before the call"}
    assert (
        api.post(
            native.MESSAGES, json={"stream_uuid": stream["uuid"], "payload": text}
        ).status_code
        == 201
    )
    meet = create(api, topic)
    native._drain()
    params = {"topic_uuid": meet["topic_uuid"]}
    fallback = {"kind": "markdown", "content": "📹 Workspace call"}
    card = {"kind": "call", "meet_uuid": meet["uuid"]}
    for headers, expected in (({}, fallback), (CARDS, card), ({}, fallback)):
        page = api.get(native.MESSAGES, params=params, headers=headers, user=peer)
        assert [row["payload"] for row in page.json()] == [text, expected]
        assert "X-Workspace-Call-Cards" in page.headers["Vary"]
        item = native.MESSAGES + page.json()[1]["uuid"]
        assert api.get(item, headers=headers, user=peer).json()["payload"] == expected
        events = api.get(
            native.EVENTS, headers=headers, user=peer, params={"page_limit": 100}
        )
        assert "X-Workspace-Call-Cards" in events.headers["Vary"]
        assert [
            row["payload"]["payload"]
            for row in events.json()
            if row["payload"]["kind"] == "message.created"
        ] == [text, expected]


def test_parallel_calls_in_one_topic_have_independent_cards_and_devices(api, topic):
    first = create(api, topic)
    second = create(api, topic)
    assert api.post(MEETS, json=first).status_code == 409
    device = str(uuid.uuid4())
    tokens = [join(api, fields, device) for fields in (first, second)]
    for token in tokens:
        event(api, token, "participant_joined")
    params = {"topic_uuid": first["topic_uuid"]}
    expected = {first["uuid"], second["uuid"]}
    assert {row["uuid"] for row in api.get(MEETS, params=params).json()} == expected
    native._drain()
    cards = api.get(native.MESSAGES, user=topic[1], params=params, headers=CARDS).json()
    assert len(cards) == 2
    assert {card["payload"]["meet_uuid"] for card in cards} == expected
    assert leave(api, first, device, tokens[0]).status_code == 204
    assert authorize(api, tokens[0]) == 403
    assert authorize(api, tokens[1]) == 204
    assert leave(api, second, device, tokens[1]).status_code == 204


def test_inputs_and_absent_end_action(api, topic):
    fields = create(api, topic)
    for invalid in [
        {"topic_uuid": fields["topic_uuid"]},
        {**fields, "uuid": "bad"},
        {"uuid": fields["uuid"]},
    ]:
        assert api.post(MEETS, json=invalid).status_code == 400
    assert (
        api.post(MEETS, json={**fields, "project_id": api.project_id}).status_code
        == 403
    )
    for invalid_device in [None, "bad", [], {}]:
        assert action(api, fields, "join", invalid_device).status_code == 400
    assert action(api, fields, "end", str(uuid.uuid4())).status_code == 404


def test_timeout_and_retired_uuid(api, db, topic):
    fields = create(api, topic)
    device = str(uuid.uuid4())
    start = empty_since(db, fields)
    access = join(api, fields, device)
    assert start is not None and empty_since(db, fields) == start
    assert authorize(api, access) == 204
    expire(db, fields)
    assert authorize(api, access) == 403
    assert api.get(MEETS).json() == []
    assert api.get(MEETS + fields["uuid"]).status_code == 404
    assert action(api, fields, "join", device).status_code == 404
    assert api.post(MEETS, json=fields).status_code == 409
    new = create(api, topic)
    event(api, access, "participant_joined")
    assert empty_since(db, new) is not None
    assert api.post(MEETS, json=fields).status_code == 409


def test_devices_and_stale_disconnects(api, db, topic):
    fields = create(api, topic)
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    old = join(api, fields, first)
    assert leave(api, fields, first, old, topic[1]).status_code == 204
    assert authorize(api, old) == 204
    event(api, old, "participant_joined")
    assert empty_since(db, fields) is None
    replacement = join(api, fields, first)
    assert authorize(api, old) == 403
    event(api, replacement, "participant_joined", "new")
    event(api, old, "participant_left")
    assert empty_since(db, fields) is None
    current = join(api, fields, second)
    event(api, current, "participant_joined")
    assert leave(api, fields, first, replacement).status_code == 204
    assert authorize(api, replacement) == 403
    assert empty_since(db, fields) is None
    event(api, current, "participant_left")
    start = empty_since(db, fields)
    assert start is not None
    again = leave(api, fields, second, current)
    assert again.status_code == 204 and not again.content
    assert empty_since(db, fields) == start
    event(api, join(api, fields, first), "participant_joined")
    assert empty_since(db, fields) is None


@pytest.mark.parametrize("arrival", ["on_time", "late", "revoked", "absent", "retry"])
def test_inventory_crosses_empty_meet_deadline(api, db, topic, monkeypatch, arrival):
    fields = create(api, topic)
    room = uuid.UUID(fields["uuid"])
    token = join(api, fields, str(uuid.uuid4()))
    identity = media.decode(token)["sub"]
    removed = []

    def scan():
        # The joined webhook was lost. One room was sampled before the
        # deadline, but access revocation runs while the scan is in flight.
        expire(db, fields)
        if arrival == "revoked":
            db.execute(
                "UPDATE messenger_stream_bindings SET active=false WHERE stream_uuid=%s AND user_uuid=%s",
                (topic[0]["uuid"], api.user_uuid),
            )
        store.revoke_invisible()
        return {room: {} if arrival == "absent" else {identity: "seen"}}

    unavailable = arrival == "retry"

    def lookup(method, **kwargs):
        assert method == "GetParticipant"
        if unavailable:
            raise models.MediaUnavailable()
        if arrival == "absent":
            return {}
        since = empty_since(db, fields).timestamp()
        offset = 61 if arrival == "late" else 59
        return {"sid": "seen", "joined_at_ms": str(int((since + offset) * 1000))}

    monkeypatch.setattr(media, "participants", scan)
    monkeypatch.setattr(media, "_room_request", lookup)
    monkeypatch.setattr(media, "disconnect", lambda _, who: removed.append(who))
    store.reconcile_attendance()
    if unavailable:
        assert not removed
        assert authorize(api, token) == 403
        unavailable = False
        event(api, token, "participant_joined", "seen")
    if arrival in ("on_time", "retry"):
        assert not removed
        assert empty_since(db, fields) is None
        assert authorize(api, token) == 204
        assert api.get(MEETS + fields["uuid"]).status_code == 200
    else:
        if arrival != "absent":
            assert removed == [identity]
        assert not db.execute(
            "SELECT FROM calls_connections WHERE meet_uuid=%s", (room,)
        ).fetchone()
        assert empty_since(db, fields) is not None
        assert authorize(api, token) == 403
        assert api.get(MEETS + fields["uuid"]).status_code == 404


def test_inventory_does_not_expire_a_grant_that_aged_during_lookup(
    api, db, topic, monkeypatch
):
    fields = create(api, topic)
    owner = join(api, fields, str(uuid.uuid4()))
    event(api, owner, "participant_joined")
    pending = join(api, fields, str(uuid.uuid4()))
    room = uuid.UUID(fields["uuid"])
    roster = {media.decode(owner)["sub"]: "participant"}

    def slow_lookup():
        # A participant arrives after their room is sampled. The grant reaches
        # its deadline while other rooms are being listed and the webhook is lost.
        snapshot = roster.copy()
        db.execute(
            "UPDATE calls_connections SET issued_at=now()-interval '61 seconds' WHERE meet_uuid=%s",
            (room,),
        )
        roster[media.decode(pending)["sub"]] = "late"
        return {room: snapshot}

    monkeypatch.setattr(media, "participants", slow_lookup)
    store.reconcile_attendance()
    assert authorize(api, pending) == 204
    store.reconcile_attendance()
    assert authorize(api, pending) == 204


@pytest.mark.parametrize("joined", [True, False])
def test_out_of_order_events_do_not_evict_a_reconnected_device(
    api, db, topic, monkeypatch, joined
):
    fields = create(api, topic)
    token = join(api, fields, str(uuid.uuid4()))
    event(api, token, "participant_joined", "A")
    monkeypatch.setattr(media, "_room_request", lambda *a, **kw: {"sid": "B"})
    if joined:
        event(api, token, "participant_joined", "B")
    event(api, token, "participant_joined", "A")
    event(api, token, "participant_left", "A")
    assert authorize(api, token) == 204
    assert empty_since(db, fields) is None
    assert (
        db.execute(
            "SELECT participant_sid FROM calls_connections WHERE meet_uuid=%s",
            (fields["uuid"],),
        ).fetchone()[0]
        == "B"
    )


def test_user_budget_includes_other_meets_but_not_other_users(api, topic, monkeypatch):
    first, second = create(api, topic), create(api, topic)
    device = str(uuid.uuid4())
    join(api, first, device)
    monkeypatch.setattr(media.settings(), "user_grant_limit", 1)
    assert action(api, first, "join", device, topic[1]).status_code == 200
    assert action(api, second, "join", device, topic[1]).status_code == 429


def test_grant_created_during_inventory_survives_orphan_cleanup(
    api, topic, monkeypatch
):
    fields = create(api, topic)
    room = uuid.UUID(fields["uuid"])

    def lookup():
        token = join(api, fields, str(uuid.uuid4()))
        return {room: {media.decode(token)["sub"]: "current"}}

    monkeypatch.setattr(media, "participants", lookup)
    monkeypatch.setattr(media, "disconnect", lambda *args: pytest.fail("valid arrival"))
    store.reconcile_attendance()


def test_rejected_replacement_keeps_the_connected_device(api, topic, monkeypatch):
    fields = create(api, topic)
    device = str(uuid.uuid4())
    token = join(api, fields, device)
    event(api, token, "participant_joined")
    join(api, fields, str(uuid.uuid4()))
    removed = []
    monkeypatch.setattr(media, "disconnect", lambda *args: removed.append(args))
    monkeypatch.setattr(media.settings(), "user_grant_limit", 1)
    assert action(api, fields, "join", device).status_code == 429
    assert not removed
    assert authorize(api, token) == 204


def test_recently_vacated_room_still_consumes_project_budget(
    api, db, topic, monkeypatch
):
    first, second = create(api, topic), create(api, topic)
    monkeypatch.setattr(media.settings(), "project_room_limit", 1)
    device = str(uuid.uuid4())
    old = join(api, first, device)
    event(api, old, "participant_joined")
    assert leave(api, first, device, old).status_code == 204
    assert action(api, second, "join", device).status_code == 429
    again = join(api, first, device)
    assert leave(api, first, device, again).status_code == 204
    assert action(api, second, "join", device).status_code == 429
    db.execute(
        """UPDATE calls_meets SET last_grant_at=now()-interval '121 seconds',
                  empty_since=now()-interval '61 seconds' WHERE uuid=%s""",
        (first["uuid"],),
    )
    join(api, second, device)


def test_project_grant_budget_spans_parallel_meets(api, db, topic, monkeypatch):
    first, second = create(api, topic), create(api, topic)
    device = str(uuid.uuid4())
    used = db.execute(
        """SELECT COUNT(*) FROM calls_connections c JOIN calls_meets m ON m.uuid = c.meet_uuid
           WHERE m.project_id=%s""",
        (api.project_id,),
    ).fetchone()[0]
    monkeypatch.setattr(media.settings(), "project_grant_limit", used + 1)
    join(api, first, device)
    assert action(api, second, "join", device).status_code == 429
    replacement = join(api, first, device)
    assert leave(api, first, device, replacement).status_code == 204
    join(api, second, device)


def test_revoking_membership_does_not_wait_for_room_inventory(
    api, topic, db, monkeypatch
):
    fields = create(api, topic)
    token = join(api, fields, str(uuid.uuid4()))
    db.execute(
        "UPDATE messenger_stream_bindings SET active=false WHERE stream_uuid=%s AND user_uuid=%s",
        (topic[0]["uuid"], api.user_uuid),
    )
    removed = []
    monkeypatch.setattr(
        media, "participants", lambda: pytest.fail("waited for inventory")
    )
    monkeypatch.setattr(
        media, "disconnect", lambda room, identity: removed.append(identity)
    )
    store.revoke_invisible()
    assert removed == [media.decode(token)["sub"]]


def test_worker_recovers_lost_attendance_events(api, db, topic, monkeypatch):
    fields = create(api, topic)
    token = join(api, fields, str(uuid.uuid4()))
    room = uuid.UUID(fields["uuid"])
    identity = media.decode(token)["sub"]
    roster = {identity: "observed"}
    monkeypatch.setattr(media, "participants", lambda: {room: roster.copy()})
    assert empty_since(db, fields) is not None
    store.reconcile_attendance()
    assert empty_since(db, fields) is None
    assert authorize(api, token) == 204
    roster.clear()
    store.reconcile_attendance()
    assert empty_since(db, fields) is None
    db.execute(
        "UPDATE calls_connections SET missing_since=now()-interval '10 seconds' WHERE meet_uuid=%s",
        (room,),
    )
    store.reconcile_attendance()
    assert empty_since(db, fields) is not None
    assert authorize(api, token) == 403


def test_pending_device_grants_are_bounded_and_expire(api, db, topic):
    fields = create(api, topic)
    device = str(uuid.uuid4())
    own = join(api, fields, device)
    event(api, own, "participant_joined")
    pending = [join(api, fields, str(uuid.uuid4())) for _ in range(7)]
    assert action(api, fields, "join", str(uuid.uuid4())).status_code == 429
    assert action(api, fields, "join", device, topic[1]).status_code == 200
    db.execute(
        "UPDATE calls_connections SET issued_at=now()-interval '90 seconds' WHERE meet_uuid=%s",
        (fields["uuid"],),
    )
    store.reconcile_attendance()
    assert authorize(api, own) == 204
    assert authorize(api, pending[0]) == 403
    assert action(api, fields, "join", str(uuid.uuid4())).status_code == 200


def test_stale_tab_cannot_leave_its_replacement(api, topic):
    fields = create(api, topic)
    device = str(uuid.uuid4())
    old = action(api, fields, "join", device)
    current = action(api, fields, "join", device)
    assert action(api, fields, "leave", device).status_code == 428
    assert (
        action(
            api, fields, "leave", device, headers={"If-Match": old.headers["ETag"]}
        ).status_code
        == 412
    )
    assert authorize(api, current.json()["access_token"]) == 204
    assert (
        action(
            api, fields, "leave", device, headers={"If-Match": current.headers["ETag"]}
        ).status_code
        == 204
    )
    assert authorize(api, current.json()["access_token"]) == 403


def test_same_device_id_is_scoped_to_the_authenticated_user(api, topic):
    fields = create(api, topic)
    device = str(uuid.uuid4())
    peer = action(api, fields, "join", device, topic[1]).json()["access_token"]
    own = join(api, fields, device)
    assert authorize(api, peer) == authorize(api, own) == 204
    assert leave(api, fields, device, peer, topic[1]).status_code == 204
    assert authorize(api, peer) == 403
    assert authorize(api, own) == 204


def test_lost_join_and_failed_removal_reconcile_from_the_room(api, topic, monkeypatch):
    fields = create(api, topic)
    device = str(uuid.uuid4())
    old = join(api, fields, device)
    assert authorize(api, old) == 204
    assert leave(api, fields, device, old).status_code == 204
    replacement = join(api, fields, device)
    room = uuid.UUID(fields["uuid"])
    late = (room, media.decode(old)["sub"])
    online = {late, (room, media.decode(replacement)["sub"])}
    attempts = []

    def disconnect(meet, identity):
        attempts.append((meet, identity))
        if len(attempts) == 1:
            raise models.MediaUnavailable()
        online.remove((meet, identity))

    monkeypatch.setattr(
        media,
        "participants",
        lambda: {room: {identity: "sid" for _, identity in online}},
    )
    monkeypatch.setattr(media, "disconnect", disconnect)
    # No joined event arrived, and leave had already removed the row.
    store.reconcile_attendance()
    store.reconcile_attendance()
    store.reconcile_attendance()
    assert attempts == [late, late]
    assert authorize(api, replacement) == 204


def test_late_join_after_leave_only_disconnects_the_revoked_grant(
    api, db, topic, monkeypatch
):
    fields = create(api, topic)
    device = str(uuid.uuid4())
    old = join(api, fields, device)
    assert authorize(api, old) == 204
    assert leave(api, fields, device, old).status_code == 204
    replacement = join(api, fields, device)
    event(api, replacement, "participant_joined", "current")
    disconnected = []
    monkeypatch.setattr(
        media,
        "disconnect",
        lambda room, identity: disconnected.append((str(room), identity)),
    )
    event(api, old, "participant_joined", "late")
    assert disconnected == [(fields["uuid"], media.decode(old)["sub"])]
    assert media.decode(old)["sub"] != media.decode(replacement)["sub"]
    assert authorize(api, replacement) == 204
    assert empty_since(db, fields) is None


@pytest.mark.parametrize("restore", [False, True])
def test_active_grant_does_not_survive_loss_of_membership(
    api, db, topic, monkeypatch, restore
):
    fields = create(api, topic)
    current = join(api, fields, str(uuid.uuid4()))
    event(api, current, "participant_joined")
    device = str(uuid.uuid4())
    peer = action(api, fields, "join", device, topic[1]).json()["access_token"]
    event(api, peer, "participant_joined", "peer")
    db.execute(
        """UPDATE messenger_stream_bindings
           SET active=false, membership_generation=membership_generation+1
           WHERE stream_uuid=%s AND user_uuid=%s""",
        (topic[0]["uuid"], topic[1]),
    )
    if restore:
        db.execute(
            """UPDATE messenger_stream_bindings
               SET active=true, membership_generation=membership_generation+1
               WHERE stream_uuid=%s AND user_uuid=%s""",
            (topic[0]["uuid"], topic[1]),
        )
    assert authorize(api, peer) == 403
    disconnected = []
    monkeypatch.setattr(
        media,
        "disconnect",
        lambda room, identity: disconnected.append((str(room), identity)),
    )
    store.revoke_invisible()
    store.revoke_invisible()
    assert disconnected == [(fields["uuid"], media.decode(peer)["sub"])]
    assert authorize(api, current) == 204
    assert empty_since(db, fields) is None


def test_deleted_topic_retires_room_and_retries_disconnect(api, db, topic, monkeypatch):
    fields = create(api, topic)
    access = join(api, fields, str(uuid.uuid4()))
    event(api, access, "participant_joined")
    native._drain()
    assert api.delete(native.STREAM_TOPICS + fields["topic_uuid"]).status_code == 204
    native._drain()
    assert authorize(api, access) == 403
    other = api.post(native.STREAMS, json={"name": "Other"}).json()
    data = {**fields, "topic_uuid": other["default_topic_uuid"]}
    assert api.post(MEETS, json=data).status_code == 409
    disconnected = []

    def disconnect(room, identity):
        disconnected.append((str(room), identity))
        if len(disconnected) == 1:
            raise models.MediaUnavailable()

    monkeypatch.setattr(media, "disconnect", disconnect)
    store.revoke_invisible()
    store.revoke_invisible()
    store.revoke_invisible()
    assert disconnected == [(fields["uuid"], media.decode(access)["sub"])] * 2
    assert api.post(MEETS, json=data).status_code == 409


def test_encrypted_stream_has_no_plain_card(api, db, topic):
    stream, _ = topic
    db.execute(
        "UPDATE messenger_streams SET encryption=true WHERE uuid=%s", (stream["uuid"],)
    )
    fields = create(api, topic)
    native._drain()
    assert (
        api.get(native.MESSAGES, params={"topic_uuid": fields["topic_uuid"]}).json()
        == []
    )
    assert api.get(MEETS + fields["uuid"]).status_code == 200


def test_readers_can_roll_out_before_call_writes(api, topic, monkeypatch):
    fields = {"uuid": str(uuid.uuid4()), "topic_uuid": topic[0]["default_topic_uuid"]}
    monkeypatch.setattr(media.settings(), "allow_creation", False)
    assert api.post(MEETS, json=fields).status_code == 503
    native._drain()
    assert api.get(MEETS).json() == []
    assert (
        api.get(native.MESSAGES, params={"topic_uuid": fields["topic_uuid"]}).json()
        == []
    )
    monkeypatch.setattr(media.settings(), "allow_creation", True)
    assert api.post(MEETS, json=fields).status_code == 201
    native._drain()
    monkeypatch.setattr(media.settings(), "allow_creation", False)
    assert api.get(MEETS + fields["uuid"]).status_code == 200
    page = api.get(
        native.MESSAGES, params={"topic_uuid": fields["topic_uuid"]}, headers=CARDS
    )
    assert page.json()[0]["payload"]["meet_uuid"] == fields["uuid"]


def test_media_failure_rolls_back_creation_and_allows_retry(api, topic, monkeypatch):
    def offline():
        raise models.MediaUnavailable()

    fields = {"uuid": str(uuid.uuid4()), "topic_uuid": topic[0]["default_topic_uuid"]}
    with monkeypatch.context() as patch:
        patch.setattr(media, "settings", offline)
        assert api.post(MEETS, json=fields).status_code == 503
    native._drain()
    assert api.get(MEETS).json() == []
    assert not api.get(
        native.MESSAGES, params={"topic_uuid": fields["topic_uuid"]}
    ).json()
    assert api.post(MEETS, json=fields).status_code == 201


def test_grant_scope_and_invalid_media_events(api, db, topic):
    fields = create(api, topic)
    device = str(uuid.uuid4())
    access = join(api, fields, device)
    claims = media.decode(access)
    user, owner_device, generation = claims["sub"].split(":")
    assert user == str(api.user_uuid) and owner_device == device
    assert uuid.UUID(generation).version == 4
    assert 0 < claims["exp"] - claims["nbf"] <= 60
    assert claims["video"] == {
        "room": fields["uuid"],
        "roomJoin": True,
        "canSubscribe": True,
        "canPublish": True,
        "canPublishSources": ["microphone", "camera"],
        "canPublishData": False,
        "canUpdateOwnMetadata": False,
    }
    start = empty_since(db, fields)
    assert authorize(api, "invalid") == 401
    assert (
        authorize(api, jwt.encode(claims, secrets.token_urlsafe(), algorithm="HS256"))
        == 401
    )
    config = media.settings()
    signed = jwt.encode(
        {
            "iss": config.api_key,
            "exp": int(time.time()) + 15,
            "sha256": base64.b64encode(hashlib.sha256(b"{}").digest()).decode(),
        },
        config.api_secret,
        algorithm="HS256",
    )
    for token in (access, "invalid", signed):
        response = api.post(
            "/internal/calls/events",
            data=b'{"event":"participant_joined"}',
            headers={"Authorization": token},
        )
        assert response.status_code == 401
    assert empty_since(db, fields) == start
